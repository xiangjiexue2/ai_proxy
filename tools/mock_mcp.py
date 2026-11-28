"""最小 Starlette 服务，可当作 ai_proxy 管理的「MCP 服务」做测试。

两种用法:
    1. 手动 uvicorn:   python -m uvicorn tools.mock_mcp:app --port 8765
    2. 交给 ai_proxy 管理: 网页「MCP 服务」中填写本文件绝对路径、属性 app、端口 8765
"""
import argparse
import asyncio
import json
import time

import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route


def root(request):
    return JSONResponse({"service": "mock-mcp", "ok": True, "time": time.time()})


def mcp(request):
    return JSONResponse({"endpoints": ["/mcp/sse", "/mcp/echo"]})


async def sse_stream(request):
    async def gen():
        for i in range(3):
            yield f"data: {json.dumps({'n': i, 't': time.time()})}\n\n"
            await asyncio.sleep(0.1)
        yield "data: [DONE]\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")


async def echo(request):
    body = await request.body()
    return JSONResponse({
        "received": body.decode("utf-8", "replace")[:4096],
        "auth": request.headers.get("authorization", ""),
    })


app = Starlette(routes=[
    Route("/", root, methods=["GET"]),
    Route("/mcp", mcp, methods=["GET"]),
    Route("/mcp/sse", sse_stream, methods=["GET"]),
    Route("/mcp/echo", echo, methods=["POST"]),
])


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="info")
