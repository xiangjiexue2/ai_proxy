"""LLM 转发：流式（SSE）与一次性两种模式。

- 上游 Bearer Key 可配置，替换客户端的 Authorization
- verify_ssl=False 时禁用证书校验
- 按天记录 token 用量（优先取上游 usage 字段，缺失时本地估算）
- 每次请求/响应全文缓存（条数上限可配），便于事后查找报错
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import date

import httpx2
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from .config import ConfigStore, mask_key
from .store import DataStore

SKIP_REQUEST_HEADERS = {
    "host", "content-length", "connection", "accept-encoding",
    "transfer-encoding", "upgrade", "proxy-authorization",
}
SKIP_RESPONSE_HEADERS = {
    "content-length", "connection", "transfer-encoding",
    "content-encoding", "keep-alive",
}

_CJK = re.compile(r"[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef\u3000-\u303f]")


def _count(text: str) -> tuple[int, int]:
    cjk = len(_CJK.findall(text))
    return cjk, len(text) - cjk


def estimate_tokens(text: str) -> int:
    """粗略 token 估算：CJK 字符 ≈ 1 token，其他 ≈ 4 字符/token。"""
    cjk, other = _count(text)
    return cjk + (other + 3) // 4


def estimate_prompt_tokens(payload) -> int:
    """从 chat-completions 请求体粗略估算 prompt tokens。"""
    cjk = 0
    other = 0
    if isinstance(payload, dict):
        for msg in payload.get("messages") or []:
            if not isinstance(msg, dict):
                continue
            c = msg.get("content")
            if isinstance(c, str):
                a, b = _count(c)
                cjk += a
                other += b
            elif isinstance(c, list):
                for p in c:
                    if isinstance(p, dict) and isinstance(p.get("text"), str):
                        a, b = _count(p["text"])
                        cjk += a
                        other += b
            other += 4  # 每条消息的结构开销
        other += 3
    return cjk + (other + 3) // 4


def _ms(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


def agg_sse(text: str) -> tuple[int, int, dict | None]:
    """聚合 SSE 文本，返回 (CJK 字符数, 非 CJK 字符数, usage)。"""
    cjk = other = 0
    usage: dict | None = None
    for line in text.split("\n"):
        t = line.strip()
        if not t.startswith("data:"):
            continue
        data = t[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            chunk = json.loads(data)
        except ValueError:
            continue
        if not isinstance(chunk, dict):
            continue
        u = chunk.get("usage")
        if isinstance(u, dict):
            usage = u
        for ch in chunk.get("choices") or []:
            if not isinstance(ch, dict):
                continue
            delta = (ch.get("delta") or {}).get("content")
            if isinstance(delta, str):
                a, b = _count(delta)
                cjk += a
                other += b
    return cjk, other, usage


class ProxyHandler:
    def __init__(self, config_store: ConfigStore, data_store: DataStore):
        self.cfg = config_store
        self.db = data_store

    async def handle(self, request: Request, path: str):
        cfg = self.cfg.config.proxy
        if not cfg.upstream_base_url:
            return JSONResponse(
                {"error": {"message": "ai_proxy: upstream_base_url not configured",
                           "type": "ai_proxy_config_error", "code": "no_upstream"}},
                status_code=503,
            )

        upstream_url = cfg.upstream_base_url.rstrip("/") + "/" + path
        if request.url.query:
            upstream_url += "?" + request.url.query

        body = await request.body()
        payload: dict | None = None
        model: str | None = None
        try:
            payload = json.loads(body) if body else None
            if isinstance(payload, dict):
                model = payload.get("model")
                if cfg.model_override:
                    payload["model"] = cfg.model_override
                    model = cfg.model_override
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except (ValueError, TypeError):
            payload = None

        is_stream = bool(isinstance(payload, dict) and payload.get("stream"))

        # Header 优先级：通用 headers（最高）> Bearer Key > 下游透传
        headers = {
            k.lower(): v for k, v in request.headers.items()
            if k.lower() not in SKIP_REQUEST_HEADERS
        }
        if cfg.upstream_api_key:
            headers["authorization"] = f"Bearer {cfg.upstream_api_key}"
        for k, v in (cfg.extra_headers or {}).items():
            headers[k.lower()] = v

        t0 = time.monotonic()
        today = date.today().isoformat()
        client = httpx2.AsyncClient(
            verify=cfg.verify_ssl, timeout=cfg.timeout_seconds, follow_redirects=True
        )

        try:
            upstream_req = httpx2.Request(request.method, upstream_url,
                                         headers=headers, content=body)
            resp = await client.send(upstream_req, stream=True)
        except httpx2.TimeoutException:
            await client.aclose()
            msg = f"upstream timeout after {cfg.timeout_seconds:g}s"
            self._record(request, path, 504, is_stream, model, None, None,
                         _ms(t0), msg, headers, body, b"", cfg)
            return JSONResponse(
                {"error": {"message": msg, "type": "ai_proxy_upstream_error",
                           "code": "timeout"}},
                status_code=504,
            )
        except httpx2.HTTPError as e:
            await client.aclose()
            msg = f"{type(e).__name__}: {e}"
            self._record(request, path, 502, is_stream, model, None, None,
                         _ms(t0), msg, headers, body, b"", cfg)
            return JSONResponse(
                {"error": {"message": f"upstream connection failed: {e}",
                           "type": "ai_proxy_upstream_error", "code": "connect_error"}},
                status_code=502,
            )

        # ---- 上游报错：原样透传并缓存 ----
        if resp.status_code >= 400:
            data = await resp.aread()
            await resp.aclose()
            await client.aclose()
            text = data[:2048].decode("utf-8", "replace")
            self._record(request, path, resp.status_code, is_stream, model,
                         None, None, _ms(t0), text, headers, body, data, cfg)
            return Response(
                content=data, status_code=resp.status_code,
                headers=self._resp_headers(resp),
                media_type=resp.headers.get("content-type"),
            )

        # ---- 一次性响应 ----
        if not is_stream:
            data = await resp.aread()
            await resp.aclose()
            await client.aclose()
            prompt_t: int | None = None
            completion_t: int | None = None
            try:
                j = json.loads(data)
                u = (j or {}).get("usage") or {}
                prompt_t = int(u.get("prompt_tokens") or 0) or None
                completion_t = int(u.get("completion_tokens") or 0) or None
            except (ValueError, TypeError, AttributeError):
                pass
            if prompt_t is None:
                prompt_t = estimate_prompt_tokens(payload)
            if completion_t is None:
                completion_t = 0
            self.db.record_usage(today, model or "unknown", prompt_t, completion_t, False)
            self._record(request, path, resp.status_code, is_stream, model,
                         prompt_t, completion_t, _ms(t0), None, headers, body, data, cfg)
            return Response(
                content=data, status_code=resp.status_code,
                headers=self._resp_headers(resp),
                media_type=resp.headers.get("content-type"),
            )

        # ---- 流式（SSE）透传 ----
        return StreamingResponse(
            self._stream(resp, client, request, path, payload, model, t0,
                         headers, body, cfg, today),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def _stream(self, resp, client, request, path, payload, model, t0,
                      headers, body, cfg, today):
        cjk = 0
        other = 0
        usage: dict | None = None
        error: str | None = None
        done = False  # 是否已收到 data: [DONE]（流已完整交付的标记）
        out_parts: list[bytes] = []
        try:
            async for line in resp.aiter_lines():
                raw = (line + "\n").encode("utf-8", "replace")
                out_parts.append(raw)
                if line.startswith("data:"):
                    data = line[5:].strip()
                    if data == "[DONE]":
                        done = True
                    elif data:
                        try:
                            chunk = json.loads(data)
                        except ValueError:
                            chunk = None
                        if isinstance(chunk, dict):
                            u = chunk.get("usage")
                            if isinstance(u, dict):
                                usage = u
                            for ch in chunk.get("choices") or []:
                                if not isinstance(ch, dict):
                                    continue
                                delta = (ch.get("delta") or {}).get("content")
                                if isinstance(delta, str) and delta:
                                    a, b = _count(delta)
                                    cjk += a
                                    other += b
                yield raw
        except asyncio.CancelledError:
            # 已收到 [DONE] 说明内容已完整交付，客户端随后挂断属正常结束，不计错误
            error = None if done else "client disconnected"
            raise
        except GeneratorExit:
            error = None if done else "client disconnected"
            raise
        except httpx2.HTTPError as e:
            error = f"{type(e).__name__}: {e}"
        finally:
            prompt_t: int | None = None
            completion_t: int | None = None
            if usage:
                prompt_t = int(usage.get("prompt_tokens") or 0)
                completion_t = int(usage.get("completion_tokens") or 0)
            if not prompt_t and not completion_t:
                prompt_t = estimate_prompt_tokens(payload)
                completion_t = cjk + (other + 3) // 4
            try:
                self.db.record_usage(today, model or "unknown", prompt_t,
                                     completion_t, bool(error))
                self._record(request, path, resp.status_code, True, model,
                             prompt_t, completion_t, _ms(t0), error,
                             headers, body, b"".join(out_parts), cfg)
            except Exception:
                pass
            for closer in (resp.aclose, client.aclose):
                try:
                    await closer()
                except Exception:
                    pass

    def record_probe(self, request, path: str, status: int, is_stream: bool,
                     model: str | None, latency_ms: int, error: str | None,
                     headers: dict, body: bytes, response_bytes: bytes,
                     payload: dict | None, cfg) -> None:
        """手动测试（probe）请求同样计入缓存与 token 统计。"""
        try:
            today = date.today().isoformat()
            prompt_t: int | None = None
            completion_t: int | None = None
            if error is None and status < 400:
                if is_stream:
                    cjk, other, usage = agg_sse(response_bytes.decode("utf-8", "replace"))
                    if usage:
                        prompt_t = int(usage.get("prompt_tokens") or 0) or None
                        completion_t = int(usage.get("completion_tokens") or 0) or None
                    if not prompt_t and not completion_t:
                        prompt_t = estimate_prompt_tokens(payload)
                        completion_t = cjk + (other + 3) // 4
                else:
                    try:
                        j = json.loads(response_bytes.decode("utf-8", "replace"))
                        u = (j or {}).get("usage") or {}
                        prompt_t = int(u.get("prompt_tokens") or 0) or None
                        completion_t = int(u.get("completion_tokens") or 0) or None
                    except (ValueError, TypeError, AttributeError):
                        pass
                    if prompt_t is None:
                        prompt_t = estimate_prompt_tokens(payload)
                    if completion_t is None:
                        completion_t = 0
                self.db.record_usage(today, model or "unknown", prompt_t,
                                     completion_t, False)
            self._record(request, path, status, is_stream, model,
                         prompt_t, completion_t, latency_ms, error,
                         headers, body, response_bytes, cfg)
        except Exception:
            pass

    # ---------- 辅助 ----------
    @staticmethod
    def _resp_headers(resp) -> dict[str, str]:
        return {
            k: v for k, v in resp.headers.items()
            if k.lower() not in SKIP_RESPONSE_HEADERS
        }

    def _record(self, request, path, status, is_stream, model,
                prompt_t, completion_t, latency_ms, error, headers,
                body, response_bytes, cfg) -> None:
        # 脱敏：authorization 归一为小写单条；其余敏感键（含 key/token/secret）
        # 同样脱敏，避免残留未脱敏的真实 Key
        h: dict[str, str] = {}
        for k, v in headers.items():
            lk = k.lower()
            if lk == "authorization":
                key = v[7:] if v.lower().startswith("bearer ") else v
                h["authorization"] = "Bearer " + mask_key(key)
            elif any(t in lk for t in ("key", "token", "secret")):
                h[lk] = mask_key(v)
            else:
                h[lk] = v
        body_s = (
            body.decode("utf-8", "replace")
            if isinstance(body, (bytes, bytearray))
            else str(body)
        )
        resp_s = (
            response_bytes.decode("utf-8", "replace")
            if isinstance(response_bytes, (bytes, bytearray))
            else str(response_bytes)
        )
        try:
            self.db.add_cache(
                method=request.method, path=path, status=status, is_stream=is_stream,
                model=model, prompt_tokens=prompt_t, completion_tokens=completion_t,
                latency_ms=latency_ms, error=error,
                request_headers=json.dumps(h, ensure_ascii=False),
                request_body=body_s, response_body=resp_s,
                max_entries=cfg.max_cache_entries,
            )
            self.db.record_latency(latency_ms)
        except Exception:
            pass
