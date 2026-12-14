# GOST Thread 身份验证网关

身份验证网关用于“共享前端 + 每个用户多个 GOST Thread 节点”的部署。
浏览器只访问网关；用户身份由 OIDC 证明，节点身份由共享引导密钥产生的独立
签名密钥证明。

## 1. 架构

```text
共享前端
  └─ HttpOnly Gateway Session Cookie
       └─ API 网关
            ├─ 完成 OIDC Authorization Code + PKCE
            ├─ 在服务端保存 Access/Refresh Token
            ├─ 验证用户并代理共享节点
            ├─ 每节点独立签名 ──→ 节点 A
            ├─ 每节点独立签名 ──→ 节点 B
            └─ 每节点独立签名 ──→ 节点 C
```

角色：

- `standalone`：兼容原有单机部署，静态 Bearer Token 可远程使用。
- `gateway`：作为 OIDC BFF 登录、维护 Cookie 会话、保存用户和节点、代理请求。
- `node`：只接受本机应急 Token 或网关签名请求。

OIDC 登录由网关使用 Authorization Code + PKCE 完成。授权码交换、Token 刷新
和 Token 存储都在网关服务端执行；浏览器只持有不透明的 HttpOnly Session
Cookie，不接触 Access Token、Refresh Token 或 ID Token。

所有通过网关 OIDC 校验的用户拥有相同权限，可以查看、代理访问和撤销该网关
验证的全部节点 IP。`owner_user_id` 仍会记录，但只用于来源和审计，不参与
访问控制。

## 2. 网关配置

在 `config.toml` 中使用以下配置：

```toml
[api]
log_level = "info"
access_log = true
use_sudo = false
timeout = 60
signature_max_age = 60
cors_origins = ["https://app.example.com"]
cors_allow_credentials = true

[api.enrollment]
code = ""

[api.gateway]
enabled = true
host = "0.0.0.0"
port = 8766
ssl_certfile = "/etc/gost-thread/tls/fullchain.pem"
ssl_keyfile = "/etc/gost-thread/tls/privkey.pem"
public_url = "https://10.0.0.20:8766"
status_poll_seconds = 10
signing_key = "<至少 32 字节随机主密钥>"
allowed_node_hosts = ["10.0.0.21", "10.0.0.22", "node3.example.com"]
allow_node_http = false

[api.gateway.oidc]
issuer = "https://id.example.com/realms/main"
audience = "gost-thread-gateway"
jwks_url = "https://id.example.com/jwks"
ca_bundle = ""
algorithms = ["RS256"]
roles_claim = "groups"
required_roles = ["gost-users"]
authorized_party = "ai-platform-web"
scope = "openid profile email"
client_id = "ai-platform-web"
client_secret = ""
redirect_uri = "https://10.0.0.20:8766/api/v1/gateway/callback"
post_logout_redirect_uri = "https://app.example.com/"
token_endpoint_auth_method = "none"

[api.gateway.session]
cookie_name = "__Host-gost_session"
cookie_secure = true
cookie_same_site = "none"
cookie_domain = ""
cookie_path = "/"
ttl_seconds = 28800
idle_ttl_seconds = 3600
refresh_leeway_seconds = 60
encryption_key = "<独立且至少 32 字节的随机密钥>"
```

### 2.1 Gateway HTTPS 与公开地址

如果 Uvicorn 直接终止 TLS，在 `[api.gateway]` 中同时配置证书和私钥：

```toml
[api.gateway]
host = "0.0.0.0"
port = 8766
ssl_certfile = "/etc/gost-thread/tls/fullchain.pem"
ssl_keyfile = "/etc/gost-thread/tls/privkey.pem"
```

相对路径以当前 scope 的配置目录为基准。配置后
`api serve --gateway` 会直接监听 HTTPS；
证书必须包含浏览器实际访问地址的 SAN，例如 `192.168.3.224`。

也可以让 Nginx/Caddy 等反向代理终止 TLS，再将 HTTP 转发到 Gateway。此时不要
配置 `ssl_certfile`/`ssl_keyfile`，并应优先让 Uvicorn 只监听 loopback 地址。
代理必须保留正确的 `Host` 和 `X-Forwarded-Proto` 请求头。

