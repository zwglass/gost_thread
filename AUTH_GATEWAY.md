# GOST Thread 身份验证网关

身份验证网关用于“共享前端 + 每个用户多个 GOST Thread 节点”的部署。
浏览器只访问网关；用户身份由 OIDC 证明，节点身份由一次性配对产生的独立
签名密钥证明。

## 1. 架构

```text
共享前端
  └─ OIDC Access Token
       └─ API 网关：验证用户并代理共享节点
            ├─ 每节点独立签名 ──→ 节点 A
            ├─ 每节点独立签名 ──→ 节点 B
            └─ 每节点独立签名 ──→ 节点 C
```

角色：

- `standalone`：兼容原有单机部署，静态 Bearer Token 可远程使用。
- `gateway`：验证 OIDC 用户、保存用户和节点、代理节点请求。
- `node`：只接受本机应急 Token 或网关签名请求。

OIDC 登录由共享前端使用 Authorization Code + PKCE 完成，网关作为 OIDC
Resource Server 验证 Access Token。网关不接收用户密码，也不签发 OIDC Token。

所有通过网关 OIDC 校验的用户拥有相同权限，可以查看、代理访问和撤销该网关
验证的全部节点 IP。`owner_user_id` 仍会记录，但只用于来源和审计，不参与
访问控制。

## 2. 网关配置

在 `config.toml` 中使用以下配置：

```toml
[api]
host = "0.0.0.0"
port = 8766
log_level = "info"
access_log = true
role = "gateway"
scope = "system"
use_sudo = false
timeout = 60
signature_max_age = 60
cors_origins = ["https://app.example.com"]

[api.oidc]
issuer = "https://id.example.com/realms/main"
audience = "gost-thread-gateway"
jwks_url = "https://id.example.com/jwks"
algorithms = ["RS256"]
roles_claim = "groups"
required_roles = ["gost-users"]
authorized_party = "ai-platform-web"

[api.gateway]
url = "https://10.0.0.20:8766"
signing_key = "<至少 32 字节随机主密钥>"
allowed_node_hosts = ["10.0.0.21", "10.0.0.22", "node3.example.com"]
allow_node_http = false
```

`jwks_url` 可省略，此时从
`<issuer>/.well-known/openid-configuration` 获取。`required_roles` 表示任一
角色匹配即可。

网关数据库默认使用 `PathLayout.state_dir / gateway.sqlite3`，由
`src/gost_thread/base_utils/paths.py` 统一解析，不能在 TOML 中配置任意路径。
`scope = "system"` 时使用系统级状态目录；单用户开发可使用 `"user"`。

生成主密钥：

```bash
openssl rand -hex 32
```

`api.gateway.signing_key` 用于派生每个节点的独立密钥，必须稳定保存。更换后，
所有已配对节点都需要重新注册。`config.toml` 包含密钥，权限应保持 `0600`。

`api.gateway.allowed_node_hosts` 是必填的 SSRF 防护配置。支持主机名，
可以使用 `host` 或 `host:port`；未列入的节点地址无法注册。

启动：

```bash
uv run gost-thread api serve \
  --scope system
```

网关配置了 OIDC 后，绑定非 loopback 地址不要求
`api.api_token`。如果仍设置静态 Token，它只接受直接 loopback 请求，
并拒绝带有 `X-Forwarded-For`/`X-Real-IP` 的请求。

## 3. OIDC Token 要求

共享前端向 OIDC IdP 请求 Access Token，调用网关时发送：

```http
Authorization: Bearer <Access Token>
```

网关验证：

- JWT 签名和允许的算法
- `iss` 等于 `api.oidc.issuer`
- `aud` 包含 `api.oidc.audience`
- `exp`、`iat`、`nbf`
- `sub` 存在
- 配置了 `api.oidc.required_roles` 时，角色 Claim 必须包含至少一个允许角色
- 配置了 `api.oidc.authorized_party` 时，`azp` 必须与该客户端 ID 一致

网关接受 OIDC 用户后，用户会看到并操作该网关验证的全部节点。因此应通过
`api.oidc.required_roles` 限定允许进入网关的用户。

### Keycloak 接入示例

对于部署在 `192.168.3.224` 的 `ai-platform` Realm，可以使用 Keycloak 原生
`realm_access.roles` 声明，不需要额外把角色映射到 `groups`：

