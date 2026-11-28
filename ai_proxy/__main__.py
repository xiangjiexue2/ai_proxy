"""CLI 入口：python -m ai_proxy [--port N] [--host H] [--data-dir D]"""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

import uvicorn

from . import __version__
from .app import create_app
from .config import DEFAULT_HOST, DEFAULT_PORT


def main() -> None:
    default_data = Path(__file__).resolve().parent.parent / "data"
    parser = argparse.ArgumentParser(
        prog="ai_proxy",
        description="本地 LLM 流式代理 + Web 控制台（配置、用量、报文缓存、MCP 管理）",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help="控制台监听端口（默认 8700，仅此处可修改）")
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help="控制台监听地址（默认 127.0.0.1）")
    parser.add_argument("--data-dir", default=str(default_data),
                        help="数据目录（加密配置 + 统计），默认 <ai_proxy>/data")
    args = parser.parse_args()

    data_dir = Path(args.data_dir).resolve()
    host, port = args.host, args.port

    app = create_app(data_dir)
    app.state.console_host = host
    app.state.console_port = port
    print(f"ai_proxy v{__version__}  →  http://{host}:{port}   (data: {data_dir})")
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="info"))
    app.state.server = server
    app.state.data_dir = str(data_dir)
    app.state.root = str(Path(__file__).resolve().parent.parent)
    try:
        asyncio.run(server.serve())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