`api.gateway.public_url` 可以留空。`auth-config` 和节点注册响应会
从当前请求的协议和 Host 自动生成公开地址，因此直接 HTTPS 时返回
`https://192.168.3.224:8766`，经反向代理时返回代理对外的 HTTPS 地址。存在多个
外部域名、NAT 端口映射或代理请求头不可信时，仍应显式填写该值。

节点不能用这种方式推导 Gateway 地址，因为节点无法从自己的监听地址得知
远端 Gateway；节点配置中的 `[api.node].gateway_url` 仍为必填。

OIDC 的 `redirect_uri` 仍应显式配置，并且必须与 IdP Client 中登记的值完全一致：

```text
https://192.168.3.224:8766/api/v1/gateway/callback
```

`jwks_url` 可省略，此时从
`<issuer>/.well-known/openid-configuration` 获取。`required_roles` 表示任一
角色匹配即可。`client_id` 是网关向 IdP 发起登录和 Token 交换时使用的 OIDC
Client；`authorized_party` 是 Access Token 允许的 `azp`。两者应保持一致，或者
明确配置为同一套 Gateway 客户端。`scope` 必须包含 `openid`；需要长期刷新时，
根据 IdP 策略加入 `offline_access` 或确保 IdP 为 Code Flow 签发 Refresh Token。

如果 Keycloak 使用私有 CA 或自签名 CA 签发证书，可在
`[api.gateway.oidc]` 中指定该 CA
证书链，而不是关闭 TLS 校验：

```toml
[api.gateway.oidc]
ca_bundle = "/etc/gost-thread/tls/keycloak-ca.pem"
```

该 CA 同时用于 Discovery、Token Endpoint、JWKS 和 ID Token 验签所需的证书获取。
Keycloak 证书必须通过 SAN 匹配 `issuer` 中的主机名或 IP；仅信任 CA 不会绕过
主机名不匹配。Discovery 失败时，服务日志会记录 issuer、请求 URL 和底层网络或
TLS 错误，可用 `journalctl -u gost-thread-api -n 100 --no-pager` 查看。

`redirect_uri` 必须与 IdP Client 中登记的地址完全一致。公共客户端使用 PKCE，
`token_endpoint_auth_method = "none"`；Confidential Client 可设置为
`client_secret_basic` 或 `client_secret_post`，并配置 `client_secret`。

Session Cookie 默认使用 `__Host-gost_session`，因此必须满足 Secure、Path=/ 且
不设置 Domain。跨站前端使用 `SameSite=None` 时还必须启用 HTTPS。

共享前端只需要用户填写 Gateway 地址即可发现登录配置：

```http
GET /api/v1/gateway/auth-config
```

该接口不需要登录，返回 `gateway_url`、`role` 和 `oidc` 的 `issuer`、
`client_id`、`audience`、`scope`。其中 `client_id` 来自
`api.oidc.client_id`。若网关未配置完整的 `gateway_url`、OIDC
Issuer/Audience 和前端 Client ID，接口返回 `503`。

共享前端随后直接跳转到：

```http
GET /api/v1/gateway/login?return_to=/nodes
```

Gateway 会跳转到 IdP。callback 成功后，Gateway 设置 Session Cookie 和
CSRF Cookie，并跳回 `return_to`。`return_to` 只允许站内相对路径或
`api.cors_origins` 中的来源。

网关数据库默认使用 `PathLayout.state_dir / gateway.sqlite3`，由
`src/gost_thread/base_utils/paths.py` 统一解析，不能在 TOML 中配置任意路径。
root 进程使用系统级状态目录；普通用户进程使用用户状态目录。

生成主密钥：

```bash
openssl rand -hex 32
```

`api.gateway.session.encryption_key` 用于加密数据库中的 Access/Refresh Token
和登录事务中的 PKCE Verifier。它与节点签名密钥相互独立；至少使用 32 字节
随机值，并与 `config.toml` 一起保持 `0600` 权限。

