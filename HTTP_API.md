# GOST Thread HTTP API

HTTP API 使用 FastAPI 提供，直接调用与本地 CLI 相同的 `base_apis`。默认只
监听 `127.0.0.1:8765`，不经过 shell，也不接受任意命令或任意文件路径。

## 1. 安装与启动

依赖已经包含在项目环境中：

```text
fastapi
uvicorn[standard]
httpx
```

在 Git 工作树中启动开发 API：

先在 `config.toml` 中配置监听和鉴权参数：

```toml
[api]
host = "127.0.0.1"
port = 8765
ssl_certfile = ""
ssl_keyfile = ""
log_level = "info"
access_log = true
use_sudo = false
api_token = "dev-token"
cors_origins = ["*"]
```

然后启动：

```bash
sudo .venv/bin/gost-thread api serve --standalone
```

启动后：

```text
API:       http://127.0.0.1:8765
Swagger UI http://127.0.0.1:8765/docs
OpenAPI:   http://127.0.0.1:8765/openapi.json
Health:    http://127.0.0.1:8765/health
```

如需由 Uvicorn 直接提供 HTTPS，将 `ssl_certfile` 和 `ssl_keyfile` 同时设置为
证书及私钥路径；相对路径以当前 scope 的配置目录为基准。两者只能成对配置。
使用反向代理终止 TLS 时保持两者为空，并优先将 Uvicorn 绑定到 loopback。
Gateway 的公开 URL、Keycloak CA 和回调配置详见
[AUTH_GATEWAY.md](AUTH_GATEWAY.md)。

查看启动参数：

```bash
uv run gost-thread api serve --help
```

也可以通过模块启动：

```bash
uv run uvicorn gost_thread.http_api.asgi:app \
  --host 127.0.0.1 \
  --port 8765
```

`--host`、`--port`、`--log-level` 和 `--access-log`/`--no-access-log`
可用于临时覆盖 TOML。上面的 ASGI 入口不读取 `[api]`，只用于兼容已有环境变量
部署；正常启动应使用 `gost-thread api serve`。

`api serve` 不从命令行接收配置目录或配置文件路径。配置文件位置由
`PathLayout.current()` 统一解析：root 进程读取 `/etc/gost-thread/config.toml`，
普通用户进程读取当前平台的用户配置目录。启动前，它会像 `start` 一样检查项目
`configs/config.toml` 和 `configs/miners.toml`。`config.toml` 统一通过
`baseapi_config_update.update_config` 解析路径并调用 `config_update.update`，
先更新项目的源配置，再复制到当前 scope 的
`PathLayout.config_file`；`miners.toml` 随后复制到
`PathLayout.miners_catalog_file`。因此使用 `sudo` 时，项目配置会同步到
`/etc/gost-thread`。

## 2. 鉴权

默认 `standalone` 模式继续使用静态 Token。设置 `api.api_token` 后，除
`/health` 外的所有 `/api/v1` 接口都要求：

```http
Authorization: Bearer <api.api_token>
```

未设置 token 时允许本机无鉴权访问，适合开发。使用身份验证网关和多个节点时，
不要继续向共享前端分发这个静态 Token，按照
[AUTH_GATEWAY.md](AUTH_GATEWAY.md) 部署 `gateway` 和 `node` 角色。
网关角色的 `GET /api/v1/gateway/auth-config` 也是公开接口，用于前端在用户
只填写 Gateway 地址时发现 OIDC 登录参数。

网关角色默认使用服务端 OIDC 会话。前端跳转登录：

```text
GET /api/v1/gateway/login
```

Gateway 完成 callback、Token 交换和刷新，只设置 HttpOnly Session Cookie。
浏览器不接触 Access Token。业务请求由 `credentials: "include"` 自动携带
Cookie；变更请求还需提交 Session 状态接口返回的 `X-CSRF-Token`。

为兼容命令行和已有部署，网关仍接受直接 Bearer Access Token；新的共享前端
不应使用该路径。OIDC Bearer 和 Cookie 会话都应用
`api.oidc.required_roles` 角色限制。

