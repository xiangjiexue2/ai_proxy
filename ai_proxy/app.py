"""Starlette 应用：Web 控制台 + 配置 API + LLM 代理。

控制台监听端口由启动时命令行 --port 决定（配置页不可更改）；
转发服务（/chat/completions 等根级路径）可额外监听独立端口（proxy_listen_port），修改即时生效。
上游流式（SSE）响应在两个端口上都逐行增量透传给客户端。

Starlette 与 FastAPI 的调用约定差异（本文件已按前者适配）：
- 所有端点均以 endpoint(request) 调用，request 必为第一参数
- 路径参数不自动注入，从 request.path_params 读取
- 端点必须返回 Response 对象（dict 需包一层 JSONResponse）
"""
from __future__ import annotations

import asyncio
import json
import socket
import sys
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx2
import uvicorn
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import __version__
from .config import ConfigStore, CronJob, McpService, mask_key, resolve_python
from .cron import CronManager, validate_cron
from .mcp import McpManager
from .proxy import ProxyHandler
from .store import DataStore

WEB_DIR = Path(__file__).parent / "web"


def _json(obj: Any) -> JSONResponse:
    return JSONResponse(obj)


def _int_param(request: Request, name: str, default: int) -> int:
    try:
        return int(request.query_params.get(name, "") or default)
    except ValueError:
        raise HTTPException(400, f"参数 {name} 必须是数字")


