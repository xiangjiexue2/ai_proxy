"""CLI 入口：python -m ai_proxy [--port N] [--host H] [--data-dir D]"""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

import uvicorn

from . import __version__
from .app import create_app
from .config import ConfigStore, DEFAULT_HOST, DEFAULT_PORT


def main() -> None:
    default_data = Path(__file__).resolve().parent.parent / "data"
    parser = argparse.ArgumentParser(
        prog="ai_proxy",
        description="本地 LLM 流式代理 + Web 控制台（配置、用量、报文缓存、MCP 管理）",
    )
    parser.add_argument("--port", type=int, default=None,
                        help="监听端口；不指定时使用配置中保存的端口（默认 8700）")
    parser.add_argument("--host", default=None,
                        help="监听地址；不指定时使用配置中保存的地址（默认 127.0.0.1）")
    parser.add_argument("--data-dir", default=str(default_data),
                        help="数据目录（加密配置 + 统计），默认 <ai_proxy>/data")
    args = parser.parse_args()

    data_dir = Path(args.data_dir).resolve()
    store = ConfigStore(data_dir)
    cfg = store.config
    host = args.host or cfg.listen_host or DEFAULT_HOST
    port = args.port or cfg.listen_port or DEFAULT_PORT
    if args.port or args.host:
        # 命令行显式指定时，同步回写配置（Web 端端口变更重启后以此为准）
        if args.port and cfg.listen_port != port:
            cfg.listen_port = port
        if args.host and cfg.listen_host != host:
            cfg.listen_host = host
        store.save()

    app = create_app(data_dir)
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