所有通过网关校验的 OIDC 用户权限相同，可以访问该网关验证的全部节点。
`GET /api/v1/auth/verified-ips` 返回这些节点当前解析出的全部 IP；详细说明见
[AUTH_GATEWAY.md](AUTH_GATEWAY.md)。

静态 Token 在 `gateway`/`node` 模式下只接受 loopback 请求，作为本机应急入口。
不要在命令行参数中直接传 Token，避免它出现在 shell 历史和进程列表中。

节点下载 miner 制品时使用机器签名，不使用 OIDC 或静态 Token：

```text
X-GOST-Gateway-Node
X-GOST-Gateway-Timestamp
X-GOST-Gateway-Nonce
X-GOST-Gateway-User: node:<node_id>
X-GOST-Gateway-Signature
```

签名覆盖方法、路径、查询参数和请求体。机器认证要求节点已注册且未撤销；
`verified-ips` 不能替代该签名。

## 3. 跨域访问

HTTP API 支持 CORS，并允许 `Authorization` 等请求头。响应还会通过
`Access-Control-Expose-Headers` 暴露 `X-Request-ID`。未配置来源时为了兼容
保留通配符：

```http
Access-Control-Allow-Origin: *
```

生产环境建议通过 `api.cors_origins` 限制允许的来源。来源末尾的 `/` 会自动
移除：

```toml
[api]
cors_origins = [
  "https://admin.example.com",
  "https://backup.example.com",
]
```

Gateway Cookie 跨域部署必须显式启用凭证：

```toml
[api]
cors_origins = ["https://app.example.com"]
cors_allow_credentials = true
```

此时响应包含 `Access-Control-Allow-Credentials: true`，前端请求必须使用
`credentials: "include"`。凭证模式不能与 `*` Origin 同时使用。设置空来源可
关闭 CORS：

```toml
[api]
cors_origins = []
```

## 4. 响应格式

所有接口使用统一 JSON 信封：

```json
{
  "ok": true,
  "data": {},
  "error": null,
  "request_id": "6f0a..."
}
```

失败时：

```json
{
  "ok": false,
  "data": null,
  "error": {
    "type": "OperationFailed",
    "message": "pearl-miner.service is not installed",
    "details": null
  },
  "request_id": "6f0a..."
}
```

客户端可以通过请求头指定 request ID：

```http
X-Request-ID: my-request-123
```

响应会通过 `X-Request-ID` 返回同一个值。未提供或格式无效时自动生成。

HTTP 状态码：

| 状态码 | 含义 |
| --- | --- |
| `200` | 请求已完成 |
| `401` | Session Cookie 或 Bearer token 缺失、过期或错误 |
| `403` | 角色不足、CSRF Token 错误或 Origin 不允许 |
| `404` | profile、矿工或服务不存在 |
| `409` | 另一个变更操作正在执行 |
| `422` | 请求参数或配置无效 |
| `500` | 未处理的内部错误 |
| `502` | systemd、IdP、节点网络或外部命令失败 |
| `503` | 功能未配置或采矿数据链路未运行 |

## 5. API 列表