`api.gateway.signing_key` 用于派生每个节点的独立密钥，必须稳定保存。更换后，
所有已配对节点都需要重新注册。`config.toml` 包含密钥，权限应保持 `0600`。

`api.enrollment.code` 是网关和节点共享的引导密钥，只保存一份。网关启动时
如果该值为空，会生成
至少 32 字节的随机密钥，并通过 `baseapi_config_update.update_config` 调用
`config_update.update`，先备份、原子写回项目 `configs/config.toml`，再复制到
当前 root 或用户配置目录；如果已有非空值，网关不会修改它。源文件的权限和
所有者会保留。这样可以避免下次启动复制空值后重新生成注册密钥。共享引导密钥
可以重复注册节点，节点与网关的长期认证仍使用每个节点独立的签名密钥。

`api.gateway.status_poll_seconds` 控制网关后台拉取节点状态的时间间隔，默认
10 秒。

`api.gateway.allowed_node_hosts` 是必填的 SSRF 防护配置。支持主机名，
可以使用 `host` 或 `host:port`；未列入的节点地址无法注册。

`api.node.allowed_gateway_sources` 是节点端的网络层来源白名单，支持精确
IP 和 CIDR。配置后，节点只接受本机 loopback 或列表内的直连来源地址，并且
仍会继续验证网关 HMAC 签名。空数组表示不启用来源 IP 限制。

启动：

```bash
sudo .venv/bin/gost-thread api serve --gateway

# 或安装并独立启动 systemd 服务
sudo .venv/bin/gost-thread api start gateway
```

网关配置了 OIDC 后，绑定非 loopback 地址不要求
`api.api_token`。如果仍设置静态 Token，它只接受直接 loopback 请求，
并拒绝带有 `X-Forwarded-For`/`X-Real-IP` 的请求。

## 3. OIDC 与 Cookie 会话

登录和会话流程：

```text
浏览器 → GET /api/v1/gateway/login
Gateway → 302 IdP，携带 state/nonce/PKCE challenge
IdP → GET /api/v1/gateway/callback?code=...&state=...
Gateway → 校验 state/PKCE/nonce，交换 Token
Gateway → Set-Cookie Session + CSRF，303 回共享前端
浏览器 → 后续 API 请求自动携带 Cookie
Gateway → 接近过期时使用 Refresh Token 自动续期
```

会话接口：

```text
GET  /api/v1/gateway/session
POST /api/v1/gateway/session/refresh
POST /api/v1/gateway/logout
```

`session` 返回用户身份和 CSRF Token；业务请求只使用 Cookie，不再把
Access Token 发给浏览器。Cookie 认证的 `POST/PUT/PATCH/DELETE` 还必须携带：

```http
X-CSRF-Token: <session.data.csrf_token>
Origin: https://app.example.com
```

前端 `fetch` 必须启用凭证：

```js
fetch(`${gatewayUrl}/api/v1/gateway/session`, {
  credentials: "include"
})
```

`logout` 会立即撤销本地 Session，并可选调用 IdP Token Revocation 和
RP-Initiated Logout。`logout_url` 不为空时，前端可跳转到该地址完成联合退出。

网关验证 Access Token 和 ID Token：

- JWT 签名和允许的算法
- `iss` 等于 `api.oidc.issuer`
- `aud` 包含 `api.oidc.audience`
- `exp`、`iat`、`nbf`
- `sub` 存在
- 配置了 `api.oidc.required_roles` 时，角色 Claim 必须包含至少一个允许角色
- 配置了 `api.oidc.authorized_party` 时，`azp` 必须与该客户端 ID 一致
- ID Token 的 issuer、audience、签名和 nonce 必须匹配
- Role Claim 在每次刷新后重新校验

网关接受 OIDC 用户后，用户会看到并操作该网关验证的全部节点。因此应通过
`api.oidc.required_roles` 限定允许进入网关的用户。

### Keycloak 接入示例

对于部署在 `192.168.3.224` 的 `ai-platform` Realm，可以使用 Keycloak 原生
`realm_access.roles` 声明，不需要额外把角色映射到 `groups`：

*** 需要把caddy证书复制到 /etc/gost-thread/tls/caddy-root.crt 和设置证书文件权限***

