# ai_proxy

轻量本地 LLM 代理小软件：单进程，Web 控制台与 LLM 转发服务可同端口或分端口，集 **流式转发、按天用量统计、请求时长分位统计、报文缓存、MCP 服务管理、模型可用性探测** 于一体，内置 **Web 配置控制台**（科技淡蓝风格，浮动侧边栏面板 + 滑动选中指示器）。

跨平台：Windows / Linux（x86_64 与 arm64）。纯 Python 实现，无本地编译依赖。

## 功能

| 功能 | 说明 |
| --- | --- |
| 流式转发 | OpenAI 兼容 `/chat/completions` 转发（客户端入口路径不带 `/v1` 前缀，上游 Base URL 含不含 `/v1` 均可），SSE 流式**逐行增量透传**（上游每产出一行立即下发客户端，不等整包返回）；可配置 Bearer Key、超时、模型覆盖 |
| Disable 证书 | 一键关闭上游 SSL 证书校验（自签名 / 内网网关场景） |
| 按天用量 | 按天、按模型记录 prompt / completion tokens 与请求、错误数；优先取上游 `usage` 字段，缺失时本地估算（CJK 感知）；14 天堆叠图点击柱条下钻小时分布；**请求时长 P5/P50/P95 分位折线图**（按日 + 点击数据点下钻分时分位；含超时/报错请求，90 天保留，「重置统计」一并清空） |
| 报文缓存 | 保留最近 N 次请求/响应（上限可配），报文全文存储；Authorization 等敏感头自动脱敏；用于事后查找报错 |
| 通用 Headers | 可配置多对 Key/Value，强制覆盖下游客户端发送的同名 header；优先级：通用 headers > Bearer Key > 下游 headers；未配置的 header 原样透传 |
| 定时任务 | cron 表达式（分 时 日 月 周）周期执行已有 Python 文件；解释器用「整体设置 → 运行环境」；每次触发执行最新文件内容；启动中不可编辑/删除；脚本 print 输出持久化到 SQLite（全局保留最近 N 条，N 页面可配），行展开查看完整输出；随 ai_proxy 自启动可配 |
| 错误分析 | 汇总 4xx/5xx 与连接异常，按状态码 / 路径统计 |
| 模型可用性探测 | 每 N 秒（可配，0 = 关闭，保存即时生效）向上游发最小 ping 请求，概览页显示可用性 / 延迟 / HTTP 状态与最近 12 条探测历史；探测请求不落报文缓存、不计入 token 用量与请求时长；探测超时与转发超时一致 |
| MCP 管理 | 直接调用**现有 MCP 的 Python 文件**（自动组装 uvicorn 命令拉起）或任意命令；状态、端口健康检查、随时启停/重启、随 ai_proxy 自启动；日志**持久化**到 SQLite（与转发服务同库），按最近 N 行滚动保留（N 页面可配），重启 ai_proxy 后仍可回看；可选配置**代理端口**——客户端经代理端口访问，ai_proxy 透明转发（SSE 流式增量透传）并缓存请求/响应报文，在「MCP 服务 → 报文缓存」页查看；服务卡片显示 **工具数量**（后台定期经 MCP 协议 `tools/list` 探测，悬停可见工具名） |
| Web 配置端 | 启动时用 `--port` 指定控制台端口，浏览器访问本机即可；转发服务可另配监听端口（免重启即时生效）；所有配置保存后**即时生效**；14 天用量堆叠图 + 请求时长分位折线图、按模型统计；侧边栏实时显示 SYSTEM/LLM 状态（5 秒刷新，后端断开显示 SYSTEM OFFLINE） |
| 加密持久化 | 配置经 Fernet 加密（AES-CBC + HMAC）存于 `data/config.enc`，密钥 `data/key.key`（0600）；统计存 SQLite `data/ai_proxy.db`。**全程无明文 txt/json** |

## 快速开始

要求：Python 3.10+（无需其他系统依赖）。依赖为 `starlette / uvicorn[standard] / httpx2 / cryptography`（另保留 pydantic），最低可用版本组合已在 `requirements.txt` 中实测标注（starlette 1.10 / uvicorn 0.54 / httpx2 2.16 / cryptography 50）。

在软件目录内创建虚拟环境并启动（Windows / Linux 类似）：

```bat
:: Windows
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m ai_proxy --port 8700
```

```sh
# Linux（x86_64 / arm64）
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m ai_proxy --port 8700
```

### 参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--port` | `8700` | 控制台监听端口（控制台端口唯一可改处，配置页不可改） |
| `--host` | `127.0.0.1` | 监听地址（如需局域网/服务器访问用 `0.0.0.0`） |
| `--data-dir` | `<ai_proxy>/data` | 数据目录（加密配置 + 统计库），可随软件整体搬迁 |

### 首次使用

1. 浏览器打开 `http://127.0.0.1:8700`
2. 「代理设置」填写上游 Base URL（如 `https://api.openai.com/v1`）与 Bearer Key，保存（即时生效）
3. 把客户端（OpenAI SDK / 任意兼容客户端）的 base_url 指向 `http://127.0.0.1:8700` 即可（请求路径为 `/chat/completions`，不带 `/v1` 前缀）

### 服务监听（双端口）

- **控制台端口**：启动时 `--port` 决定，配置页只读展示；改它只能重启
- **转发服务端口**：「代理设置 → 上游与转发」内可配，**即时生效**（不重启、不跳转页面）
  - `0`（默认）：转发服务 `/chat/completions` 与控制台共用端口
  - 指定端口（如 `8800`）：转发服务额外监听该端口，客户端 base_url 指向任一口均可
  - 上游 SSE 流式响应在两个端口都逐行增量透传

### 定时任务

