"""模拟 OpenAI 兼容上游，用于无真实 Key 时本地验证 ai_proxy。

用法:
    python tools/mock_llm.py --port 8799

端点:
    POST /v1/chat/completions   流式(SSE) / 一次性，均带 usage
    POST /v1/mock_error         固定返回 500，用于测试错误链路
"""
import argparse
import json

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()

CONTENT = "这是 mock 上游返回的内容。Hello ai_proxy! 流式转发正常。"


@app.post("/v1/chat/completions")
async def chat(request: Request):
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
        yield sse({**base, "choices": [
            {"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": len(CONTENT),
                      "total_tokens": 12 + len(CONTENT)}})
        yield "data: [DONE]\n\n"

    if stream:
        return StreamingResponse(gen(), media_type="text/event-stream")
    return {
        "id": "mock-1", "object": "chat.completion", "model": model,
        "choices": [{"index": 0,
                     "message": {"role": "assistant", "content": CONTENT},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 12, "completion_tokens": len(CONTENT),
                  "total_tokens": 12 + len(CONTENT)},
    }


@app.post("/v1/mock_error")
async def mock_error():
    return JSONResponse(
        {"error": {"message": "mock upstream failure", "type": "mock", "code": "mock_error"}},
        status_code=500,
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8799)
    a = ap.parse_args()
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")