```toml
[api]
role = "gateway"
cors_origins = ["https://192.168.3.224:5173"]

[api.oidc]
issuer = "https://192.168.3.224:8080/realms/ai-platform"
audience = "ai-platform-api"
jwks_url = "https://192.168.3.224:8080/realms/ai-platform/protocol/openid-connect/certs"
roles_claim = "realm_access.roles"
required_roles = ["admin", "operator", "viewer"]
authorized_party = "ai-platform-web"
```

当前 Realm 的 `ai-platform-web` Client 已把 `ai-platform-api` 写入 Access Token
的 Audience。可以先用该 Audience 完成接入；正式部署建议再增加仅属于网关的
Audience，例如 `gost-thread-gateway`，并将
`api.oidc.audience` 改为该值。

`api.oidc.required_roles` 表示“任一角色匹配即可”，不会把
`admin`、`operator`、`viewer` 映射成不同的网关权限。当前网关中所有获准的
OIDC 用户具有相同节点访问权限。

## 4. 创建配对码

用户先通过共享前端登录，再请求网关：

```http
POST /api/v1/gateway/enrollment-codes
Authorization: Bearer <Access Token>
Content-Type: application/json
```

```json
{
  "lifetime_seconds": 600
}
```

响应中的 `code` 只能使用一次。

## 5. 节点注册

先在目标电脑的 `config.toml` 中设置 node 角色和网关地址，配置中不保存节点凭据：

```toml
[api]
host = "0.0.0.0"
port = 8765
role = "node"
scope = "system"
use_sudo = false

[api.gateway]
url = "https://10.0.0.20:8766"
```

然后执行注册：

```bash
uv run gost-thread gateway enroll \
  --config-dir /etc/gost-thread \
  --code '<一次性配对码>' \
  --name worker-a \
  --endpoint https://10.0.0.21:8765
```

命令从 `/etc/gost-thread/config.toml` 的 `[api.gateway].url` 获取网关地址；
`--gateway` 仅作为临时覆盖。

命令会调用：

```http
POST /api/v1/gateway/enroll
```

成功后自动原子写入权限为 `0600` 的 `node-auth.toml`：

```toml
schema_version = 1
gateway_url = "https://10.0.0.20:8766"
node_id = "<网关分配>"
signing_key = "<一次性返回的节点密钥>"
```

文件默认路径由 `PathLayout.node_auth_file` 决定，通常是对应
`config_dir/node-auth.toml`。重复注册会原子替换该文件，并在
`PathLayout.backups_dir` 中保留旧凭据备份。`api serve` 在 node 角色下会自动
加载它，不需要读取环境变量。

节点密钥不会再次返回，也不会保存在网关数据库中。网关只保存节点 ID、所有者、
地址和状态，并使用主密钥重新派生同一节点密钥。

`node-auth.toml` 和 `config.toml` 的权限都应保持为 `0600`。

启动：

```bash
uv run gost-thread api serve \
  --scope system
```

`GOST_THREAD_MINER_DOWNLOAD_SOURCE` 支持 `gateway`、`github` 和 `auto`。
`node` 角色默认使用 `gateway`，`gateway` 角色默认直接从 GitHub 下载并缓存。
普通电脑同时配置了 `GOST_THREAD_GATEWAY_URL` 时，`auto` 也会选择
`gateway`；网关不可用时不会回退直连 GitHub。

节点应从公网撤回，只允许网关或其所在私有网络访问。节点 API 地址默认必须为
HTTPS。

## 6. 网关 API

```text
GET    /api/v1/gateway/me
GET    /api/v1/gateway/nodes
GET    /api/v1/auth/verified-ips
GET    /api/v1/gateway/miners/{miner_id}/release
GET    /api/v1/gateway/miners/{miner_id}/artifacts/{digest}
POST   /api/v1/gateway/enrollment-codes
DELETE /api/v1/gateway/nodes/{node_id}
*      /api/v1/gateway/nodes/{node_id}/proxy/{path}
```

例如查询任意已验证节点的状态：

```http
GET /api/v1/gateway/nodes/<node_id>/proxy/status
Authorization: Bearer <Access Token>
```

