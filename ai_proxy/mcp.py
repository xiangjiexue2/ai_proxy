"""MCP 服务管理。

每个 MCP 服务是一个子进程，支持两种启动方式：
1. file 模式：填写现有 MCP 的 Python 文件路径，ai_proxy 自动组装
   ``<python> -m uvicorn <module>:<attr> --host 127.0.0.1 --port N``
   并在文件所在目录启动（可直接调用已有文件）。
2. command 模式：任意自定义启动命令。

运行时跟踪进程状态、按条数滚动保留输出日志（N 可配置）、按端口做健康检查，
支持随时启动 / 停止 / 重启，多个服务可并发运行。
"""
from __future__ import annotations

import asyncio
import os
import shlex
import socket
import subprocess
import sys
import threading
import time


class McpManager:
    def __init__(self, config_store):
        self.cfg = config_store
        self._procs: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._root: str | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop, root: str) -> None:
        self._loop = loop
        self._loop_thread = threading.current_thread()
        self._root = root

    # ---------- 构建启动参数 ----------
    def _build_args(self, svc) -> tuple[list[str] | None, str | None]:
        """返回 (args, cwd)；file 模式优先。失败时 args 为 None，cwd 为错误信息。"""
        if svc.file.strip():
            file_path = os.path.abspath(os.path.expanduser(svc.file.strip()))
            if not os.path.isfile(file_path):
                return None, f"文件不存在: {file_path}"
            if not svc.port:
                return None, "file 模式需要指定端口"
            module = os.path.splitext(os.path.basename(file_path))[0]
            args = [
                sys.executable, "-m", "uvicorn", f"{module}:{svc.attr}",
                "--host", "127.0.0.1", "--port", str(svc.port),
            ]
            return args, os.path.dirname(file_path)
        cmd = svc.command.strip()
        if not cmd:
            return None, "未填写文件路径或启动命令"
        return shlex.split(cmd, posix=(os.name != "nt")), self._root or os.getcwd()

    # ---------- 状态 ----------
    def status_of(self, svc_id: str) -> str:
        e = self._procs.get(svc_id)
        if not e:
            return "stopped"
        if e.get("stopped"):
            return "stopped"
        rc = e["proc"].poll()
        return "running" if rc is None else f"exited ({rc})"

    def list_services(self) -> list[dict]:
        out = []
        for s in self.cfg.config.mcp_services:
            status = self.status_of(s.id)
            healthy = None
            if s.port and status == "running":
                healthy = self._port_open(s.port)
            e = self._procs.get(s.id)
            item = {
                "id": s.id, "name": s.name, "file": s.file,
                "command": s.command, "attr": s.attr, "port": s.port,
                "enabled": s.enabled, "log_lines": s.log_lines,
                "status": status, "healthy": healthy,
                "log": "", "started_at": None, "exit_code": None,
            }
            if e:
                item["log"] = "".join(e["lines"][-s.log_lines:])
                item["started_at"] = e.get("started_at")
                item["exit_code"] = e.get("exit_code")
            out.append(item)
        return out

    @staticmethod
    def _port_open(port: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=1):
                return True
        except OSError:
            return False

    # ---------- 启停 ----------
    def start(self, svc_id: str) -> tuple[bool, str]:
        s = self.cfg.get_service(svc_id)
        if not s:
            return False, "服务不存在"
        if self.status_of(svc_id) == "running":
            return False, "服务已在运行"
        args, cwd_or_err = self._build_args(s)
        if args is None:
            return False, cwd_or_err or "无法构建启动参数"
        kwargs: dict = dict(cwd=cwd_or_err, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(args, **kwargs)
        except OSError as e:
            return False, f"启动失败: {e}"
        entry = {"proc": proc, "lines": [],
                 "started_at": time.time(), "exit_code": None}
        with self._lock:
            self._procs[svc_id] = entry
        self._schedule_pump(svc_id, proc, entry)
        return True, "started"

    def _schedule_pump(self, svc_id: str, proc: subprocess.Popen, entry: dict) -> None:
        coro = self._pump(svc_id, proc, entry)
        if (
            self._loop is not None and self._loop.is_running()
            and (self._loop_thread is None
                 or threading.current_thread() is self._loop_thread)
        ):
            self._loop.create_task(coro)
        elif self._loop is not None and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(coro, self._loop)

    async def _pump(self, svc_id: str, proc: subprocess.Popen, entry: dict) -> None:
        loop = asyncio.get_running_loop()
        try:
            while True:
                line = await loop.run_in_executor(None, proc.stdout.readline)
                if not line:
                    break
                svc = self.cfg.get_service(svc_id)
                max_lines = getattr(svc, "log_lines", 200) if svc else 200
                entry["lines"].append(line.decode("utf-8", "replace"))
                overflow = len(entry["lines"]) - max_lines
                if overflow > 0:
                    del entry["lines"][:overflow]
        except Exception:
            pass
        try:
            entry["exit_code"] = await proc.wait()
        except Exception:
            pass

    def stop(self, svc_id: str, timeout: float = 5.0) -> tuple[bool, str]:
        e = self._procs.get(svc_id)
        if not e or e["proc"].poll() is not None:
            return False, "服务未在运行"
        proc = e["proc"]
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        e["stopped"] = True
        return True, "stopped"

    def restart(self, svc_id: str) -> tuple[bool, str]:
        """即时重启：先停止（如在运行）再启动。"""
        e = self._procs.get(svc_id)
        if e and e["proc"].poll() is None:
            ok, msg = self.stop(svc_id)
            if not ok:
                return False, msg
        ok, msg = self.start(svc_id)
        return ok, ("restarted" if ok else msg)

    def stop_all(self) -> None:
        for svc_id in list(self._procs.keys()):
            try:
                self.stop(svc_id)
            except Exception:
                pass

    def auto_start(self) -> None:
        for s in self.cfg.config.mcp_services:
            if s.enabled:
                self.start(s.id)