def create_app(data_dir: str | Path) -> Starlette:
    data_dir = Path(data_dir).resolve()
    root = str(Path(__file__).resolve().parent.parent)
    config_store = ConfigStore(data_dir)
    data_store = DataStore(data_dir / "ai_proxy.db")
    mcp = McpManager(config_store, data_store)
    proxy = ProxyHandler(config_store, data_store)
    cron_mgr = CronManager(
        config_store, data_store,
        lambda: resolve_python(config_store.config.venv_python) or sys.executable)
    cron_loop_task: asyncio.Task | None = None

    @asynccontextmanager
    async def lifespan(_):
        nonlocal mcp_tools_task, cron_loop_task
        mcp.bind_loop(asyncio.get_running_loop(), root)
        mcp.auto_start()
        cron_mgr.auto_start()
        await _sync_proxy_server()
        await _sync_mcp_proxies()
        await _apply_heartbeat_interval(config_store.config.proxy.heartbeat_interval_seconds)
        mcp_tools_task = asyncio.create_task(_mcp_tools_loop())
        cron_loop_task = asyncio.create_task(cron_mgr.loop())
        try:
            yield
        finally:
            if mcp_tools_task and not mcp_tools_task.done():
                mcp_tools_task.cancel()
            if cron_loop_task and not cron_loop_task.done():
                cron_loop_task.cancel()
            cron_mgr.stop_all()
            for _sid in list(mcp_proxies.keys()):
                await _stop_mcp_proxy(_sid)
            if hb_task and not hb_task.done():
                hb_task.cancel()
            await _stop_proxy_server()
            mcp.stop_all()
            data_store.close()

    async def _http_exception_handler(request: Request, exc: HTTPException):
        """与 FastAPI 一致的 JSON 错误格式：{"detail": "..."}"""
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    # ---------------- 健康检查 ----------------
    def health(request: Request):
        return _json({"ok": True, "version": __version__, "time": time.time()})

    # ---------------- 配置 ----------------
    def _config_view() -> dict[str, Any]:
        c = config_store.config
        p = c.proxy
        return {
            "proxy": {
                "upstream_base_url": p.upstream_base_url,
                "upstream_api_key_masked": mask_key(p.upstream_api_key),
                "has_api_key": bool(p.upstream_api_key),
                "verify_ssl": p.verify_ssl,
                "timeout_seconds": p.timeout_seconds,
                "model_override": p.model_override,
                "max_cache_entries": p.max_cache_entries,
                "heartbeat_interval_seconds": p.heartbeat_interval_seconds,
                "extra_headers": {k: mask_key(v) for k, v in p.extra_headers.items()},
            },
            "server": {
                "version": __version__,
                "data_dir": str(data_dir),
                "console_host": getattr(app.state, "console_host", "127.0.0.1"),
                "console_port": getattr(app.state, "console_port", 8700),
                "proxy_listen_port": c.proxy_listen_port,
                "venv_python": c.venv_python,
            },
        }

    def get_config(request: Request):
        return _json(_config_view())

    # ---------------- 转发服务独立监听 ----------------
    proxy_srv: dict[str, Any] = {"server": None, "task": None, "port": None}

    def _build_proxy_app() -> Starlette:
        """仅含转发路由的 app（转发服务独立端口用）。"""
        return Starlette(
            routes=[
                Route("/", llm_proxy_root, methods=["GET", "POST"]),
                Route("/{path:path}", llm_proxy,
                      methods=["GET", "POST", "PUT", "DELETE", "PATCH"]),
            ],
            exception_handlers={HTTPException: _http_exception_handler},
        )

    @staticmethod
    def _port_free(port: int) -> bool:
        try:
            with socket.socket() as s:
                s.bind(("127.0.0.1", port))
                return True
        except OSError:
            return False

    async def _stop_proxy_server() -> None:
        s = proxy_srv
        srv, task = s["server"], s["task"]
        s["server"], s["task"], s["port"] = None, None, None
        if srv is None:
            return
        srv.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5)
            except Exception:
                pass

    async def _start_proxy_server(port: int) -> None:
        host = getattr(app.state, "console_host", "127.0.0.1")
        srv = uvicorn.Server(uvicorn.Config(_build_proxy_app(), host=host,
                                            port=port, log_level="warning"))
        proxy_srv.update(server=srv, port=port)
        task = asyncio.create_task(srv.serve())
        proxy_srv["task"] = task
        for _ in range(50):  # 等待绑定成功
            if srv.started:
                return
            if task.done():
                raise HTTPException(400, f"转发服务端口 {port} 启动失败（端口可能被占用）")
            await asyncio.sleep(0.1)
        raise HTTPException(400, f"转发服务端口 {port} 未能在限定时间内启动")

    async def _sync_proxy_server() -> None:
        want = config_store.config.proxy_listen_port
        if want == proxy_srv["port"]:
            return
        await _stop_proxy_server()
        if want:
            await _start_proxy_server(want)

    # ---------------- MCP 服务代理（报文缓存） ----------------
    MCP_RESP_CAPTURE_LIMIT = 1_000_000  # 流式响应采集上限（字节）

    mcp_proxies: dict[str, dict] = {}  # svc_id -> {"server", "task", "port"}

    @staticmethod
    def _mask_auth(headers: dict) -> dict:
        """脱敏请求头中所有大小写变体的 authorization。"""
        out = {k: v for k, v in headers.items() if k.lower() != "authorization"}
        auth = next((v for k, v in headers.items() if k.lower() == "authorization"), None)
        if auth:
            key = auth[7:] if auth.lower().startswith("bearer ") else auth
            out["authorization"] = "Bearer " + mask_key(key)
        return out

    def _build_mcp_proxy_app(svc_id: str) -> Starlette:
        async def mcp_proxy_handler(request: Request):
            svc = config_store.get_service(svc_id)
            if not svc or not svc.port:
                return JSONResponse({"detail": "MCP 服务未配置或未运行"},
                                    status_code=502)
            upstream = f"http://127.0.0.1:{svc.port}{request.url.path}"
            if request.url.query:
                upstream += "?" + request.url.query
            body = await request.body()
            fwd_headers = {k: v for k, v in request.headers.items()
                           if k.lower() not in {"host", "content-length", "connection",
                                                "accept-encoding", "transfer-encoding",
                                                "upgrade", "proxy-authorization", "keep-alive"}}
            req_headers_s = json.dumps(_mask_auth(fwd_headers), ensure_ascii=False)
            req_body_s = body.decode("utf-8", "replace")
            t0 = time.monotonic()
            client = httpx2.AsyncClient(verify=True, timeout=300.0,
                                        follow_redirects=False)
            try:
                resp = await client.send(
                    httpx2.Request(request.method, upstream, headers=fwd_headers,
                                   content=body),
                    stream=True)
            except httpx2.TimeoutException:
                await client.aclose()
                data_store.add_mcp_cache(
                    svc_id=svc_id, method=request.method, path=request.url.path,
                    status=504, is_stream=False,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    error="upstream timeout", request_headers=req_headers_s,
                    request_body=req_body_s, response_body="")
                return JSONResponse({"detail": "MCP 上游超时"}, status_code=504)
            except httpx2.HTTPError as e:
                await client.aclose()
                data_store.add_mcp_cache(
                    svc_id=svc_id, method=request.method, path=request.url.path,
                    status=502, is_stream=False,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    error=f"{type(e).__name__}: {e}", request_headers=req_headers_s,
                    request_body=req_body_s, response_body="")
                return JSONResponse({"detail": f"无法连接 MCP 上游: {e}"},
                                    status_code=502)

            resp_skip = {"content-length", "connection", "transfer-encoding",
                         "content-encoding", "keep-alive"}
            resp_headers = {k: v for k, v in resp.headers.items()
                            if k.lower() not in resp_skip}
            is_stream = "text/event-stream" in resp.headers.get("content-type", "")
            if not is_stream:
                data = await resp.aread()
                await resp.aclose()
                await client.aclose()
                data_store.add_mcp_cache(
                    svc_id=svc_id, method=request.method, path=request.url.path,
                    status=resp.status_code, is_stream=False,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    error=None, request_headers=req_headers_s,
                    request_body=req_body_s,
                    response_body=data.decode("utf-8", "replace"))
                return Response(content=data, status_code=resp.status_code,
                                headers=resp_headers,
                                media_type=resp.headers.get("content-type"))

            async def _capture():
                parts: list[bytes] = []
                size = 0
                try:
                    async for line in resp.aiter_lines():
                        raw = (line + "\n").encode("utf-8", "replace")
                        if size < MCP_RESP_CAPTURE_LIMIT:
                            chunk = raw[: MCP_RESP_CAPTURE_LIMIT - size]
                            parts.append(chunk)
                            size += len(chunk)
                        yield raw
                finally:
                    data_store.add_mcp_cache(
                        svc_id=svc_id, method=request.method,
                        path=request.url.path, status=resp.status_code,
                        is_stream=True,
                        latency_ms=int((time.monotonic() - t0) * 1000),
                        error=None, request_headers=req_headers_s,
                        request_body=req_body_s,
                        response_body=b"".join(parts).decode("utf-8", "replace"))
                    for closer in (resp.aclose, client.aclose):
                        try:
                            await closer()
                        except Exception:
                            pass

            return StreamingResponse(
                _capture(), media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

        return Starlette(routes=[
            Route("/{path:path}", mcp_proxy_handler,
                  methods=["GET", "POST", "PUT", "DELETE", "PATCH"]),
        ])

    async def _stop_mcp_proxy(svc_id: str) -> None:
        e = mcp_proxies.pop(svc_id, None)
        if not e or e["server"] is None:
            return
        srv, task = e["server"], e["task"]
        srv.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5)
            except Exception:
                pass

    async def _start_mcp_proxy(svc_id: str, port: int) -> None:
        if not _port_free(port):
            raise HTTPException(400, f"MCP 代理端口 {port} 已被占用")
        srv = uvicorn.Server(uvicorn.Config(
            _build_mcp_proxy_app(svc_id), host="127.0.0.1", port=port,
            log_level="warning"))
        mcp_proxies[svc_id] = {"server": srv, "task": None, "port": port}
        task = asyncio.create_task(srv.serve())
        mcp_proxies[svc_id]["task"] = task
        for _ in range(50):  # 等待绑定成功
            if srv.started:
                return
            if task.done():
                mcp_proxies.pop(svc_id, None)
                raise HTTPException(400,
                                    f"MCP 代理端口 {port} 启动失败（端口可能被占用）")
            await asyncio.sleep(0.1)
        raise HTTPException(400, f"MCP 代理端口 {port} 未能在限定时间内启动")

    async def _sync_mcp_proxies() -> None:
        """按配置与服务运行状态同步 MCP 代理端口（即时启停）。"""
        want: dict[str, int] = {}
        for s in config_store.config.mcp_services:
            if s.proxy_port and s.port and mcp.status_of(s.id) == "running":
                want[s.id] = s.proxy_port
        for svc_id in list(mcp_proxies.keys()):
            if svc_id not in want or mcp_proxies[svc_id]["port"] != want[svc_id]:
                await _stop_mcp_proxy(svc_id)
        for svc_id, pport in want.items():
            cur = mcp_proxies.get(svc_id)
            if not cur or cur["port"] != pport:
                try:
                    await _start_mcp_proxy(svc_id, pport)
                except HTTPException:
                    pass  # 端口冲突时跳过该服务的代理，不影响服务本体

    async def post_config(request: Request):
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(400, "无效的 JSON 请求体")
        if not isinstance(data, dict):
            raise HTTPException(400, "需要 JSON 对象")
        proxy_data = data.get("proxy", {})
        if not isinstance(proxy_data, dict):
            raise HTTPException(400, "需要 proxy 对象")
        p = config_store.config.proxy
        eh = proxy_data.get("extra_headers")
        if eh is not None and (not isinstance(eh, dict) or len(eh) > 32):
            raise HTTPException(400, "通用 headers 需为 Key/Value 对象（最多 32 对）")
        if "upstream_api_key" in proxy_data:
            v = str(proxy_data["upstream_api_key"]).strip()
            if "*" in v:
                if p.upstream_api_key and v == mask_key(p.upstream_api_key):
                    proxy_data = {k: x for k, x in proxy_data.items() if k != "upstream_api_key"}
                else:
                    raise HTTPException(400, "不能保存脱敏 Key，请输入完整 Key")
        config_store.update_proxy(proxy_data)

        if "venv_python" in data:
            v = str(data.get("venv_python") or "").strip()
            if v and resolve_python(v) is None:
                raise HTTPException(400, "虚拟环境 Python 地址无效（文件/目录不存在）")
            config_store.update_server({"venv_python": v})

        if "cron_log_lines" in data:
            try:
                n = int(data["cron_log_lines"])
            except (TypeError, ValueError):
                raise HTTPException(400, "保留条数必须是数字")
            config_store.config.cron_log_lines = max(10, min(5000, n))

        if "proxy_listen_port" in data:
            try:
                pport = int(data["proxy_listen_port"])
            except (TypeError, ValueError):
                raise HTTPException(400, "转发服务端口必须是数字")
            if not (0 <= pport <= 65535):
                raise HTTPException(400, "端口超出范围（0 = 与控制台共用端口）")
            if pport != config_store.config.proxy_listen_port:
                if pport and not _port_free(pport):
                    raise HTTPException(400, f"端口 {pport} 已被占用")
                config_store.config.proxy_listen_port = pport
                config_store.save()
                await _sync_proxy_server()

        config_store.save()
        data_store.prune_cache(config_store.config.proxy.max_cache_entries)
        if "heartbeat_interval_seconds" in proxy_data:
            await _apply_heartbeat_interval(
                config_store.config.proxy.heartbeat_interval_seconds)
        return _json(_config_view())

    # ---------------- 模型可用性探测（心跳） ----------------
    hb: dict[str, Any] = {
        "interval": 0,
        "status": "off",  # off / checking / ok / error
        "last_at": None,
        "last_status": None,
        "last_error": None,
        "latency_ms": None,
        "history": deque(maxlen=50),
    }
    hb_task: asyncio.Task | None = None

    async def _heartbeat_once():
        """向 upstream 发一个最小 ping 请求，记录可用性结果。

        心跳只用于可用性探测：不落报文缓存、不计入 token 用量。
        """
        cfg = config_store.config.proxy
        if not cfg.upstream_base_url:
            hb.update(status="error", last_at=time.time(),
                      last_status=None, last_error="未配置上游地址")
        else:
            url = cfg.upstream_base_url.rstrip("/") + "/chat/completions"
            headers = {"Content-Type": "application/json"}
            if cfg.upstream_api_key:
                headers["Authorization"] = "Bearer " + cfg.upstream_api_key
            payload = json.dumps({
                "model": cfg.model_override or "probe",
                "messages": [{"role": "user", "content": "ping"}],
                "stream": False,
            }).encode("utf-8")
            t0 = time.monotonic()
            client = httpx2.AsyncClient(
                verify=cfg.verify_ssl, timeout=cfg.timeout_seconds,
                follow_redirects=False)
            try:
                resp = await client.send(
                    httpx2.Request("POST", url, headers=headers,
                                   content=payload),
                    stream=True)
                raw = await resp.aread()
                st = resp.status_code
                await resp.aclose()
                err = raw[:512].decode("utf-8", "replace") if st >= 400 else None
                hb.update(status="ok" if st < 400 else "error",
                          last_at=time.time(), last_status=st, last_error=err,
                          latency_ms=int((time.monotonic() - t0) * 1000))
            except Exception as e:
                hb.update(status="error", last_at=time.time(),
                          last_status=None, last_error=f"{type(e).__name__}: {e}",
                          latency_ms=int((time.monotonic() - t0) * 1000))
            finally:
                await client.aclose()
        hb["history"].append({
            "at": hb["last_at"], "ok": hb["status"] == "ok",
            "status": hb["last_status"], "latency_ms": hb["latency_ms"],
            "error": hb["last_error"],
        })

    async def _apply_heartbeat_interval(seconds: int):
        """按配置启停心跳任务（保存配置即时生效）。"""
        nonlocal hb_task
        hb["interval"] = max(0, int(seconds or 0))
        if hb_task and not hb_task.done():
            hb_task.cancel()
            try:
                await hb_task
            except BaseException:
                pass
        hb_task = None
        if hb["interval"] <= 0:
            hb["status"] = "off"
            return
        if hb["interval"] > 0:
            async def _loop():
                try:
                    while True:
                        await _heartbeat_once()
                        await asyncio.sleep(hb["interval"])
                except asyncio.CancelledError:
                    pass
            hb["status"] = "checking"
            hb_task = asyncio.create_task(_loop())

    def get_heartbeat(request: Request):
        return _json({
            "interval": hb["interval"],
            "status": hb["status"],
            "last_at": hb["last_at"],
            "last_status": hb["last_status"],
            "last_error": hb["last_error"],
            "latency_ms": hb["latency_ms"],
            "history": list(hb["history"]),
        })

    # ---------------- MCP 工具数量探测（tools/list） ----------------
    mcp_tools: dict[str, dict] = {}  # svc_id -> {"count", "names", "at"}
    mcp_tools_task: asyncio.Task | None = None

    async def _mcp_tools_probe_one(svc) -> dict | None:
        """向运行中的 MCP 服务发 initialize + tools/list，返回工具统计。"""
        base = f"http://127.0.0.1:{svc.port}/mcp"
        hdrs = {"Accept": "application/json, text/event-stream"}
        client = httpx2.AsyncClient(timeout=5.0)
        try:
            r1 = await client.post(base, json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                           "clientInfo": {"name": "ai_proxy",
                                          "version": __version__}}},
                headers=hdrs)
            sess = r1.headers.get("mcp-session-id")
            if sess:
                hdrs["mcp-session-id"] = sess
            await client.post(base, json={"jsonrpc": "2.0",
                                          "method": "notifications/initialized"},
                              headers=hdrs)
            r2 = await client.post(base, json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/list",
                "params": {}}, headers=hdrs)
            obj = None
            ct = r2.headers.get("content-type", "")
            if "application/json" in ct:
                try:
                    cand = json.loads(r2.text)
                    if isinstance(cand, dict) and cand.get("id") == 2:
                        obj = cand
                except ValueError:
                    obj = None
            else:
                for line in r2.text.split("\n"):
                    if not line.startswith("data:"):
                        continue
                    try:
                        cand = json.loads(line[5:].strip())
                    except ValueError:
                        continue
                    if isinstance(cand, dict) and cand.get("id") == 2:
                        obj = cand
                        break
            if obj and isinstance(obj.get("result"), dict):
                tools = obj["result"].get("tools") or []
                names = [str(t.get("name", "")) for t in tools
                         if isinstance(t, dict)]
                return {"count": len(names), "names": names,
                        "at": time.time()}
            return None
        except Exception:
            return None
        finally:
            await client.aclose()

    async def _mcp_tools_loop():
        while True:
            running = [s for s in config_store.config.mcp_services
                       if s.port and mcp.status_of(s.id) == "running"]
            for s in running:
                r = await _mcp_tools_probe_one(s)
                if r:
                    mcp_tools[s.id] = r
            for sid in list(mcp_tools):
                if not any(s.id == sid for s in running):
                    mcp_tools.pop(sid, None)
            await asyncio.sleep(30)

    # ---------------- 用量统计 ----------------
    def get_usage(request: Request):
        days = max(1, min(_int_param(request, "days", 14), 365))
        rows = data_store.usage_rows(days)
        by_day: dict[str, dict[str, Any]] = {}
        by_model: dict[str, dict[str, Any]] = {}
        for r in rows:
            d = by_day.setdefault(
                r["day"], {"day": r["day"], "prompt_tokens": 0,
                           "completion_tokens": 0, "requests": 0, "errors": 0}
            )
            m = by_model.setdefault(
                r["model"], {"model": r["model"], "prompt_tokens": 0,
                             "completion_tokens": 0, "requests": 0, "errors": 0}
            )
            for dst in (d, m):
                dst["prompt_tokens"] += r["prompt_tokens"]
                dst["completion_tokens"] += r["completion_tokens"]
                dst["requests"] += r["requests"]
                dst["errors"] += r["errors"]
        today = date.today()
        days_list: list[dict[str, Any]] = []
        for i in range(days - 1, -1, -1):
            day = (today - timedelta(days=i)).isoformat()
            d = by_day.get(day) or {
                "day": day, "prompt_tokens": 0, "completion_tokens": 0,
                "requests": 0, "errors": 0,
            }
            d["total_tokens"] = d["prompt_tokens"] + d["completion_tokens"]
            days_list.append(d)
        totals = {
            "prompt_tokens": sum(d["prompt_tokens"] for d in days_list),
            "completion_tokens": sum(d["completion_tokens"] for d in days_list),
            "requests": sum(d["requests"] for d in days_list),
            "errors": sum(d["errors"] for d in days_list),
        }
        totals["total_tokens"] = totals["prompt_tokens"] + totals["completion_tokens"]
        month = data_store.usage_sum(today.replace(day=1).isoformat())
        alltime = data_store.usage_sum(None)
        for agg in (month, alltime):
            agg["total_tokens"] = agg["prompt_tokens"] + agg["completion_tokens"]
        return _json({
            "days": days_list,
            "totals": totals,
            "month": month,
            "all": alltime,
            "by_model": sorted(by_model.values(),
                               key=lambda x: x["requests"], reverse=True),
        })

    def usage_hour(request: Request):
        day = request.query_params.get("day", "")
        try:
            date.fromisoformat(day)
        except ValueError:
            raise HTTPException(400, "日期格式无效（需要 YYYY-MM-DD）")
        return _json({"date": day, "hours": data_store.hour_usage(day)})

    def get_latency(request: Request):
        days = max(1, min(_int_param(request, "days", 14), 365))
        return _json({"days": data_store.latency_daily(days)})

    def latency_hour(request: Request):
        day = request.query_params.get("day", "")
        try:
            date.fromisoformat(day)
        except ValueError:
            raise HTTPException(400, "日期格式无效（需要 YYYY-MM-DD）")
        return _json({"date": day, "hours": data_store.hour_latency(day)})

    def usage_reset(request: Request):
        data_store.clear_usage()
        return _json({"ok": True})

    # ---------------- 报文缓存 ----------------
    def list_cache(request: Request):
        limit = _int_param(request, "limit", 100)
        return _json({"items": data_store.list_cache(limit),
                      "count": data_store.cache_count()})

    def cache_detail(request: Request):
        row = data_store.get_cache(int(request.path_params["cid"]))
        if not row:
            raise HTTPException(404, "缓存条目不存在")
        return _json(row)

    def cache_delete(request: Request):
        data_store.delete_cache(int(request.path_params["cid"]))
        return _json({"ok": True})

    def cache_clear(request: Request):
        data_store.clear_cache()
        return _json({"ok": True})

    # ---------------- 错误分析 ----------------
    def errors(request: Request):
        limit = _int_param(request, "limit", 100)
        return _json({"items": data_store.errors(limit),
                      "stats": data_store.error_stats()})

    # ---------------- 配置验证 / 手动请求测试 ----------------
    async def probe(request: Request):
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(400, "无效的 JSON 请求体")
        cfg = config_store.config.proxy
        if not cfg.upstream_base_url:
            raise HTTPException(400, "未配置上游地址")
        body = data.get("body")
        if isinstance(body, (dict, list)):
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            try:
                json.loads(body)
            except ValueError:
                raise HTTPException(400, "请求体不是合法 JSON")
            payload = body.encode("utf-8")
        else:
            raise HTTPException(400, "缺少 body")
        path = str(data.get("path", "/chat/completions"))
        if not path.startswith("/"):
            path = "/" + path
        url = cfg.upstream_base_url.rstrip("/") + path
        payload_dict = body if isinstance(body, dict) else None
        if payload_dict is None and isinstance(body, str):
            try:
                payload_dict = json.loads(body)
            except ValueError:
                payload_dict = None
        if not isinstance(payload_dict, dict):
            payload_dict = None
        model = payload_dict.get("model") if payload_dict else None
        # 与转发一致的 header 优先级：通用 headers > Bearer Key
        headers = {"Content-Type": "application/json"}
        if cfg.upstream_api_key:
            headers["Authorization"] = "Bearer " + cfg.upstream_api_key
        for k, v in (cfg.extra_headers or {}).items():
            headers[k] = v
        stream = bool(data.get("stream")) or (
            isinstance(body, dict) and bool(body.get("stream"))
        )
        t0 = time.monotonic()
        client = httpx2.AsyncClient(
            verify=cfg.verify_ssl, timeout=cfg.timeout_seconds, follow_redirects=False
        )
        try:
            req = httpx2.Request("POST", url, headers=headers, content=payload)
            resp = await client.send(req, stream=True)
            if stream:
                lines: list[str] = []
                n = 0
                async for line in resp.aiter_lines():
                    n += 1
                    if line:
                        lines.append(line)
                    if len(lines) >= 300:
                        break
                await resp.aclose()
                latency = int((time.monotonic() - t0) * 1000)
                sse_text = "\n".join(lines)
                proxy.record_probe(request, path.lstrip("/"), resp.status_code,
                                   True, model, latency, None, headers, payload,
                                   sse_text.encode("utf-8"), payload_dict, cfg)
                return _json({
                    "ok": resp.status_code < 400,
                    "status": resp.status_code,
                    "latency_ms": latency,
                    "stream": True,
                    "lines": n,
                    "content_type": resp.headers.get("content-type", ""),
                    "body": sse_text[:65536],
                })
            raw = await resp.aread()
            await resp.aclose()
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = "<binary> " + raw.hex()
            latency = int((time.monotonic() - t0) * 1000)
            proxy.record_probe(request, path.lstrip("/"), resp.status_code,
                               False, model, latency, None, headers, payload,
                               raw, payload_dict, cfg)
            return _json({
                "ok": resp.status_code < 400,
                "status": resp.status_code,
                "latency_ms": latency,
                "stream": False,
                "content_type": resp.headers.get("content-type", ""),
                "body": text[:65536],
            })
        except httpx2.TimeoutException:
            msg = f"upstream timeout after {cfg.timeout_seconds:g}s"
            proxy.record_probe(request, path.lstrip("/"), 504, stream, model,
                               int((time.monotonic() - t0) * 1000), msg,
                               headers, payload, b"", payload_dict, cfg)
            return _json({"ok": False,
                          "error": f"上游超时（{cfg.timeout_seconds:g}s）"})
        except httpx2.HTTPError as e:
            msg = f"{type(e).__name__}: {e}"
            proxy.record_probe(request, path.lstrip("/"), 502, stream, model,
                               int((time.monotonic() - t0) * 1000), msg,
                               headers, payload, b"", payload_dict, cfg)
            return _json({"ok": False, "error": msg})
        finally:
            await client.aclose()

    # ---------------- 定时任务 ----------------
    def _cron_job(job_id: str):
        return next((j for j in config_store.config.cron_jobs
                     if j.id == job_id), None)

    def cron_list(request: Request):
        items = []
        for j in config_store.config.cron_jobs:
            running = cron_mgr.is_running(j.id)
            items.append({
                "id": j.id, "name": j.name, "script": j.script,
                "cron": j.cron, "enabled": j.enabled,
                "status": cron_mgr.status_of(j.id),
                "executing": running,
                "pid": cron_mgr.procs[j.id].pid if running else None,
            })
        return _json({"items": items,
                      "cron_log_lines": config_store.config.cron_log_lines})

    async def cron_create(request: Request):
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(400, "无效的 JSON 请求体")
        name = str(data.get("name", "")).strip()
        if not name:
            raise HTTPException(400, "请填写任务名称")
        script = str(data.get("script", "")).strip()
        if not script or not Path(script).is_file():
            raise HTTPException(400, "脚本文件不存在，请填写绝对路径")
        try:
            expr = validate_cron(str(data.get("cron", "")).strip())
        except ValueError as e:
            raise HTTPException(400, f"cron 表达式非法：{e}")
        job = CronJob(id=uuid.uuid4().hex[:12], name=name, script=script,
                      cron=expr, enabled=bool(data.get("enabled", False)))
        config_store.config.cron_jobs.append(job)
        config_store.save()
        if job.enabled:
            cron_mgr.start(job.id)
        return _json({"ok": True, "id": job.id})

    async def cron_update(request: Request):
        job = _cron_job(request.path_params["job_id"])
        if not job:
            raise HTTPException(404, "任务不存在")
        if job.id in cron_mgr.started:
            raise HTTPException(409, "任务已启动，请先停止再编辑")
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(400, "无效的 JSON 请求体")
        if "name" in data:
            name = str(data["name"]).strip()
            if not name:
                raise HTTPException(400, "任务名称不能为空")
            job.name = name
        if "script" in data:
            script = str(data["script"]).strip()
            if not script or not Path(script).is_file():
                raise HTTPException(400, "脚本文件不存在，请填写绝对路径")
            job.script = script
        if "cron" in data:
            try:
                job.cron = validate_cron(str(data["cron"]).strip())
            except ValueError as e:
                raise HTTPException(400, f"cron 表达式非法：{e}")
        if "enabled" in data:
            job.enabled = bool(data["enabled"])
        config_store.save()
        return _json({"ok": True})

    async def cron_delete(request: Request):
        job = _cron_job(request.path_params["job_id"])
        if not job:
            raise HTTPException(404, "任务不存在")
        if job.id in cron_mgr.started:
            raise HTTPException(409, "任务已启动，请先停止再删除")
        config_store.config.cron_jobs = [j for j in config_store.config.cron_jobs
                                         if j.id != job.id]
        config_store.save()
        return _json({"ok": True})  # 执行历史保留，便于回看

    async def cron_start(request: Request):
        job = _cron_job(request.path_params["job_id"])
        if not job:
            raise HTTPException(404, "任务不存在")
        cron_mgr.start(job.id)
        return _json({"ok": True})

    async def cron_stop(request: Request):
        job = _cron_job(request.path_params["job_id"])
        if not job:
            raise HTTPException(404, "任务不存在")
        cron_mgr.stop(job.id)
        return _json({"ok": True})

    async def cron_logs(request: Request):
        job_id = request.query_params.get("job_id") or None
        limit = max(1, min(500, _int_param(request, "limit", 100)))
        return _json({"items": data_store.list_cron_logs(job_id=job_id,
                                                         limit=limit)})

    async def cron_log_detail(request: Request):
        try:
            lid = int(request.path_params["lid"])
        except ValueError:
            raise HTTPException(400, "日志 ID 非法")
        row = data_store.get_cron_log(lid)
        if not row:
            raise HTTPException(404, "日志不存在")
        return _json(row)

    async def cron_logs_clear(request: Request):
        try:
            data = await request.json()
        except ValueError:
            data = {}
        job_id = data.get("job_id") if isinstance(data, dict) else None
        data_store.clear_cron_logs(str(job_id) if job_id else None)
        return _json({"ok": True})

    # ---------------- MCP 服务 ----------------
    def mcp_list(request: Request):
        items = mcp.list_services()
        for it in items:
            it["tools"] = mcp_tools.get(it["id"])
        return _json({"items": items})

    async def mcp_create(request: Request):
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(400, "无效的 JSON 请求体")
        name = str(data.get("name", "")).strip()
        file = str(data.get("file", "")).strip()
        command = str(data.get("command", "")).strip()
        if not name or (not file and not command):
            raise HTTPException(400, "name 必填，且需要 file 或 command 之一")
        port = data.get("port")
        port = int(port) if port not in (None, "") else None
        if file and not port:
            raise HTTPException(400, "file 模式需要指定端口")
        host = str(data.get("host", "127.0.0.1") or "127.0.0.1")
        if host not in ("127.0.0.1", "0.0.0.0"):
            raise HTTPException(400, "host 只能是 127.0.0.1 或 0.0.0.0")
        pport = data.get("proxy_port")
        pport = int(pport) if pport not in (None, "") else 0
        if not (0 <= pport <= 65535):
            raise HTTPException(400, "MCP 代理端口超出范围（0 = 不代理）")
        if pport and not _port_free(pport):
            raise HTTPException(400, f"MCP 代理端口 {pport} 已被占用")
        svc = McpService(
            id=uuid.uuid4().hex[:12], name=name, file=file, command=command,
            attr=str(data.get("attr", "app") or "app"), port=port, host=host,
            proxy_port=pport,
            enabled=bool(data.get("enabled", False)),
            log_lines=max(10, min(5000, int(data.get("log_lines", 200) or 200))),
        )
        config_store.config.mcp_services.append(svc)
        config_store.save()
        if svc.enabled:
            mcp.start(svc.id)
        await _sync_mcp_proxies()
        return _json({"ok": True, "id": svc.id})

    async def mcp_update(request: Request):
        svc_id = request.path_params["svc_id"]
        svc = config_store.get_service(svc_id)
        if not svc:
            raise HTTPException(404, "服务不存在")
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(400, "无效的 JSON 请求体")
        running = mcp.status_of(svc_id) == "running"
        if "name" in data:
            svc.name = str(data["name"]).strip() or svc.name
        if "file" in data:
            if running:
                raise HTTPException(409, "请先停止服务再修改启动参数")
            svc.file = str(data["file"]).strip()
        if "command" in data:
            if running:
                raise HTTPException(409, "请先停止服务再修改启动参数")
            svc.command = str(data["command"]).strip()
        if "attr" in data:
            svc.attr = str(data["attr"]).strip() or "app"
        if "port" in data:
            port = data["port"]
            svc.port = int(port) if port not in (None, "") else None
        if "host" in data:
            h = str(data["host"] or "127.0.0.1")
            if h not in ("127.0.0.1", "0.0.0.0"):
                raise HTTPException(400, "host 只能是 127.0.0.1 或 0.0.0.0")
            svc.host = h
        if "proxy_port" in data:
            pport = data["proxy_port"]
            pport = int(pport) if pport not in (None, "") else 0
            if not (0 <= pport <= 65535):
                raise HTTPException(400, "MCP 代理端口超出范围（0 = 不代理）")
            if pport and not _port_free(pport):
                raise HTTPException(400, f"MCP 代理端口 {pport} 已被占用")
            svc.proxy_port = pport
        if "enabled" in data:
            svc.enabled = bool(data["enabled"])
        if "log_lines" in data:
            svc.log_lines = max(10, min(5000, int(data["log_lines"] or 200)))
        if svc.file and not svc.port:
            raise HTTPException(400, "file 模式需要指定端口")
        config_store.save()
        await _sync_mcp_proxies()
        return _json({"ok": True})

    async def mcp_delete(request: Request):
        svc_id = request.path_params["svc_id"]
        svc = config_store.get_service(svc_id)
        if not svc:
            raise HTTPException(404, "服务不存在")
        if mcp.status_of(svc_id) == "running":
            raise HTTPException(409, "服务正在运行，请先停止再删除")
        mcp.stop(svc_id)
        config_store.config.mcp_services = [
            s for s in config_store.config.mcp_services if s.id != svc_id
        ]
        data_store.clear_mcp_log(svc_id)
        data_store.clear_mcp_cache_svc(svc_id)
        config_store.save()
        await _sync_mcp_proxies()
        return _json({"ok": True})

    async def mcp_start(request: Request):
        ok, msg = mcp.start(request.path_params["svc_id"])
        if not ok:
            raise HTTPException(400, msg)
        await _sync_mcp_proxies()
        return _json({"ok": True})

    async def mcp_stop(request: Request):
        ok, msg = mcp.stop(request.path_params["svc_id"])
        if not ok:
            raise HTTPException(400, msg)
        await _sync_mcp_proxies()
        return _json({"ok": True})

    async def mcp_restart(request: Request):
        ok, msg = mcp.restart(request.path_params["svc_id"])
        if not ok:
            raise HTTPException(400, msg)
        await _sync_mcp_proxies()
        return _json({"ok": True})

    # ---------------- MCP 报文缓存 API ----------------
    def mcp_cache_list(request: Request):
        limit = _int_param(request, "limit", 100)
        svc_id = request.query_params.get("svc_id", "") or None
        items = data_store.list_mcp_cache(limit, svc_id)
        names = {s.id: s.name for s in config_store.config.mcp_services}
        for it in items:
            it["svc_name"] = names.get(it["svc_id"], "（已删除服务）")
        return _json({"items": items, "count": len(items)})

    def mcp_cache_detail(request: Request):
        d = data_store.get_mcp_cache(int(request.path_params["cid"]))
        if not d:
            raise HTTPException(404, "缓存条目不存在")
        return _json(d)

    def mcp_cache_clear(request: Request):
        data_store.clear_mcp_cache()
        return _json({"ok": True})

    # ---------------- LLM 代理 ----------------
    async def llm_proxy(request: Request):
        return await proxy.handle(request, request.path_params.get("path", ""))

    async def llm_proxy_root(request: Request):
        return await proxy.handle(request, "")

    # ---------------- Web 控制台 ----------------
    def index(request: Request):
        return FileResponse(str(WEB_DIR / "index.html"))

    app = Starlette(
        routes=[
            Route("/api/health", health, methods=["GET"]),
            Route("/api/config", get_config, methods=["GET"]),
            Route("/api/config", post_config, methods=["POST"]),
            Route("/api/heartbeat", get_heartbeat, methods=["GET"]),
            Route("/api/usage", get_usage, methods=["GET"]),
            Route("/api/usage/hour", usage_hour, methods=["GET"]),
            Route("/api/latency", get_latency, methods=["GET"]),
            Route("/api/latency/hour", latency_hour, methods=["GET"]),
            Route("/api/usage/reset", usage_reset, methods=["POST"]),
            Route("/api/cache", list_cache, methods=["GET"]),
            Route("/api/cache/clear", cache_clear, methods=["POST"]),
            Route("/api/cache/{cid}", cache_detail, methods=["GET"]),
            Route("/api/cache/{cid}", cache_delete, methods=["DELETE"]),
            Route("/api/errors", errors, methods=["GET"]),
            Route("/api/probe", probe, methods=["POST"]),
            Route("/api/cron", cron_list, methods=["GET"]),
            Route("/api/cron", cron_create, methods=["POST"]),
            Route("/api/cron/logs", cron_logs, methods=["GET"]),
            Route("/api/cron/logs/clear", cron_logs_clear, methods=["POST"]),
            Route("/api/cron/logs/{lid}", cron_log_detail, methods=["GET"]),
            Route("/api/cron/{job_id}", cron_update, methods=["PUT"]),
            Route("/api/cron/{job_id}", cron_delete, methods=["DELETE"]),
            Route("/api/cron/{job_id}/start", cron_start, methods=["POST"]),
            Route("/api/cron/{job_id}/stop", cron_stop, methods=["POST"]),
            Route("/api/mcp", mcp_list, methods=["GET"]),
            Route("/api/mcp", mcp_create, methods=["POST"]),
            Route("/api/mcp/cache", mcp_cache_list, methods=["GET"]),
            Route("/api/mcp/cache/clear", mcp_cache_clear, methods=["POST"]),
            Route("/api/mcp/cache/{cid}", mcp_cache_detail, methods=["GET"]),
            Route("/api/mcp/{svc_id}", mcp_update, methods=["PUT"]),
            Route("/api/mcp/{svc_id}", mcp_delete, methods=["DELETE"]),
            Route("/api/mcp/{svc_id}/start", mcp_start, methods=["POST"]),
            Route("/api/mcp/{svc_id}/stop", mcp_stop, methods=["POST"]),
            Route("/api/mcp/{svc_id}/restart", mcp_restart, methods=["POST"]),
            Route("/", index, methods=["GET"]),
            Mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static"),
            Route("/{path:path}", llm_proxy,
                  methods=["GET", "POST", "PUT", "DELETE", "PATCH"]),
        ],
        lifespan=lifespan,
        exception_handlers={HTTPException: _http_exception_handler},
    )

    return app