| 方法 | 路径 | 功能 |
| --- | --- | --- |
| `GET` | `/health` | Liveness，始终不要求 token |
| `GET` | `/api/v1/gateway/auth-config` | 网关公开登录配置，不要求 token |
| `GET` | `/api/v1/gateway/login` | 发起 Gateway OIDC 登录 |
| `GET` | `/api/v1/gateway/callback` | 完成 OIDC 回调并建立 Cookie 会话 |
| `GET` | `/api/v1/gateway/session` | 查询 Cookie 会话状态 |
| `POST` | `/api/v1/gateway/session/refresh` | 刷新 Gateway 会话 |
| `POST` | `/api/v1/gateway/logout` | 撤销 Gateway 会话并退出 |
| `GET` | `/api/v1/health` | Readiness，矿工和 GOST client 均运行时返回 200 |
| `GET` | `/api/v1/status` | 查询服务状态 |
| `GET` | `/api/v1/diagnostics/nvidia-smi` | 执行 `nvidia-smi` |
| `GET` | `/api/v1/diagnostics/miner-journal` | 查询矿工 journal |
| `GET` | `/api/v1/profiles` | profile 列表 |
| `GET` | `/api/v1/profiles/validate` | 只读校验 profile 元数据 |
| `GET` | `/api/v1/profiles/{pool}` | profile 详情 |
| `POST` | `/api/v1/profiles/{pool}/activate` | 应用 profile |
| `GET` | `/api/v1/miners` | 矿工安装状态 |
| `GET` | `/api/v1/gateway/miner-statuses` | 网关聚合所有活动节点的矿机状态 |
| `GET` | `/api/v1/gateway/nodes/{node_id}/status` | 立即刷新并返回一个节点状态 |
| `GET` | `/api/v1/gateway/miners/{miner_id}/release` | 节点签名获取最新 GitHub Release 清单 |
| `GET` | `/api/v1/gateway/miners/{miner_id}/artifacts/{digest}` | 节点签名复制已缓存制品 |
| `POST` | `/api/v1/gateway/nodes/{node_id}/miners/start` | 网关签名转发启动命令 |
| `POST` | `/api/v1/gateway/nodes/{node_id}/miners/stop` | 网关签名转发停止命令 |
| `POST` | `/api/v1/gateway/nodes/{node_id}/miners/restart` | 网关签名转发重启命令 |
| `POST` | `/api/v1/miners/install` | 安装矿工 |
| `POST` | `/api/v1/miners/update` | 更新矿工 |
| `POST` | `/api/v1/miners/start` | 准备 client 并启动矿工 |
| `POST` | `/api/v1/miners/stop` | 停止并禁用矿工 |
| `POST` | `/api/v1/miners/restart` | 准备 client 并重启矿工 |
| `GET` | `/api/v1/services` | 查询 GOST server/client |
| `POST` | `/api/v1/services/install` | 安装 GOST 配置和 unit |
| `POST` | `/api/v1/services/{service}/{action}` | 启动、停止或重启 GOST 服务 |

网关角色会后台签名请求每个活动节点的 `/api/v1/status`，并将结果保存在
gateway 数据库中。共享前端只调用 auth_gateway，不直接访问节点 API。节点
endpoint 和共享引导密钥来自 `[api.node]` 与 `[api.enrollment]`；状态轮询间隔
来自 `[api.gateway]`。

## 6. curl 示例

以下示例假设：

```bash
export API=http://127.0.0.1:8765
export TOKEN='dev-token'
export AUTH="Authorization: Bearer $TOKEN"
```

健康检查：

```bash
curl -s "$API/health"
curl -s -H "$AUTH" "$API/api/v1/health"
```

查询状态：

```bash
curl -s -H "$AUTH" "$API/api/v1/status"

curl -s -H "$AUTH" \
  --get \
  --data-urlencode "service=gost-client.service" \
  --data-urlencode "service=pearl-miner.service" \
  "$API/api/v1/status"
```

GPU 和矿工日志：

```bash
curl -s -H "$AUTH" "$API/api/v1/diagnostics/nvidia-smi"

curl -s -H "$AUTH" \
  --get \
  --data-urlencode "arg=--query-gpu=index,name,memory.used,memory.total" \
  --data-urlencode "arg=--format=csv,noheader" \
  "$API/api/v1/diagnostics/nvidia-smi"

curl -s -H "$AUTH" \
  "$API/api/v1/diagnostics/miner-journal?unit=pearl-miner&lines=100"
```

Profiles：

```bash
curl -s -H "$AUTH" "$API/api/v1/profiles"
curl -s -H "$AUTH" "$API/api/v1/profiles/validate"
curl -s -H "$AUTH" "$API/api/v1/profiles/luckypool"

curl -s -H "$AUTH" \
  -H "Content-Type: application/json" \
  -X POST \
  -d '{
    "miner": "srbminer",
    "miner_args": ["--no-tui"],
    "restart_services": true
  }' \
  "$API/api/v1/profiles/luckypool/activate"
```

`restart_services` 省略时沿用 `GOST_THREAD_RESTART_SERVICES` 配置。

矿工：