「定时任务」页可新增/编辑/启动/停止/删除 cron 任务：填写任务名称、cron 表达式（5 段：分 时 日 月 周，支持 `*`、`N`、`N-M`、`N,M`、步长 `*/S`、`N-M/S`）与 Python 脚本绝对路径。

- 触发时用「整体设置 → 运行环境」的解释器执行 `<python> <脚本>`（工作目录 = 脚本所在目录）；每次触发都按路径执行，**脚本修改即时生效**
- 任务**启动后不能编辑或删除**（需先停止）；上次运行未结束时下一次触发自动跳过
- 「执行历史」保存每次运行的状态/耗时/退出码与完整 print 输出（stdout+stderr），全局保留最近 N 条（N 在页面配置，10–5000）；删除任务后历史仍保留
- `tools/cron_demo.py` 是演示脚本，可用来验证调度与输出捕获

### 运行环境（虚拟环境 Python）

「整体设置 → 运行环境」可指定虚拟环境的 Python 地址（venv 目录或 python 完整路径，如 `.venv/Scripts/python.exe` / `.venv/bin/python`）：

- 保存后**下次 MCP 服务启动**（file 模式）用该解释器直接拉起服务（等价于用虚拟环境内 python 启动，不依赖 activate）
- 留空则沿用当前运行 ai_proxy 的解释器
- ai_proxy 进程自身（控制台 + 模型代理服务）使用的 python 由启动命令决定，希望它也跑在该环境时直接用环境内 python 启动即可
- 填错路径（文件/目录不存在）会被拒绝保存

## MCP 服务（直接调用现有文件）

「MCP 服务」页填写**现有 MCP 的 Python 文件绝对路径** + uvicorn 属性 + 端口 + 监听地址（127.0.0.1 仅本机 / 0.0.0.0 局域网可访问）后，ai_proxy 自动组装并在文件所在目录启动：

```
<python> -m uvicorn <文件名>:<属性> --host 127.0.0.1 --port <端口>
```

（Windows 下不弹控制台窗口。）文件留空时可改用自定义启动命令。「随 ai_proxy 启动」勾选后，下次 ai_proxy 启动自动拉起。

日志按服务持久化在 `data/ai_proxy.db`（`mcp_log` 表），滚动保留最近 N 行（添加/编辑时可配，10–5000，默认 200）；即使 ai_proxy 重启，页面上仍可回看历史日志，删除服务时其日志同步清除。

### MCP 报文代理与缓存

添加服务时可填**代理端口**：ai_proxy 在该端口监听并把请求转发到真实服务端口（SSE 流式逐行增量透传），同时把每次请求/应答全文存到「MCP 服务 → 报文缓存」页（滚动保留最近 100 条，Authorization 脱敏，流式响应聚合留存）。代理随服务启停自动联动（停止服务即释放代理端口，启动/重启自动恢复），删除服务时其缓存同步清除。

> 若 MCP 应用由 FastMCP 生成，uvicorn 属性通常填 `mcp.streamable_http_app()`（或 `sse_app()`）的返回变量名；文件里直接 `app = ...` 的填 `app`。

## 数据与安全

- `data/config.enc` — Fernet 加密配置（含 Bearer Key）
- `data/key.key` — 解密密钥（0600 权限；丢失则配置无法解密，属正常设计）
- `data/ai_proxy.db` — SQLite（按天/小时用量、请求时长分位数、报文缓存、MCP 报文缓存、MCP 日志）
- 整个 `data/` 目录可随软件拷贝迁移，磁盘上无明文敏感信息
- 报文缓存中 Authorization 头已脱敏；请求/响应体全文保留

## 本地测试（无需真实 Key）

```sh
# 终端 1：模拟 OpenAI 兼容上游
python tools/mock_llm.py --port 8799

# 终端 2：ai_proxy（Web 里把上游指向 http://127.0.0.1:8799/v1）
python -m ai_proxy --port 8700
```

- 客户端指向 `http://127.0.0.1:8700`（路径 `/chat/completions`），model 随意，流式 / 一次性均可
- `POST /mock_error`（经代理）模拟上游 500，验证缓存与错误分析
- `tools/mock_mcp.py` 是最小服务，可加为受管 MCP 服务（属性 `app`）验证启停/健康检查/日志/报文代理（填代理端口后经该端口访问，如 `GET /mcp/sse` 流式、`POST /mcp/echo` 回显）
- `tools/perf_test.py` 并发性能测试（前置同上两个服务）：流式 20 并发 × 3 轮 + 非流式 100 并发，校验流式分块完整性、延迟、成功率，`python tools/perf_test.py` 直接跑

## FAQ

- **上游 401**：检查 Bearer Key。控制台只显示脱敏值，修改 Key 时必须输入完整值（只保留脱敏值会拒绝保存）。
- **自签名证书报错**：关闭「校验 SSL 证书」。
- **流式中途断了**：到「报文缓存 / 错误分析」查看完整请求/响应与错误信息。客户端中途断开属正常结束（流已完整交付时不计错误），报文缓存里会标注 `client disconnected`。
- **请求时长卡片历史天为空**：时长分位数从部署该功能后才开始按请求落库（此前耗时只存在有上限的报文缓存里）；卡片自部署日起逐步有数据，token 用量等既有统计不受影响。
- **端口被占用**：控制台端口被占 → 换 `--port`；转发端口被占 → 改「转发服务端口」（保存时会校验占用并拒绝）。
- **换机器 / 迁移**：把整个 `ai_proxy/` 目录拷走即可（含 `data/`）；新机器重建虚拟环境 `pip install -r requirements.txt` 后用 venv 内 python 启动（或把该路径填进「整体设置 → 运行环境」）。