```
# Caddy 根证书需要从 Caddy 数据卷导出：
cd /programs/local_keycloak
./scripts/export-caddy-ca.sh
# 或使用下面复制
docker compose cp \
  caddy:/data/caddy/pki/authorities/local/root.crt \
  /tmp/caddy-root.crt

# 然后复制到 Gateway：
sudo cp /home/zw/programs/local_keycloak/caddy-local-ca.crt /etc/gost-thread/tls/caddy-local-ca.crt

# 设置证书文件正确权限
sudo chmod 0711 /etc/gost-thread
sudo chmod 0711 /etc/gost-thread/tls
sudo chmod 0644 /etc/gost-thread/tls/caddy-local-ca.crt

# 给局域网 IP 生成服务器证书：
sudo openssl req -x509 -nodes -newkey rsa:2048 -sha256 -days 365 \
  -keyout /etc/gost-thread/tls/gateway.key \
  -out /etc/gost-thread/tls/gateway.crt \
  -subj "/CN=192.168.3.224" \
  -addext "subjectAltName=IP:192.168.3.224"

sudo chmod 600 /etc/gost-thread/tls/gateway.key
sudo chmod 644 /etc/gost-thread/tls/gateway.crt

# 测试
curl \
  --noproxy '*' \
  --cacert /etc/gost-thread/tls/caddy-root.crt \
  -v https://192.168.3.224:8080/realms/ai-platform/.well-known/openid-configuration
```

```toml
[api]
cors_origins = ["https://192.168.3.224:5173"]
cors_allow_credentials = true

[api.gateway]
enabled = true
allowed_node_hosts = ["127.0.0.1"]

[api.gateway.oidc]
ca_bundle = "/etc/gost-thread/tls/caddy-root.crt"
issuer = "https://192.168.3.224:8080/realms/ai-platform"
audience = "ai-platform-api"
jwks_url = "https://192.168.3.224:8080/realms/ai-platform/protocol/openid-connect/certs"
roles_claim = "realm_access.roles"
required_roles = ["admin", "operator", "viewer"]
authorized_party = "ai-platform-web"
scope = "openid profile email"
client_id = "ai-platform-web"
redirect_uri = "https://192.168.3.224:8766/api/v1/gateway/callback"
post_logout_redirect_uri = "https://192.168.3.224:5173/"
token_endpoint_auth_method = "none"
```

当前 Realm 的 `ai-platform-web` Client 已把 `ai-platform-api` 写入 Access Token
的 Audience。可以先用该 Audience 完成接入；正式部署建议再增加仅属于网关的
Audience，例如 `gost-thread-gateway`，并将
`api.oidc.audience` 改为该值。

`api.oidc.required_roles` 表示“任一角色匹配即可”，不会把
`admin`、`operator`、`viewer` 映射成不同的网关权限。当前网关中所有获准的
OIDC 用户具有相同节点访问权限。

## 4. 共享引导密钥

网关首次启动时会自动创建共享引导密钥。也可以预先在
`config.toml` 中设置一个不少于 32 个字符的高熵随机值。网关重启时只检查是否
为空，不会替换已有值。

共享引导密钥不通过普通日志输出，`config show` 会脱敏显示。网关和节点使用
不同的配置文件时，需要通过安全渠道把同一个引导密钥配置到节点。

原有 OIDC 用户可以继续创建一次性节点码，作为兼容入口：

```http
POST /api/v1/gateway/enrollment-codes
Origin: https://app.example.com
X-CSRF-Token: <CSRF Token>
Content-Type: application/json
```

```json
{
  "lifetime_seconds": 600
}
```

响应中的 `code` 只能使用一次。节点默认使用配置中的共享引导密钥；共享密钥
注册同一名称和 endpoint 的节点时会刷新现有记录，不产生重复节点。

## 5. 节点注册

在目标电脑的 `config.toml` 中启用 `api.node`。`api.enrollment` 中的共享密钥
与网关保持一致：

