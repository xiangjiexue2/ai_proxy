"""定时任务：按 cron 表达式周期执行已有的 Python 文件。

- cron 表达式 5 段（分 时 日 月 周）；字段支持 *、N、N-M、N,M、*/S、N-M/S
  及组合；周 0=周日
- 执行解释器由整体设置（运行环境 venv_python）解析；空 = 当前 ai_proxy 解释器
- 脚本每次触发都按路径执行，文件内容的修改即时生效（始终最新版本）
- 上次运行未结束时，下一次触发跳过（并记录一条 skipped）
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import time
from datetime import datetime
from typing import Any, Callable

# 单条输出上限（字符）；超出保留尾部（报错信息通常在末尾）
OUTPUT_LIMIT = 200_000


def _parse_cron(expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    """解析 5 段 cron 表达式为 5 个取值集合；格式非法抛 ValueError。"""
    fields = expr.split()
    if len(fields) != 5:
        raise ValueError("需为 5 段：分 时 日 月 周")

    def parse(field: str, lo: int, hi: int) -> set[int]:
        out: set[int] = set()
        for part in field.split(","):
            part = part.strip()
            if not part:
                raise ValueError("存在空字段")
            step = 1
            if "/" in part:
                part, s = part.split("/", 1)
                try:
                    step = int(s)
                except ValueError:
                    raise ValueError(f"步长非法: {s}")
                if step <= 0:
                    raise ValueError("步长需为正整数")
            if part == "*":
                a, b = lo, hi
            elif "-" in part:
                a_s, b_s = part.split("-", 1)
                try:
                    a, b = int(a_s), int(b_s)
                except ValueError:
                    raise ValueError(f"范围非法: {part}")
            else:
                try:
                    a = b = int(part)
                except ValueError:
                    raise ValueError(f"取值非法: {part}")
            if a < lo or b > hi or a > b:
                raise ValueError(f"超出范围: {part}（{lo}-{hi}）")
            out.update(range(a, b + 1, step))
        if not out:
            raise ValueError("字段为空")
        return out

    return (parse(fields[0], 0, 59), parse(fields[1], 0, 23),
            parse(fields[2], 1, 31), parse(fields[3], 1, 12),
            parse(fields[4], 0, 6))


def validate_cron(expr: str) -> str:
    """校验 cron 表达式；返回规整后的字符串，格式非法抛 ValueError。"""
    _parse_cron(expr.strip())
    return expr.strip()


def cron_matches(expr: str, dt: datetime) -> bool:
    """判断给定时间是否命中 cron 表达式（表达式非法恒为 False）。"""
    try:
        minutes, hours, days, months, dows = _parse_cron(expr)
    except ValueError:
        return False
    dow = dt.isoweekday() % 7  # 0=周日（cron 约定）
    return (dt.minute in minutes and dt.hour in hours and dt.day in days
            and dt.month in months and dow in dows)


class CronManager:
    """定时任务的状态与进程生命周期（调度循环由 app 的 lifespan 驱动）。"""

    def __init__(self, config_store: Any, store: Any,
                 resolve_py: Callable[[], str]):
        self.config_store = config_store
        self.store = store
        self.resolve_py = resolve_py
        self.procs: dict[str, subprocess.Popen] = {}
        self.started: set[str] = set()       # 已启动（周期触发开启）
        self.last_fire: dict[str, int] = {}  # job_id -> 分钟级时间戳（去重）

    # ---------- 状态 ----------
    def is_running(self, job_id: str) -> bool:
        p = self.procs.get(job_id)
        return bool(p and p.poll() is None)

    def status_of(self, job_id: str) -> str:
        """running = 执行中；started = 已启动待触发；stopped = 已停止"""
        if self.is_running(job_id):
            return "running"
        if job_id in self.started:
            return "started"
        return "stopped"

    def auto_start(self) -> None:
        for job in self.config_store.config.cron_jobs:
            if job.enabled:
                self.started.add(job.id)

    def start(self, job_id: str) -> None:
        self.started.add(job_id)

    def stop(self, job_id: str) -> None:
        self.started.discard(job_id)
        self.last_fire.pop(job_id, None)
        p = self.procs.get(job_id)
        if p and p.poll() is None:
            try:
                p.terminate()
            except OSError:
                pass

    def stop_all(self) -> None:
        for p in list(self.procs.values()):
            if p.poll() is None:
                try:
                    p.terminate()
                except OSError:
                    pass

    # ---------- 调度 ----------
    async def loop(self) -> None:
        """每 5 秒检查一次；命中分钟且该分钟未触发过则拉起脚本。"""
        while True:
            now = time.time()
            minute_key = int(now // 60)
            dt = datetime.fromtimestamp(now)
            for job in list(self.config_store.config.cron_jobs):
                if job.id not in self.started:
                    continue
                if self.last_fire.get(job.id) == minute_key:
                    continue
                if not cron_matches(job.cron, dt):
                    continue
                self.last_fire[job.id] = minute_key
                if self.is_running(job.id):
                    self._log(job, "skipped", None, 0,
                              "上次运行尚未结束，跳过本次触发")
                    continue
                self._launch(job)
            await asyncio.sleep(5)

    # ---------- 执行 ----------
    def _log(self, job: Any, status: str, exit_code: int | None,
             duration_ms: int, output: str) -> None:
        self.store.add_cron_log(
            job.id, job.name, status, exit_code, duration_ms, output,
            self.config_store.config.cron_log_lines)

    def _launch(self, job: Any) -> None:
        py = self.resolve_py()
        script = job.script
        cwd = os.path.dirname(os.path.abspath(script)) or None
        t0 = time.monotonic()
        try:
            p = subprocess.Popen(
                [py, script], cwd=cwd,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace")
        except OSError as e:
            self._log(job, "error", None, 0, f"启动失败: {e}")
            return
        self.procs[job.id] = p
        asyncio.create_task(asyncio.to_thread(self._collect, job, p, t0))

    def _collect(self, job: Any, p: subprocess.Popen, t0: float) -> None:
        try:
            out = p.communicate()[0] or ""
        except Exception:
            out = ""
        finally:
            if self.procs.get(job.id) is p:
                self.procs.pop(job.id, None)
        dur = int((time.monotonic() - t0) * 1000)
        if len(out) > OUTPUT_LIMIT:
            out = out[-OUTPUT_LIMIT:]
        status = "ok" if p.returncode == 0 else "error"
        self._log(job, status, p.returncode, dur, out)