网关不会直接使用前端提供的 URL。它只根据已注册的 `node_id` 查询数据库地址，
并允许任意通过 OIDC 验证的用户访问当前状态为 `active` 的节点。

miner Release 和制品接口不使用 OIDC，而是使用已注册节点身份签名。Release
接口查询 GitHub、确保制品进入网关缓存，并返回 Release、资产名和 SHA-256。
制品接口只按 SHA-256 返回缓存内容，不接受 GitHub URL 或任意文件路径。

典型流程：

```text
节点签名请求 Release
  → 网关查询 GitHub 并缓存制品
  → 节点比较本机版本和 digest
  → 需要更新时按 digest 从网关复制制品
  → 节点再次校验 SHA-256 后原子安装
```

## 7. 获取已验证 IP

任意 OIDC 用户都可以调用：

```http
GET /api/v1/auth/verified-ips
Authorization: Bearer <Access Token>
```

返回示例：

```json
{
  "ok": true,
  "data": {
    "verified_ips": ["10.0.0.21", "10.0.0.22"],
    "node_count": 2,
    "allowed_node_hosts": ["10.0.0.21", "node2.example.com"],
    "nodes": [
      {
        "node_id": "node-1",
        "name": "worker-a",
        "endpoint": "https://10.0.0.21:8765",
        "host": "10.0.0.21",
        "port": 8765,
        "ips": ["10.0.0.21"]
      }
    ]
  },
  "error": null,
  "request_id": "..."
}
```

`verified_ips` 只包含尚未撤销的活动节点：

- 域名端点会使用当前 DNS 的 A/AAAA 记录
- 字面 IP 端点会直接校验并返回
- 多个节点指向同一个 IP 时只保留一次
- 主机白名单由 `api.gateway.allowed_node_hosts` 控制

## 8. 网关与节点双向认证

网关代理到节点、节点请求网关 miner 制品时，均使用 HMAC-SHA256 请求签名：

```text
timestamp
nonce
HTTP method
path + query
SHA-256(body)
node_id
user_identity
```

签名位于：

```text
X-GOST-Gateway-Node
X-GOST-Gateway-Timestamp
X-GOST-Gateway-Nonce
X-GOST-Gateway-User
X-GOST-Gateway-Signature
```

双方验证：

- 节点 ID
- 节点是否仍处于 active 状态
- 时间窗口，默认 60 秒
- 请求方法、路径、查询参数和请求体摘要
- HMAC 签名
- nonce 是否重复

节点请求网关时，`X-GOST-Gateway-User` 固定为 `node:<node_id>`。重放请求、
修改路径或 Query、错误节点 ID 和错误密钥均返回 `401`；已撤销节点返回
`403`。nonce 缓存在进程内，因此不要启动多个 worker。

## 9. 安全要求

- 共享前端和网关必须使用 HTTPS。
- 网关到节点生产环境必须使用 HTTPS；`ALLOW_NODE_HTTP=1` 只用于隔离开发网络。
- CORS 必须设置明确的共享前端来源，不能使用 `*`。
- OIDC Audience 必须专用于网关 API，不要复用其他应用的 Audience。
- 静态 Token 不得分发给共享前端用户。
- 主密钥、节点密钥和 OIDC 配置不得进入日志或聊天记录。
- 节点注册地址必须设置主机白名单，防止网关代理成为 SSRF 工具。
- 所有 OIDC 用户共享节点权限，因此必须通过必需的 OIDC 角色控制谁可以登录。
- 网关数据库建议放在持久化数据目录，并限制为服务用户可读写。
- 撤销节点会阻止网关继续代理，但不会删除节点上的本地应急 Token。
- `verified-ips` 只作为节点网络地址信息，不替代 HMAC 机器身份认证。

## 10. 当前限制

- 网关是单实例，数据库和 nonce 状态在单进程内。
- miner 制品缓存按 SHA-256 不可变寻址；当前没有自动容量回收策略。
- 当前使用 HMAC，不是 mTLS；后续可在不改路由模型的情况下增加内部 CA。
- 没有内置 OIDC 登录页面、Token 刷新或前端代码。
- 节点通过网关访问时，要求网关能够路由到节点 API。
- 节点位于 NAT 后面时，需要额外部署 WireGuard、Tailscale 或反向隧道。
