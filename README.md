# ai_proxy

轻量本地 LLM 代理小软件：单进程、单端口，集 **流式转发、按天用量统计、报文缓存、MCP 服务管理** 于一体，内置 **Web 配置控制台**（Apple / Tesla 官网风格）。

跨平台：Windows / Linux（x86_64 与 arm64）。纯 Python 实现，无本地编译依赖。

## 功能

| 功能 | 说明 |
| --- | --- |
| 流式转发 | OpenAI 兼容 `/v1/*` 转发，SSE 流式原样透传；可配置 Bearer Key、超时、模型覆盖 |
| Disable 证书 | 一键关闭上游 SSL 证书校验（自签名 / 内网网关场景） |
| 按天用量 | 按天、按模型记录 prompt / completion tokens 与请求、错误数；优先取上游 `usage` 字段，缺失时本地估算（CJK 感知） |
| 报文缓存 | 保留最近 N 次请求/响应（上限可配），单报文截断大小可配；Authorization 自动脱敏；用于事后查找报错 |
| 错误分析 | 汇总 4xx/5xx 与连接异常，按状态码 / 路径统计 |
| MCP 管理 | 直接调用**现有 MCP 的 Python 文件**（自动组装 uvicorn 命令拉起）或任意命令；状态、端口健康检查、日志尾部、随 ai_proxy 自启动 |
| Web 配置端 | 启动时用 `--port` 指定端口，浏览器访问本机即可；所有配置保存后**即时生效**；14 天用量堆叠图、按模型统计 |
| 加密持久化 | 配置经 Fernet 加密（AES-CBC + HMAC）存于 `data/config.enc`，密钥 `data/key.key`（0600）；统计存 SQLite `data/ai_proxy.db`。**全程无明文 txt/json** |

## 快速开始

要求：Python 3.10+（无需其他系统依赖）。

### Windows

双击 `run.bat`（首次运行自动创建 `.venv` 并安装依赖），或手动执行：

```bat
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m ai_proxy --port 8700
```

### Linux（x86_64 / arm64）

```sh
chmod +x run.sh
./run.sh --port 8700
```

### 参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--port` | `8700` | 监听端口（Web 控制台与代理共用） |
| `--host` | `127.0.0.1` | 监听地址（如需局域网/服务器访问用 `0.0.0.0`） |
| `--data-dir` | `<ai_proxy>/data` | 数据目录（加密配置 + 统计库），可随软件整体搬迁 |

### 首次使用

1. 浏览器打开 `http://127.0.0.1:8700`
2. 「代理设置」填写上游 Base URL（如 `https://api.openai.com/v1`）与 Bearer Key，保存（即时生效）
3. 把客户端（OpenAI SDK / 任意兼容客户端）的 base_url 指向 `http://127.0.0.1:8700/v1` 即可

## MCP 服务（直接调用现有文件）

「MCP 服务」页填写**现有 MCP 的 Python 文件绝对路径** + uvicorn 属性 + 端口后，ai_proxy 自动组装并在文件所在目录启动：

```
<python> -m uvicorn <文件名>:<属性> --host 127.0.0.1 --port <端口>
```

（Windows 下不弹控制台窗口。）文件留空时可改用自定义启动命令。「随 ai_proxy 启动」勾选后，下次 ai_proxy 启动自动拉起。

> 若 MCP 应用由 FastMCP 生成，uvicorn 属性通常填 `mcp.streamable_http_app()`（或 `sse_app()`）的返回变量名；文件里直接 `app = ...` 的填 `app`。

## 数据与安全

- `data/config.enc` — Fernet 加密配置（含 Bearer Key）
- `data/key.key` — 解密密钥（0600 权限；丢失则配置无法解密，属正常设计）
- `data/ai_proxy.db` — SQLite（按天用量、报文缓存）
- 整个 `data/` 目录可随软件拷贝迁移，磁盘上无明文敏感信息
- 报文缓存中 Authorization 头已脱敏；请求/响应体按配置的截断大小保留

## 本地测试（无需真实 Key）

```sh
# 终端 1：模拟 OpenAI 兼容上游
python tools/mock_llm.py --port 8799

# 终端 2：ai_proxy（Web 里把上游指向 http://127.0.0.1:8799/v1）
python -m ai_proxy --port 8700
```

- 客户端指向 `http://127.0.0.1:8700/v1`，model 随意，流式 / 一次性均可
- `POST /v1/mock_error`（经代理）模拟上游 500，验证缓存与错误分析
- `tools/mock_mcp.py` 是最小服务，可加为受管 MCP 服务（属性 `app`）验证启停/健康检查/日志

## FAQ

- **上游 401**：检查 Bearer Key。控制台只显示脱敏值，修改 Key 时必须输入完整值（只保留脱敏值会拒绝保存）。
- **自签名证书报错**：关闭「校验 SSL 证书」。
- **流式中途断了**：到「报文缓存 / 错误分析」查看完整请求/响应与错误信息。
- **端口被占用**：换 `--port`。
- **换机器 / 迁移**：把整个 `ai_proxy/` 目录拷走即可（含 `data/`），新机器装好 Python 后重新 `run.bat` / `run.sh`。
