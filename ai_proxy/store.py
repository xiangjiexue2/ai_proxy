"""SQLite 持久化：按天/小时 token 用量 + 最近请求/响应报文缓存（含上限裁剪）。"""
from __future__ import annotations

import sqlite3
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_daily (
    day TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    requests INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, model)
);
CREATE TABLE IF NOT EXISTS usage_hourly (
    day TEXT NOT NULL,
    hour INTEGER NOT NULL,
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    requests INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, hour, model)
);
CREATE TABLE IF NOT EXISTS mcp_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    service_id TEXT NOT NULL,
    line TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mcp_log_sid ON mcp_log (service_id, id);
CREATE TABLE IF NOT EXISTS request_cache (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    status INTEGER,
    is_stream INTEGER NOT NULL DEFAULT 0,
    model TEXT,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    latency_ms INTEGER,
    error TEXT,
    request_headers TEXT,
    request_body TEXT,
    response_body TEXT
);
CREATE TABLE IF NOT EXISTS mcp_cache (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    svc_id TEXT NOT NULL,
    ts REAL NOT NULL,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    status INTEGER,
    is_stream INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER,
    error TEXT,
    request_headers TEXT,
    request_body TEXT,
    response_body TEXT
);
CREATE INDEX IF NOT EXISTS idx_mcp_cache_svc ON mcp_cache (svc_id, id);
CREATE TABLE IF NOT EXISTS request_latency (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    hour INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_request_latency_day ON request_latency (day);
CREATE TABLE IF NOT EXISTS cron_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    job_name TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL,
    status TEXT NOT NULL,
    exit_code INTEGER,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    output TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_cron_logs_job ON cron_logs (job_id, id);
"""


def _percentile(vals: list[float], q: float) -> float:
    """线性插值分位数（numpy 默认口径）；vals 非空。"""
    s = sorted(vals)
    k = (len(s) - 1) * q / 100.0
    f = int(k)
    c = min(f + 1, len(s) - 1)
    return s[f] + (s[c] - s[f]) * (k - f)


class DataStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.execute(
            "DELETE FROM request_latency WHERE day < ?",
            ((date.today() - timedelta(days=90)).isoformat(),),
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------------- 用量记录 ----------------
    def record_usage(self, day: str, model: str, prompt_tokens: int,
                     completion_tokens: int, is_error: bool) -> None:
        hour = time.localtime(time.time()).tm_hour
        p = int(prompt_tokens or 0)
        c = int(completion_tokens or 0)
        e = 1 if is_error else 0
        with self._lock:
            self._conn.execute(
                """INSERT INTO usage_daily
                     (day, model, prompt_tokens, completion_tokens, requests, errors)
                   VALUES (?, ?, ?, ?, 1, ?)
                   ON CONFLICT(day, model) DO UPDATE SET
                     prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                     completion_tokens = completion_tokens + excluded.completion_tokens,
                     requests = requests + 1,
                     errors = errors + excluded.errors""",
                (day, model or "unknown", p, c, e),
            )
            self._conn.execute(
                """INSERT INTO usage_hourly
                     (day, hour, model, prompt_tokens, completion_tokens, requests, errors)
                   VALUES (?, ?, ?, ?, ?, 1, ?)
                   ON CONFLICT(day, hour, model) DO UPDATE SET
                     prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                     completion_tokens = completion_tokens + excluded.completion_tokens,
                     requests = requests + 1,
                     errors = errors + excluded.errors""",
                (day, hour, model or "unknown", p, c, e),
            )
            self._conn.commit()

    def record_latency(self, duration_ms: int | float) -> None:
        """记录一次请求的端到端时长（ms）；day/hour 按当前时间归属，供分位数统计。"""
        if duration_ms is None or duration_ms < 0:
            return
        hour = time.localtime(time.time()).tm_hour
        with self._lock:
            self._conn.execute(
                "INSERT INTO request_latency (day, hour, duration_ms) VALUES (?, ?, ?)",
                (date.today().isoformat(), hour, int(duration_ms)),
            )
            self._conn.commit()

    # ---------------- 用量查询 ----------------
    def usage_rows(self, days: int) -> list[dict[str, Any]]:
        start = (date.today() - timedelta(days=days - 1)).isoformat()
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM usage_daily WHERE day >= ? ORDER BY day, model", (start,)
            ).fetchall()
        return [dict(r) for r in rows]

    def usage_sum(self, since: str | None = None) -> dict[str, int]:
        """按天表求和；since 为空则统计全部历史。"""
        sql = ("SELECT COALESCE(SUM(prompt_tokens), 0), COALESCE(SUM(completion_tokens), 0), "
               "COALESCE(SUM(requests), 0), COALESCE(SUM(errors), 0) FROM usage_daily")
        args: list[Any] = []
        if since:
            sql += " WHERE day >= ?"
            args.append(since)
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
        return {"prompt_tokens": int(row[0]), "completion_tokens": int(row[1]),
                "requests": int(row[2]), "errors": int(row[3])}

    def hour_usage(self, day: str) -> list[dict[str, Any]]:
        """某日 24 小时明细（无数据的小时为 0）。"""
        with self._lock:
            rows = self._conn.execute(
                """SELECT hour, SUM(prompt_tokens), SUM(completion_tokens),
                          SUM(requests), SUM(errors)
                   FROM usage_hourly WHERE day = ? GROUP BY hour""",
                (day,),
            ).fetchall()
        have = {int(r[0]): (int(r[1] or 0), int(r[2] or 0), int(r[3] or 0), int(r[4] or 0))
                for r in rows}
        out = []
        for h in range(24):
            p, c, r, e = have.get(h, (0, 0, 0, 0))
            out.append({"hour": h, "prompt_tokens": p, "completion_tokens": c,
                        "total_tokens": p + c, "requests": r, "errors": e})
        return out

    def clear_usage(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM usage_daily")
            self._conn.execute("DELETE FROM usage_hourly")
            self._conn.execute("DELETE FROM request_latency")
            self._conn.commit()

    # ---------------- 请求时长（分位数） ----------------
    @staticmethod
    def _latency_stats(vals: list[int]) -> dict[str, Any]:
        if not vals:
            return {"requests": 0, "p5": None, "p50": None, "p95": None}
        return {
            "requests": len(vals),
            "p5": round(_percentile(vals, 5), 1),
            "p50": round(_percentile(vals, 50), 1),
            "p95": round(_percentile(vals, 95), 1),
        }

    def latency_daily(self, days: int) -> list[dict[str, Any]]:
        """近 N 天请求时长分位数（ms，p5/p50/p95）；无数据的天为 None。"""
        start = (date.today() - timedelta(days=days - 1)).isoformat()
        with self._lock:
            rows = self._conn.execute(
                "SELECT day, duration_ms FROM request_latency WHERE day >= ? ORDER BY day",
                (start,),
            ).fetchall()
        by_day: dict[str, list[int]] = {}
        for r in rows:
            by_day.setdefault(r[0], []).append(int(r[1]))
        out = []
        for i in range(days):
            day = (date.today() - timedelta(days=days - 1 - i)).isoformat()
            out.append({"day": day, **self._latency_stats(by_day.get(day, []))})
        return out

    def hour_latency(self, day: str) -> list[dict[str, Any]]:
        """某日 24 小时请求时长分位数（无数据的小时为 None）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT hour, duration_ms FROM request_latency WHERE day = ?", (day,)
            ).fetchall()
        by_hour: dict[int, list[int]] = {}
        for r in rows:
            by_hour.setdefault(int(r[0]), []).append(int(r[1]))
        return [{"hour": h, **self._latency_stats(by_hour.get(h, []))} for h in range(24)]

    # ---------------- 报文缓存 ----------------
    def add_cache(self, *, method: str, path: str, status: int | None, is_stream: bool,
                  model: str | None, prompt_tokens: int | None, completion_tokens: int | None,
                  latency_ms: int | None, error: str | None, request_headers: str | None,
                  request_body: str | None, response_body: str | None,
                  max_entries: int) -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO request_cache
                     (ts, method, path, status, is_stream, model, prompt_tokens,
                      completion_tokens, latency_ms, error, request_headers,
                      request_body, response_body)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (time.time(), method, path, status, 1 if is_stream else 0, model,
                 prompt_tokens, completion_tokens, latency_ms, error,
                 request_headers, request_body, response_body),
            )
            cid = int(cur.lastrowid)
            self._prune(max_entries)
            self._conn.commit()
            return cid

    def _prune(self, max_entries: int) -> None:
        n = self._conn.execute("SELECT COUNT(*) AS c FROM request_cache").fetchone()["c"]
        if n > max_entries:
            self._conn.execute(
                "DELETE FROM request_cache WHERE id IN "
                "(SELECT id FROM request_cache ORDER BY id ASC LIMIT ?)",
                (n - max_entries,),
            )

    def prune_cache(self, max_entries: int) -> None:
        with self._lock:
            self._prune(max_entries)
            self._conn.commit()

    def list_cache(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT id, ts, method, path, status, is_stream, model,
                          prompt_tokens, completion_tokens, latency_ms, error
                   FROM request_cache ORDER BY id DESC LIMIT ?""",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_cache(self, cid: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM request_cache WHERE id = ?", (int(cid),)
            ).fetchone()
        return dict(row) if row else None

    def delete_cache(self, cid: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM request_cache WHERE id = ?", (int(cid),))
            self._conn.commit()

    def clear_cache(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM request_cache")
            self._conn.commit()

    def cache_count(self) -> int:
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(*) AS c FROM request_cache"
            ).fetchone()["c"]

    # ---------------- MCP 报文缓存（代理转发落库） ----------------
    def add_mcp_cache(self, *, svc_id: str, method: str, path: str, status: int | None,
                      is_stream: bool, latency_ms: int | None, error: str | None,
                      request_headers: str | None, request_body: str | None,
                      response_body: str | None, max_entries: int = 100) -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO mcp_cache
                     (svc_id, ts, method, path, status, is_stream, latency_ms, error,
                      request_headers, request_body, response_body)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (svc_id, time.time(), method, path, status, 1 if is_stream else 0,
                 latency_ms, error, request_headers, request_body, response_body),
            )
            cid = int(cur.lastrowid)
            n = self._conn.execute("SELECT COUNT(*) AS c FROM mcp_cache").fetchone()["c"]
            if n > max_entries:
                self._conn.execute(
                    "DELETE FROM mcp_cache WHERE id IN "
                    "(SELECT id FROM mcp_cache ORDER BY id ASC LIMIT ?)",
                    (n - max_entries,),
                )
            self._conn.commit()
            return cid

    def list_mcp_cache(self, limit: int = 100, svc_id: str | None = None) -> list[dict[str, Any]]:
        sql = ("SELECT id, svc_id, ts, method, path, status, is_stream, latency_ms, error "
               "FROM mcp_cache")
        args: list[Any] = []
        if svc_id:
            sql += " WHERE svc_id = ?"
            args.append(svc_id)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def get_mcp_cache(self, cid: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM mcp_cache WHERE id = ?", (int(cid),)
            ).fetchone()
        return dict(row) if row else None

    def delete_mcp_cache(self, cid: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM mcp_cache WHERE id = ?", (int(cid),))
            self._conn.commit()

    def clear_mcp_cache(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM mcp_cache")
            self._conn.commit()

    def clear_mcp_cache_svc(self, svc_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM mcp_cache WHERE svc_id = ?", (svc_id,))
            self._conn.commit()

    # ---------------- MCP 日志（持久化，与转发服务同库） ----------------
    def add_mcp_log(self, service_id: str, line: str, max_lines: int) -> None:
        """追加一行日志，并按服务保留最近 max_lines 行（超量清除）。"""
        with self._lock:
            self._conn.execute(
                "INSERT INTO mcp_log (service_id, line) VALUES (?, ?)",
                (service_id, line),
            )
            self._conn.execute(
                """DELETE FROM mcp_log
                   WHERE service_id = ? AND id < (
                       SELECT MIN(id) FROM (
                           SELECT id FROM mcp_log
                           WHERE service_id = ?
                           ORDER BY id DESC LIMIT ?
                       )
                   )""",
                (service_id, service_id, max_lines),
            )
            self._conn.commit()

    def mcp_log_tail(self, service_id: str, max_lines: int) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT line FROM mcp_log WHERE service_id = ? ORDER BY id DESC LIMIT ?",
                (service_id, max_lines),
            ).fetchall()
        return [r[0] for r in reversed(rows)]

    def clear_mcp_log(self, service_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM mcp_log WHERE service_id = ?", (service_id,)
            )
            self._conn.commit()

    # ---------------- 定时任务执行历史 ----------------
    def add_cron_log(self, job_id: str, job_name: str, status: str,
                     exit_code: int | None, duration_ms: int, output: str,
                     max_lines: int) -> None:
        """追加一条执行记录，并全局保留最近 max_lines 条。"""
        with self._lock:
            self._conn.execute(
                """INSERT INTO cron_logs
                     (job_id, job_name, ts, status, exit_code, duration_ms, output)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (job_id, job_name, time.time(), status, exit_code,
                 duration_ms, output),
            )
            self._conn.execute(
                """DELETE FROM cron_logs WHERE id < (
                       SELECT MIN(id) FROM (
                           SELECT id FROM cron_logs ORDER BY id DESC LIMIT ?
                       )
                   )""",
                (max_lines,),
            )
            self._conn.commit()

    def list_cron_logs(self, job_id: str | None = None,
                       limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            if job_id:
                rows = self._conn.execute(
                    """SELECT id, job_id, job_name, ts, status, exit_code,
                              duration_ms, output
                       FROM cron_logs WHERE job_id = ?
                       ORDER BY id DESC LIMIT ?""",
                    (job_id, limit)).fetchall()
            else:
                rows = self._conn.execute(
                    """SELECT id, job_id, job_name, ts, status, exit_code,
                              duration_ms, output
                       FROM cron_logs ORDER BY id DESC LIMIT ?""",
                    (limit,)).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            out = d.pop("output") or ""
            d["preview"] = out[:300]
            items.append(d)
        return items

    def get_cron_log(self, log_id: int) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute(
                """SELECT id, job_id, job_name, ts, status, exit_code,
                          duration_ms, output
                   FROM cron_logs WHERE id = ?""", (log_id,)).fetchone()
        return dict(r) if r else None

    def clear_cron_logs(self, job_id: str | None = None) -> None:
        with self._lock:
            if job_id:
                self._conn.execute("DELETE FROM cron_logs WHERE job_id = ?",
                                   (job_id,))
            else:
                self._conn.execute("DELETE FROM cron_logs")
            self._conn.commit()

    # ---------------- 错误 ----------------
    _ERR_WHERE = "WHERE status >= 400 OR (error IS NOT NULL AND error != '')"

    def errors(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                f"""SELECT id, ts, method, path, status, model, latency_ms, error
                    FROM request_cache {self._ERR_WHERE}
                    ORDER BY id DESC LIMIT ?""",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def error_stats(self) -> dict[str, list[dict[str, Any]]]:
        with self._lock:
            by_status = self._conn.execute(
                f"""SELECT COALESCE(status, 0) AS s, COUNT(*) AS c
                    FROM request_cache {self._ERR_WHERE}
                    GROUP BY s ORDER BY c DESC"""
            ).fetchall()
            by_path = self._conn.execute(
                f"""SELECT path, COUNT(*) AS c
                    FROM request_cache {self._ERR_WHERE}
                    GROUP BY path ORDER BY c DESC LIMIT 10"""
            ).fetchall()
        return {
            "by_status": [dict(r) for r in by_status],
            "by_path": [dict(r) for r in by_path],
        }
