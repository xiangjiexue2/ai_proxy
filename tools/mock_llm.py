"""模拟 OpenAI 兼容上游，用于无真实 Key 时本地验证 ai_proxy。

用法:
    python tools/mock_llm.py --port 8799

端点（带 /v1 前缀与不带前缀均可，模拟两类上游）:
    POST /v1/chat/completions, POST /chat/completions   流式(SSE) / 一次性，均带 usage
    POST /v1/mock_error, POST /mock_error               固定返回 500，用于测试错误链路
"""
import argparse
import asyncio
import json

import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

CONTENT = "这是 mock 上游返回的内容。Hello ai_proxy! 流式转发正常。"


async def chat(request):
    body = await request.json()
    stream = bool(body.get("stream"))
    model = body.get("model", "mock-model")

    async def gen():
        def sse(obj):
            return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"
        base = {"id": "mock-1", "object": "chat.completion.chunk", "model": model}
        for piece in CONTENT:
            yield sse({**base, "choices": [
                {"index": 0, "delta": {"content": piece}, "finish_reason": None}]})
            await asyncio.sleep(0.1)  # 模拟上游逐块输出，便于验证增量透传
        yield sse({**base, "choices": [
            {"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": len(CONTENT),
                      "total_tokens": 12 + len(CONTENT)}})
        yield "data: [DONE]\n\n"

    if stream:
        return StreamingResponse(gen(), media_type="text/event-stream")
    return JSONResponse({
        "id": "mock-1", "object": "chat.completion", "model": model,
        "choices": [{"index": 0,
                     "message": {"role": "assistant", "content": CONTENT},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 12, "completion_tokens": len(CONTENT),
                  "total_tokens": 12 + len(CONTENT)},
    })


async def mock_error(request):
    return JSONResponse(
        {"error": {"message": "mock upstream failure", "type": "mock",
                   "code": "mock_error"}},
        status_code=500,
    )


app = Starlette(routes=[
    Route("/v1/chat/completions", chat, methods=["POST"]),
    Route("/chat/completions", chat, methods=["POST"]),
    Route("/v1/mock_error", mock_error, methods=["POST"]),
    Route("/mock_error", mock_error, methods=["POST"]),
])


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8799)
    a = ap.parse_args()
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")
