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

```bash
GOST_THREAD_API_TOKEN=dev-token \
uv run gost-thread api serve \
  --host 127.0.0.1 \
  --port 8765 \
  --config-dir "$PWD/configs" \
  --project-dir "$PWD" \
  --no-sudo
```

启动后：

```text
API:       http://127.0.0.1:8765
Swagger UI http://127.0.0.1:8765/docs
OpenAPI:   http://127.0.0.1:8765/openapi.json
Health:    http://127.0.0.1:8765/health
```

查看启动参数：

```bash
uv run gost-thread api serve --help
```

也可以通过模块启动：

```bash
uv run uvicorn gost_thread.http_api.app:app \
  --host 127.0.0.1 \
  --port 8765
```

模块启动方式的配置来自环境变量。

## 2. 鉴权

设置 `GOST_THREAD_API_TOKEN` 后，除 `/health` 外的所有 `/api/v1` 接口都要求：

```http
Authorization: Bearer <GOST_THREAD_API_TOKEN>
```

未设置 token 时允许本机无鉴权访问，适合开发。绑定非 loopback 地址时，CLI
会拒绝在未设置 token 的情况下启动：

```bash
export GOST_THREAD_API_TOKEN='use-a-long-random-value'
uv run gost-thread api serve --host 0.0.0.0
```

不要在命令行参数中直接传 token，避免它出现在 shell 历史和进程列表中。

## 3. 响应格式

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
| `401` | token 缺失或错误 |
| `403` | 权限不足 |
| `404` | profile、矿工或服务不存在 |
| `409` | 另一个变更操作正在执行 |
| `422` | 请求参数或配置无效 |
| `500` | 未处理的内部错误 |
| `502` | systemd、网络或外部命令失败 |
| `503` | 采矿数据链路未运行 |

## 4. API 列表

| 方法 | 路径 | 功能 |
| --- | --- | --- |
| `GET` | `/health` | Liveness，始终不要求 token |
| `GET` | `/api/v1/health` | Readiness，矿工和 GOST client 均运行时返回 200 |
| `GET` | `/api/v1/status` | 查询服务状态 |
| `GET` | `/api/v1/diagnostics/nvidia-smi` | 执行 `nvidia-smi` |
| `GET` | `/api/v1/diagnostics/miner-journal` | 查询矿工 journal |
| `GET` | `/api/v1/profiles` | profile 列表 |
| `GET` | `/api/v1/profiles/validate` | 只读校验 profile 元数据 |
| `GET` | `/api/v1/profiles/{pool}` | profile 详情 |
| `POST` | `/api/v1/profiles/{pool}/activate` | 应用 profile |
| `GET` | `/api/v1/miners` | 矿工安装状态 |
| `POST` | `/api/v1/miners/install` | 安装矿工 |
| `POST` | `/api/v1/miners/update` | 更新矿工 |
| `POST` | `/api/v1/miners/start` | 准备 client 并启动矿工 |
| `POST` | `/api/v1/miners/stop` | 停止并禁用矿工 |
| `POST` | `/api/v1/miners/restart` | 准备 client 并重启矿工 |
| `GET` | `/api/v1/services` | 查询 GOST server/client |
| `POST` | `/api/v1/services/install` | 安装 GOST 配置和 unit |
| `POST` | `/api/v1/services/{service}/{action}` | 启动、停止或重启 GOST 服务 |

## 5. curl 示例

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

## 6. Python 客户端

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

## 7. 部署建议

HTTP API 会修改 `/etc`、矿工目录和 systemd 状态。生产部署建议：

1. 只监听 `127.0.0.1` 或受防火墙保护的私网地址。
2. 设置高强度 `GOST_THREAD_API_TOKEN`。
3. 远端访问通过 Nginx/Caddy 提供 TLS，不直接暴露 Uvicorn。
4. API 只运行一个 worker；操作锁是进程内锁。
5. 需要写系统目录时，以 root 运行并设置 `GOST_THREAD_USE_SUDO=0`。
6. 不要把 token、钱包或密码写入访问日志。

systemd 示例：

```ini
[Unit]
Description=GOST Thread HTTP API
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/gost_thread
Environment=GOST_THREAD_CONFIG_DIR=/etc/gost-thread
Environment=GOST_THREAD_PROJECT_DIR=/opt/gost_thread
Environment=GOST_THREAD_USE_SUDO=0
EnvironmentFile=/etc/gost-thread/http-api.env
ExecStart=/opt/gost_thread/.venv/bin/gost-thread api serve \
  --host 127.0.0.1 --port 8765 --no-sudo
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

`/etc/gost-thread/http-api.env`：

```bash
GOST_THREAD_API_TOKEN=replace-with-a-long-random-token
```

文件权限建议为 `0600`。

## 8. 当前限制

- 安装、更新、profile 切换和服务操作当前是同步 HTTP 请求。
- 同一时间只允许一个变更操作，第二个请求返回 `409`。
- 操作锁和 API 状态保存在单个进程内，因此不要启动多个 worker。
- 不提供通用 shell、任意 systemctl unit 或任意 systemd action 接口。
- 默认不启用 CORS；Web 前端同源部署或由反向代理配置。
