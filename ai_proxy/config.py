"""加密配置存储。

配置在内存中以 JSON 结构存在；落盘时仅以加密形式写入
``data/config.enc``（Fernet = AES-128-CBC + HMAC-SHA256）。
密钥文件 ``data/key.key`` 首次运行时生成并设置 0600 权限。
任何敏感信息（如 Bearer Key）都不会以明文 txt/json 形式持久化。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8700


@dataclass
class ProxyConfig:
    upstream_base_url: str = ""      # 例如 https://api.openai.com/v1
    upstream_api_key: str = ""       # 上游 Bearer Key
    verify_ssl: bool = True          # False = 禁用证书校验
    timeout_seconds: float = 120.0
    model_override: str = ""         # 非空时替换请求中的 model
    max_cache_entries: int = 20      # 报文缓存上限（条）
    heartbeat_interval_seconds: int = 0  # 模型可用性探测间隔（秒），0 = 关闭
    extra_headers: dict[str, str] = field(default_factory=dict)  # 通用 headers（优先级最高）


@dataclass
class McpService:
    id: str
    name: str
    file: str = ""           # 现有 MCP Python 文件路径（优先，自动用 uvicorn 拉起）
    command: str = ""        # file 为空时的自定义启动命令
    attr: str = "app"        # uvicorn 目标属性（file 模式用）
    port: int | None = None  # 服务端口（用于健康检查）
    host: str = "127.0.0.1"  # 服务监听地址（127.0.0.1 / 0.0.0.0）
    proxy_port: int = 0      # ai_proxy 代理端口（0 = 不代理）；客户端经它访问，报文被缓存
    enabled: bool = False    # 随 ai_proxy 启动
    log_lines: int = 200     # 日志保留最近 N 条


@dataclass
class CronJob:
    id: str
    name: str
    script: str = ""         # Python 文件绝对路径（每次触发执行最新文件内容）
    cron: str = "* * * * *"  # 5 段 cron：分 时 日 月 周（周 0=周日）
    enabled: bool = False    # 随 ai_proxy 启动（立即开始周期触发）


@dataclass
class AppConfig:
    proxy: ProxyConfig = field(default_factory=ProxyConfig)
    proxy_listen_port: int = 0       # 0 = 转发服务与控制台共用端口；非 0 = 转发服务额外监听该端口
    venv_python: str = ""            # 虚拟环境 python（目录或可执行文件路径），空 = 当前解释器
    mcp_services: list[McpService] = field(default_factory=list)
    cron_jobs: list[CronJob] = field(default_factory=list)
    cron_log_lines: int = 200        # 定时任务脚本输出保留最近 N 条


def _decode_extra_headers(v: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(v, dict):
        for k, x in v.items():
            k = str(k).strip()
            if k:
                out[k] = str(x)
    return out


def _encode_config(cfg: AppConfig) -> dict[str, Any]:
    return asdict(cfg)


def _decode_config(data: dict[str, Any]) -> AppConfig:
    p = data.get("proxy", {}) or {}
    proxy = ProxyConfig(
        upstream_base_url=str(p.get("upstream_base_url", "")),
        upstream_api_key=str(p.get("upstream_api_key", "")),
        verify_ssl=bool(p.get("verify_ssl", True)),
        timeout_seconds=float(p.get("timeout_seconds", 120.0)),
        model_override=str(p.get("model_override", "")),
        max_cache_entries=max(1, int(p.get("max_cache_entries", 20))),
        heartbeat_interval_seconds=max(0, min(86400, int(p.get("heartbeat_interval_seconds", 0) or 0))),
        extra_headers=_decode_extra_headers(p.get("extra_headers")),
    )
    services: list[McpService] = []
    for s in data.get("mcp_services", []) or []:
        port = s.get("port")
        h = str(s.get("host", "127.0.0.1") or "127.0.0.1")
        services.append(
            McpService(
                id=str(s.get("id", "")),
                name=str(s.get("name", "")),
                file=str(s.get("file", "")),
                command=str(s.get("command", "")),
                attr=str(s.get("attr", "app") or "app"),
                port=(int(port) if port not in (None, "") else None),
                host=h if h in ("127.0.0.1", "0.0.0.0") else "127.0.0.1",
                proxy_port=max(0, min(65535, int(s.get("proxy_port", 0) or 0))),
                enabled=bool(s.get("enabled", False)),
                log_lines=max(10, min(5000, int(s.get("log_lines", 200) or 200))),
            )
        )
    jobs: list[CronJob] = []
    for j in data.get("cron_jobs", []) or []:
        jobs.append(
            CronJob(
                id=str(j.get("id", "")),
                name=str(j.get("name", "")),
                script=str(j.get("script", "")),
                cron=str(j.get("cron", "") or "* * * * *").strip(),
                enabled=bool(j.get("enabled", False)),
            )
        )
    return AppConfig(
        proxy=proxy,
        proxy_listen_port=max(0, min(65535, int(data.get("proxy_listen_port", 0) or 0))),
        venv_python=str(data.get("venv_python", "")),
        mcp_services=services,
        cron_jobs=jobs,
        cron_log_lines=max(10, min(5000, int(data.get("cron_log_lines", 200) or 200))),
    )


def resolve_python(venv_python: str) -> str | None:
    """把配置值解析成 python 可执行文件路径。

    接受 venv 目录（自动补 Scripts/python.exe 或 bin/python）或
    python 可执行文件完整路径。空 = 未配置；无效 = 返回 None。
    """
    v = (venv_python or "").strip()
    if not v:
        return None
    p = Path(os.path.expanduser(v))
    if p.is_dir():
        for cand in (p / "Scripts" / "python.exe",
                     p / "bin" / "python", p / "bin" / "python3"):
            if cand.is_file():
                return str(cand)
        return None
    return str(p) if p.is_file() else None


def mask_key(key: str) -> str:
    """脱敏展示：只保留首尾各 4 位（前端不出现真实 Key）。"""
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return key[:4] + "*" * min(len(key) - 8, 24) + key[-4:]


class ConfigStore:
    """持有运行中的 AppConfig，并以加密方式持久化。"""

    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._fernet = self._load_or_create_key()
        self.config: AppConfig = self._load_config()

    # ---------- 密钥 ----------
    def _load_or_create_key(self) -> Fernet:
        key_path = self.data_dir / "key.key"
        if key_path.exists():
            return Fernet(key_path.read_bytes().strip())
        raw = Fernet.generate_key()
        fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        try:
            os.chmod(str(key_path), 0o600)
        except OSError:
            pass
        return Fernet(raw)

    # ---------- 持久化 ----------
    def _load_config(self) -> AppConfig:
        enc_path = self.data_dir / "config.enc"
        if not enc_path.exists():
            return AppConfig()
        try:
            data = json.loads(self._fernet.decrypt(enc_path.read_bytes()))
            return _decode_config(data)
        except Exception:
            # 无法解密/已损坏：留档后从干净配置重新开始
            try:
                enc_path.replace(self.data_dir / "config.enc.corrupt")
            except OSError:
                pass
            return AppConfig()

    def save(self) -> None:
        with self._lock:
            blob = self._fernet.encrypt(
                json.dumps(_encode_config(self.config), ensure_ascii=False).encode("utf-8")
            )
            fd, tmp = tempfile.mkstemp(dir=str(self.data_dir), prefix=".config.", suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(blob)
                os.replace(tmp, str(self.data_dir / "config.enc"))
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    # ---------- 运行时修改 ----------
    def update_proxy(self, data: dict[str, Any]) -> ProxyConfig:
        """应用部分更新（仅白名单字段），保存前调用 save()。"""
        p = self.config.proxy
        if "upstream_base_url" in data:
            p.upstream_base_url = str(data["upstream_base_url"]).strip()
        if "upstream_api_key" in data:
            p.upstream_api_key = str(data["upstream_api_key"]).strip()
        if "verify_ssl" in data:
            p.verify_ssl = bool(data["verify_ssl"])
        if "timeout_seconds" in data:
            p.timeout_seconds = max(1.0, float(data["timeout_seconds"]))
        if "model_override" in data:
            p.model_override = str(data["model_override"]).strip()
        if "max_cache_entries" in data:
            p.max_cache_entries = max(1, min(500, int(data["max_cache_entries"])))
        if "heartbeat_interval_seconds" in data:
            p.heartbeat_interval_seconds = max(0, min(86400, int(data["heartbeat_interval_seconds"] or 0)))
        if "extra_headers" in data:
            h = data["extra_headers"]
            out: dict[str, str] = {}
            if isinstance(h, dict):
                for k, x in h.items():
                    k = str(k).strip()
                    if not k:
                        continue
                    x = str(x)
                    cur = next((v for kk, v in p.extra_headers.items()
                                if kk.lower() == k.lower()), None)
                    # 值与当前脱敏值一致 → 用户未修改，保留原值
                    out[k] = cur if (cur is not None and x == mask_key(cur)) else x
            p.extra_headers = out
        return p

    def update_server(self, data: dict[str, Any]) -> None:
        """更新服务器设置（转发服务端口 / 虚拟环境 python，均即时生效）。"""
        c = self.config
        if "proxy_listen_port" in data:
            try:
                port = int(data["proxy_listen_port"])
            except (TypeError, ValueError):
                return
            c.proxy_listen_port = max(0, min(65535, port))
        if "venv_python" in data:
            c.venv_python = str(data["venv_python"]).strip()

    def get_service(self, svc_id: str) -> McpService | None:
        for s in self.config.mcp_services:
            if s.id == svc_id:
                return s
        return None