```bash
curl -s -H "$AUTH" "$API/api/v1/miners"
curl -s -H "$AUTH" \
  "$API/api/v1/miners?miner_id=srbminer&miner_id=onezerominer"

curl -s -H "$AUTH" \
  -H "Content-Type: application/json" \
  -X POST \
  -d '{"miner_ids": ["srbminer"], "update": false}' \
  "$API/api/v1/miners/install"

curl -s -H "$AUTH" \
  -H "Content-Type: application/json" \
  -X POST \
  -d '{"miner_ids": null}' \
  "$API/api/v1/miners/update"

curl -s -H "$AUTH" \
  -H "Content-Type: application/json" \
  -X POST \
  -d '{"pool": "luckypool", "miner": "srbminer"}' \
  "$API/api/v1/miners/start"

curl -s -H "$AUTH" -X POST "$API/api/v1/miners/stop"

curl -s -H "$AUTH" \
  -H "Content-Type: application/json" \
  -X POST \
  -d '{"pool": "peryn", "miner": "onezerominer"}' \
  "$API/api/v1/miners/restart"
```

GOST services：

```bash
curl -s -H "$AUTH" "$API/api/v1/services"

curl -s -H "$AUTH" \
  -H "Content-Type: application/json" \
  -X POST \
  -d '{"role": "client", "no_systemd": false}' \
  "$API/api/v1/services/install"

curl -s -H "$AUTH" -X POST "$API/api/v1/services/gost-client/start"
curl -s -H "$AUTH" -X POST "$API/api/v1/services/gost-client/stop"
curl -s -H "$AUTH" -X POST "$API/api/v1/services/gost-client/restart"
curl -s -H "$AUTH" -X POST "$API/api/v1/services/all/restart"
```

## 7. Python 客户端

```python
import httpx

base_url = "http://127.0.0.1:8765"
headers = {"Authorization": "Bearer dev-token"}

with httpx.Client(
    base_url=base_url,
    headers=headers,
    timeout=httpx.Timeout(300.0, connect=5.0),
) as client:
    response = client.get("/api/v1/status")
    response.raise_for_status()
    print(response.json()["data"])
```

安装、更新和 profile 切换可能超过一分钟，客户端读写超时应单独设置，不能只依赖
默认的 5 秒超时。

## 8. 部署建议

HTTP API 会修改 `/etc`、矿工目录和 systemd 状态。生产部署建议：

1. 只监听 `127.0.0.1` 或受防火墙保护的私网地址。
2. 多节点部署使用身份验证网关和 OIDC，不在共享前端放置静态 Token。
3. 远端访问通过 Nginx/Caddy 提供 TLS，不直接暴露 Uvicorn。
4. API 只运行一个 worker；操作锁是进程内锁。
5. 需要写系统目录时，以 root 运行并设置 `api.use_sudo = false`。
6. 不要把 token、钱包或密码写入访问日志。
7. 生产环境通过 `api.cors_origins` 设置明确的前端来源白名单。
8. 节点通过 HTTPS 和网关签名通信，只允许网关访问节点 API。
9. 节点可通过 `api.node.allowed_gateway_sources` 设置直连来源 IP/CIDR
   白名单；这是 HMAC 认证之外的第二层防护。

systemd 示例：

```ini
[Unit]
Description=GOST Thread HTTP API
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/gost_thread
ExecStart=/opt/gost_thread/.venv/bin/gost-thread api serve --node --no-sudo
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

监听地址和端口来自 `[api.node]` 或 `[api.gateway]`，通用 Token、OIDC 和 CORS
配置来自 `/etc/gost-thread/config.toml`。文件包含 Token 和签名密钥，权限必须
设置为 `0600`。

## 9. 当前限制

- 安装、更新、profile 切换和服务操作当前是同步 HTTP 请求。
- 同一时间只允许一个变更操作，第二个请求返回 `409`。
- 操作锁和 API 状态保存在单个进程内，因此不要启动多个 worker。
- 不提供通用 shell、任意 systemctl unit 或任意 systemd action 接口。
- CORS 兼容默认仍允许任意来源；生产环境必须设置来源白名单。
- 网关当前使用每节点 HMAC 请求签名，尚未实现 mTLS 证书签发。
- 当前网关为单实例，不提供多网关高可用和集中式 Session。
