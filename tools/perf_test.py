"""性能与并发测试：ai_proxy 转发（流式 / 非流式）。

前置：mock_llm(8799) + ai_proxy(8700) 已启动。
用法: python tools/perf_test.py
"""
import asyncio
import json
import statistics
import sys
import time

import httpx2

sys.path.insert(0, "tools")
from mock_llm import CONTENT  # 期望全文，用于校验流式分块完整性

BASE = "http://127.0.0.1:8700"


async def stream_one(client, idx):
    t0 = time.monotonic()
    t_first = None
    chunks = 0
    got = []
    try:
        async with client.stream(
            "POST", BASE + "/chat/completions",
            json={"model": "perf", "stream": True,
                  "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": "Bearer c"},
        ) as r:
            if r.status_code != 200:
                return {"ok": False, "err": f"HTTP {r.status_code}", "idx": idx}
            async for line in r.aiter_lines():
                if not line.startswith("data: "):
                    continue
                payload = line[6:]
                if payload == "[DONE]":
                    continue
                obj = json.loads(payload)
                delta = obj.get("choices", [{}])[0].get("delta", {})
                c = delta.get("content")
                if c:
                    if t_first is None:
                        t_first = time.monotonic() - t0
                    got.append(c)
                chunks += 1
        total = time.monotonic() - t0
        text = "".join(got)
        return {"ok": text == CONTENT, "chunks": chunks, "t_first": t_first,
                "total": total, "idx": idx, "content_len": len(text)}
    except Exception as e:
        return {"ok": False, "err": repr(e), "idx": idx}


async def oneshot_one(client, idx):
    t0 = time.monotonic()
    try:
        r = await client.post(BASE + "/chat/completions",
                              json={"model": "perf", "stream": False,
                                    "messages": [{"role": "user", "content": "hi"}]},
                              headers={"Authorization": "Bearer c"})
        total = time.monotonic() - t0
        ok = (r.status_code == 200 and
              r.json().get("choices", [{}])[0].get("message", {}).get("content") == CONTENT)
        return {"ok": ok, "total": total, "status": r.status_code, "idx": idx}
    except Exception as e:
        return {"ok": False, "err": repr(e), "idx": idx,
                "total": time.monotonic() - t0}


def report(name, results):
    oks = [r for r in results if r["ok"]]
    fails = [r for r in results if not r["ok"]]
    ts = sorted(r["total"] for r in oks)
    print(f"== {name} ==")
    print(f"  成功 {len(oks)}/{len(results)}  失败 {len(fails)}")
    if ts:
        print(f"  延迟 avg={statistics.mean(ts)*1000:.0f}ms "
              f"p50={ts[len(ts)//2]*1000:.0f}ms p95={ts[int(len(ts)*0.95)]*1000:.0f}ms "
              f"max={ts[-1]*1000:.0f}ms")
    tf = [r["t_first"] for r in oks if r.get("t_first") is not None]
    if tf:
        print(f"  首块延迟 avg={statistics.mean(tf)*1000:.0f}ms max={max(tf)*1000:.0f}ms")
    for f in fails[:5]:
        print(f"  失败样本: {f}")


async def main():
    limits = httpx2.Limits(max_connections=300, max_keepalive_connections=100)
    async with httpx2.AsyncClient(timeout=60, limits=limits) as client:
        all_s = []
        for round_ in range(3):
            t0 = time.monotonic()
            res = await asyncio.gather(*[stream_one(client, i) for i in range(20)])
            all_s.extend(res)
            report(f"流式并发 第{round_+1}轮（20 并发）", res)
            print(f"  本轮总耗时 {time.monotonic()-t0:.1f}s")
        report("流式并发 汇总（60 请求）", all_s)
        t0 = time.monotonic()
        res = await asyncio.gather(*[oneshot_one(client, i) for i in range(100)])
        report("非流式并发（100 并发）", res)
        print(f"  本轮总耗时 {time.monotonic()-t0:.1f}s")


asyncio.run(main())