```toml
[api]
use_sudo = false

[api.enrollment]
code = "<与网关一致的共享引导密钥>"

[api.node]
enabled = true
host = "0.0.0.0"
port = 8765
ssl_certfile = "/etc/gost-thread/tls/node.crt"
ssl_keyfile = "/etc/gost-thread/tls/node.key"
gateway_url = "https://10.0.0.20:8766"
gateway_ca_bundle = "/etc/gost-thread/tls/gateway.crt"
advertised_host = "10.0.0.21"
advertised_endpoint = ""
allowed_gateway_sources = ["10.0.0.20", "10.1.0.0/24"]
```

`advertised_endpoint` 可以留空。程序会按以下顺序推导：

1. 显式 `advertised_endpoint`；
2. `advertised_host + port + scheme`；
3. 具体监听 `host + port + scheme`。

监听 `0.0.0.0` 或 `::` 时必须提供 `advertised_host` 或完整 endpoint。配置 TLS
证书时 scheme 为 HTTPS，否则为 HTTP。

远端节点默认应使用 HTTPS。Node 证书必须被 Gateway 信任。仅在受控局域网内
测试 HTTP 时，可在 Gateway 配置中设置 `allow_node_http = true`；同机回环部署
也应使用这一设置或为 Node API 配置 HTTPS。

首次部署先注册节点并启动 Node API：

```bash
sudo .venv/bin/gost-thread node up
```

矿工和 GOST 独立启动：

```bash
sudo .venv/bin/gost-thread start \
  --pool peryn \
  --miner onezerominer
```

也可以让 `node up` 同时完成注册、启动 Node API 和启动矿工：

```bash
sudo .venv/bin/gost-thread node up \
  --pool peryn \
  --miner onezerominer
```

`node up` 会依次：

1. 读取 `[api.node]`、`[api.enrollment]` 和 `node-auth.toml`；
2. 调用 `POST /api/v1/gateway/enroll` 注册或刷新本机 endpoint；
3. 原子写入 `node-auth.toml`；
4. 安装、启用并启动 `gost-thread-api.service`；
5. 检查节点 API `/health`；
6. 如果提供 `--pool` 或 `--miner`，启动 GOST client 和矿工。

`miners start` 只启动矿工栈，不再读取 API 角色或执行节点注册。共享引导密钥
允许后续 `node up` 再次刷新节点地址；节点每次仍使用网关
派生出的稳定独立签名密钥。

命令会调用：

```http
POST /api/v1/gateway/enroll
```

成功后自动原子写入权限为 `0600` 的 `node-auth.toml`：

```toml
schema_version = 1
gateway_url = "https://10.0.0.20:8766"
node_id = "<网关分配>"
signing_key = "<网关派生的节点独立签名密钥>"
```

文件默认路径由 `PathLayout.node_auth_file` 决定，通常与显式
`--config` 文件位于同一目录。重复注册会原子替换该文件，并在
`PathLayout.backups_dir` 中保留旧凭据备份。`api serve --node` 会自动加载它，
不需要读取环境变量。

节点密钥不会再次返回，也不会保存在网关数据库中。网关只保存节点 ID、所有者、
地址和状态，并使用主密钥重新派生同一节点密钥。

`node-auth.toml` 和 `config.toml` 的权限都应保持为 `0600`。

节点 API 的 systemd 服务由 `node up` 或 `api start node` 管理。也可以单独启动
FastAPI：

```bash
sudo .venv/bin/gost-thread api serve --node
```

`GOST_THREAD_MINER_DOWNLOAD_SOURCE` 支持 `gateway`、`github` 和 `auto`。
配置网关地址时默认优先使用 `gateway`，否则直接从 GitHub 下载并缓存；网关
不可用时不会回退直连 GitHub。

节点应从公网撤回，只允许网关或其所在私有网络访问。节点 API 地址默认必须为
HTTPS。

### 5.1 同机运行 Gateway 和 Node

同一个配置文件可以同时启用两个区块。推荐让 Node 只监听 loopback：

