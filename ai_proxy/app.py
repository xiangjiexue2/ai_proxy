"""FastAPI 应用：Web 控制台 + 配置 API + LLM 代理，共用一个端口。"""
from __future__ import annotations

import asyncio
import http.client
import json
import os
import subprocess
import sys
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .config import ConfigStore, McpService, mask_key
from .mcp import McpManager
from .proxy import ProxyHandler
from .store import DataStore

WEB_DIR = Path(__file__).parent / "web"


def create_app(data_dir: str | Path) -> FastAPI:
    data_dir = Path(data_dir).resolve()
    root = str(Path(__file__).resolve().parent.parent)
    config_store = ConfigStore(data_dir)
    data_store = DataStore(data_dir / "ai_proxy.db")
    mcp = McpManager(config_store)
    proxy = ProxyHandler(config_store, data_store)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        mcp.bind_loop(asyncio.get_running_loop(), root)
        mcp.auto_start()
        try:
            yield
        finally:
            mcp.stop_all()
            data_store.close()

    app = FastAPI(title="ai_proxy", version=__version__, lifespan=lifespan)

    # ---------------- 健康检查 ----------------
    @app.get("/api/health")
    def health():
        return {"ok": True, "version": __version__, "time": time.time()}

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
                "body_truncate_bytes": p.body_truncate_bytes,
            },
            "server": {
                "version": __version__,
                "data_dir": str(data_dir),
                "listen_host": c.listen_host or "127.0.0.1",
                "listen_port": c.listen_port or 8700,
            },
        }

    @app.get("/api/config")
    def get_config():
        return _config_view()

    async def _schedule_restart(request: Request, new_port: int) -> None:
        """派生新进程（按新端口启动），确认就绪后优雅退出当前进程。"""
        server = getattr(request.app.state, "server", None)
        if server is None:
            raise HTTPException(409, "当前运行方式不支持热重启，请手动重启")
        cmd = [sys.executable, "-m", "ai_proxy", "--data-dir", str(data_dir)]
        kwargs: dict = dict(
            cwd=root, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if os.name == "nt":
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
            )
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **kwargs)

        def _check() -> bool:
            try:
                c = http.client.HTTPConnection("127.0.0.1", new_port, timeout=1)
                c.request("GET", "/api/health")
                r = c.getresponse()
                r.read()
                ok = r.status == 200
                c.close()
                return ok
            except OSError:
                return False

        loop = asyncio.get_running_loop()
        for _ in range(50):  # 最多等待约 10 秒
            if proc.poll() is not None:
                raise HTTPException(500, "新进程已退出，重启失败（当前服务不受影响）")
            if await loop.run_in_executor(None, _check):
                server.should_exit = True
                return
            await asyncio.sleep(0.2)
        proc.kill()
        raise HTTPException(500, "新进程未在限定时间内就绪，重启失败（当前服务不受影响）")

    @app.post("/api/config")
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
        if "upstream_api_key" in proxy_data:
            v = str(proxy_data["upstream_api_key"]).strip()
            if "*" in v:
                if p.upstream_api_key and v == mask_key(p.upstream_api_key):
                    proxy_data = {k: x for k, x in proxy_data.items() if k != "upstream_api_key"}
                else:
                    raise HTTPException(400, "不能保存脱敏 Key，请输入完整 Key")
        config_store.update_proxy(proxy_data)

        restarting = False
        if "listen_host" in data or "listen_port" in data:
            c = config_store.config
            cur_host = c.listen_host or "127.0.0.1"
            cur_port = c.listen_port or 8700
            new_host = str(data.get("listen_host", cur_host)).strip() or cur_host
            try:
                new_port = int(data.get("listen_port", cur_port))
            except (TypeError, ValueError):
                raise HTTPException(400, "端口必须是数字")
            if not (1 <= new_port <= 65535):
                raise HTTPException(400, "端口超出范围")
            if (new_host, new_port) != (cur_host, cur_port):
                config_store.update_server({"listen_host": new_host, "listen_port": new_port})
                config_store.save()
                data_store.prune_cache(config_store.config.proxy.max_cache_entries)
                await _schedule_restart(request, new_port)
                restarting = True
                out = _config_view()
                out["restarting"] = True
                return out
        config_store.save()
        data_store.prune_cache(config_store.config.proxy.max_cache_entries)
        out = _config_view()
        out["restarting"] = restarting
        return out

    # ---------------- 用量统计 ----------------
    @app.get("/api/usage")
    def get_usage(days: int = 14):
        days = max(1, min(int(days), 365))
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
        return {
            "days": days_list,
            "totals": totals,
            "month": month,
            "all": alltime,
            "by_model": sorted(by_model.values(),
                               key=lambda x: x["requests"], reverse=True),
        }

    @app.get("/api/usage/hour")
    def usage_hour(day: str):
        try:
            date.fromisoformat(day)
        except ValueError:
            raise HTTPException(400, "日期格式无效（需要 YYYY-MM-DD）")
        return {"date": day, "hours": data_store.hour_usage(day)}

    @app.post("/api/usage/reset")
    def usage_reset():
        data_store.clear_usage()
        return {"ok": True}

    # ---------------- 报文缓存 ----------------
    @app.get("/api/cache")
    def list_cache(limit: int = 100):
        return {"items": data_store.list_cache(limit),
                "count": data_store.cache_count()}

    @app.get("/api/cache/{cid}")
    def cache_detail(cid: int):
        row = data_store.get_cache(cid)
        if not row:
            raise HTTPException(404, "缓存条目不存在")
        return row

    @app.delete("/api/cache/{cid}")
    def cache_delete(cid: int):
        data_store.delete_cache(cid)
        return {"ok": True}

    @app.post("/api/cache/clear")
    def cache_clear():
        data_store.clear_cache()
        return {"ok": True}

    # ---------------- 错误分析 ----------------
    @app.get("/api/errors")
    def errors(limit: int = 100):
        return {"items": data_store.errors(limit),
                "stats": data_store.error_stats()}

    # ---------------- 配置验证 / 手动请求测试 ----------------
    @app.post("/api/probe")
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
        headers = {"Content-Type": "application/json"}
        if cfg.upstream_api_key:
            headers["Authorization"] = "Bearer " + cfg.upstream_api_key
        stream = bool(data.get("stream")) or (
            isinstance(body, dict) and bool(body.get("stream"))
        )
        t0 = time.monotonic()
        client = httpx.AsyncClient(
            verify=cfg.verify_ssl, timeout=cfg.timeout_seconds, follow_redirects=False
        )
        try:
            req = httpx.Request("POST", url, headers=headers, content=payload)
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
                return {
                    "ok": resp.status_code < 400,
                    "status": resp.status_code,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "stream": True,
                    "lines": n,
                    "content_type": resp.headers.get("content-type", ""),
                    "body": "\n".join(lines)[:65536],
                }
            raw = await resp.aread()
            await resp.aclose()
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = "<binary> " + raw.hex()
            return {
                "ok": resp.status_code < 400,
                "status": resp.status_code,
                "latency_ms": int((time.monotonic() - t0) * 1000),
                "stream": False,
                "content_type": resp.headers.get("content-type", ""),
                "body": text[:65536],
            }
        except httpx.TimeoutException:
            return {"ok": False, "error": f"上游超时（{cfg.timeout_seconds:g}s）"}
        except httpx.HTTPError as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        finally:
            await client.aclose()

    # ---------------- MCP 服务 ----------------
    @app.get("/api/mcp")
    def mcp_list():
        return {"items": mcp.list_services()}

    @app.post("/api/mcp")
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
        svc = McpService(
            id=uuid.uuid4().hex[:12], name=name, file=file, command=command,
            attr=str(data.get("attr", "app") or "app"), port=port,
            enabled=bool(data.get("enabled", False)),
            log_lines=max(10, min(5000, int(data.get("log_lines", 200) or 200))),
        )
        config_store.config.mcp_services.append(svc)
        config_store.save()
        if svc.enabled:
            mcp.start(svc.id)
        return {"ok": True, "id": svc.id}

    @app.put("/api/mcp/{svc_id}")
    async def mcp_update(svc_id: str, request: Request):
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
        if "enabled" in data:
            svc.enabled = bool(data["enabled"])
        if "log_lines" in data:
            svc.log_lines = max(10, min(5000, int(data["log_lines"] or 200)))
        if svc.file and not svc.port:
            raise HTTPException(400, "file 模式需要指定端口")
        config_store.save()
        return {"ok": True}

    @app.delete("/api/mcp/{svc_id}")
    def mcp_delete(svc_id: str):
        svc = config_store.get_service(svc_id)
        if not svc:
            raise HTTPException(404, "服务不存在")
        mcp.stop(svc_id)
        config_store.config.mcp_services = [
            s for s in config_store.config.mcp_services if s.id != svc_id
        ]
        config_store.save()
        return {"ok": True}

    @app.post("/api/mcp/{svc_id}/start")
    def mcp_start(svc_id: str):
        ok, msg = mcp.start(svc_id)
        if not ok:
            raise HTTPException(400, msg)
        return {"ok": True}

    @app.post("/api/mcp/{svc_id}/stop")
    def mcp_stop(svc_id: str):
        ok, msg = mcp.stop(svc_id)
        if not ok:
            raise HTTPException(400, msg)
        return {"ok": True}

    @app.post("/api/mcp/{svc_id}/restart")
    def mcp_restart(svc_id: str):
        ok, msg = mcp.restart(svc_id)
        if not ok:
            raise HTTPException(400, msg)
        return {"ok": True}

    # ---------------- LLM 代理 ----------------
    @app.api_route("/v1/{path:path}",
                   methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    async def llm_proxy(request: Request, path: str):
        return await proxy.handle(request, path)

    @app.api_route("/v1", methods=["GET", "POST"])
    async def llm_proxy_root(request: Request):
        return await proxy.handle(request, "")

    # ---------------- Web 控制台 ----------------
    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(str(WEB_DIR / "index.html"))

    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    return app