```toml
[api.enrollment]
code = "<共享引导密钥>"

[api.node]
enabled = true
host = "127.0.0.1"
port = 8765
gateway_url = "https://192.168.3.224:8766"
gateway_ca_bundle = "/etc/gost-thread/tls/gateway.crt"
advertised_endpoint = ""
allowed_gateway_sources = ["127.0.0.1"]

[api.gateway]
enabled = true
host = "0.0.0.0"
port = 8766
ssl_certfile = "/etc/gost-thread/tls/gateway.crt"
ssl_keyfile = "/etc/gost-thread/tls/gateway.key"
allowed_node_hosts = ["127.0.0.1"]
allow_node_http = true
```

Node endpoint 不需要手工填写，将自动得到
`http://127.0.0.1:8765`。回环连接不会暴露 Node API；如果使用 HTTPS，则应关闭
`allow_node_http` 并同时配置 Node 证书及其 SAN。

两个 API 进程独立管理：

```bash
sudo .venv/bin/gost-thread api start all
sudo .venv/bin/gost-thread api status
sudo .venv/bin/gost-thread api stop gateway
sudo .venv/bin/gost-thread api stop node
```

矿工仍由独立命令管理：

```bash
sudo .venv/bin/gost-thread start --pool peryn --miner onezerominer
```

## 6. 网关 API

```text
GET    /api/v1/gateway/me
GET    /api/v1/gateway/auth-config
GET    /api/v1/gateway/login
GET    /api/v1/gateway/callback
GET    /api/v1/gateway/session
POST   /api/v1/gateway/session/refresh
POST   /api/v1/gateway/logout
GET    /api/v1/gateway/nodes
GET    /api/v1/gateway/miner-statuses
GET    /api/v1/gateway/nodes/{node_id}/status
GET    /api/v1/auth/verified-ips
GET    /api/v1/gateway/miners/{miner_id}/release
GET    /api/v1/gateway/miners/{miner_id}/artifacts/{digest}
POST   /api/v1/gateway/enrollment-codes
POST   /api/v1/gateway/nodes/{node_id}/miners/start
POST   /api/v1/gateway/nodes/{node_id}/miners/stop
POST   /api/v1/gateway/nodes/{node_id}/miners/restart
DELETE /api/v1/gateway/nodes/{node_id}
*      /api/v1/gateway/nodes/{node_id}/proxy/{path}
```

网关后台会按 `status_poll_seconds` 主动签名请求每个活动节点的
`/api/v1/status`，并把结果写入网关数据库。前端一次查询所有节点的矿机状态：

```http
GET /api/v1/gateway/miner-statuses
```

也可以立即刷新一个节点：

```http
GET /api/v1/gateway/nodes/<node_id>/status
```

前端启动矿工：

```http
POST /api/v1/gateway/nodes/<node_id>/miners/start
Origin: https://app.example.com
X-CSRF-Token: <CSRF Token>
Content-Type: application/json

{"pool": "peryn", "miner": "onezerominer"}
```

网关使用数据库中保存的 endpoint 和节点签名转发命令，前端不需要也不能提供
矿机 IP。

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
- 浏览器只接收 HttpOnly Session Cookie，不接收 OIDC Token。
- 正式 Session Cookie 使用 `Secure`、HttpOnly 和经过配置的 SameSite。
- CSRF Cookie 必须可被同源前端读取，业务变更请求必须提交对应 Header。
- 跨域请求必须使用明确 Origin、`allow_credentials=true` 和
  `credentials: "include"`；不能与通配符 Origin 同时使用。
- 网关到节点生产环境必须使用 HTTPS；`ALLOW_NODE_HTTP=1` 只用于隔离开发网络。
- CORS 必须设置明确的共享前端来源，不能使用 `*`。
- OIDC Audience 必须专用于网关 API，不要复用其他应用的 Audience。
- 静态 Token 不得分发给共享前端用户。
- 主密钥、节点密钥和 OIDC 配置不得进入日志或聊天记录。
- 节点注册地址必须设置主机白名单，防止网关代理成为 SSRF 工具。
- 节点应设置 `allowed_gateway_sources`，并且同时保留 HMAC 签名验证。
- 来源白名单使用直连 peer IP；如果网关前还有反向代理或负载均衡，应把代理
  地址加入白名单，或由节点前置代理完成可信来源校验。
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
