# GOST Thread 本地 CLI

Python 本地 CLI 直接调用 `base_apis`，不依赖 HTTP 服务，也不通过 shell 拼接
命令。入口为 `gost_thread.cli:main`，同时支持：

```bash
uv run gost-thread --help
.venv/bin/gost-thread --help
uv run python -m gost_thread --help
```

项目根目录原有的 Bash 文件 `./gost-thread` 仍保留用于旧命令兼容。Python CLI
请使用 `uv run gost-thread` 或 `.venv/bin/gost-thread`。

## 1. 通用选项

以下选项可放在具体子命令后：

```text
--json                 输出 JSON 信封
--systemctl COMMAND    覆盖 systemctl 命令
--timeout SECONDS      覆盖本次操作超时
--no-sudo              系统服务操作不自动添加 sudo
```

`start`、`stop` 和 `services start|stop|restart` 会修改 systemd 状态，默认
单条命令超时为 60 秒，给首次 sudo/polkit 认证和 `daemon-reload` 留出时间。
纯状态查询仍使用较短的 5 秒超时，避免 systemd 异常时长时间阻塞。需要覆盖时
可继续传入 `--timeout SECONDS`。

`miners start` 会先查询 `pearl-miner.service` 的 `UnitFileState`，只有服务
尚未启用时才执行 `systemctl enable`，已经 enabled 的服务不会在每次启动时
重复触发 unit-file 管理认证。

无人值守场景不能依赖交互式密码输入。应只授权实际需要的 systemd 动作，而
不是开放全局免密 sudo。例如在 `/etc/sudoers.d/gost-thread` 中为指定用户
授权（用户名、`systemctl` 路径和服务集合按实际部署调整）：

```sudoers
Cmnd_Alias GOST_THREAD_SYSTEMCTL = \
    /usr/bin/systemctl start gost-server.service, \
    /usr/bin/systemctl stop gost-server.service, \
    /usr/bin/systemctl restart gost-server.service, \
    /usr/bin/systemctl start gost-client.service, \
    /usr/bin/systemctl stop gost-client.service, \
    /usr/bin/systemctl restart gost-client.service, \
    /usr/bin/systemctl enable pearl-miner.service, \
    /usr/bin/systemctl disable pearl-miner.service, \
    /usr/bin/systemctl start pearl-miner.service, \
    /usr/bin/systemctl stop pearl-miner.service, \
    /usr/bin/systemctl restart pearl-miner.service

zw ALL=(root) NOPASSWD: GOST_THREAD_SYSTEMCTL
```

编辑后使用 `visudo -cf /etc/sudoers.d/gost-thread` 校验。若启用了用户配置到
系统部署目录的自动同步，还需要单独授权对应的 `install` 命令；也可以直接在
系统部署模式下运行 CLI，避免用户/系统配置跨目录同步。使用 polkit 而非 sudo
的部署应在 polkit 规则中按 unit 和 action 做同等范围的限制。

## 配置要求

Python 运行时读取用户维护的 `config.toml`、`miners.toml`，以及由
`miners start` 动态生成的 `runtime.toml`。当前应用配置版本为 2；v1 中的
`api.role` 和混合 `[api.gateway]` 字段会在更新时自动迁移为
`[api.node]`、`[api.gateway]` 和 `[api.enrollment]`。`config.toml` 缺失时
直接报错：

```bash
.venv/bin/gost-thread config validate
.venv/bin/gost-thread config show
.venv/bin/gost-thread config migrate --config /etc/gost-thread/config.toml
```

`config show` 默认遮蔽密码、钱包、relay 地址和敏感矿工参数。

`install`、`services install`、`miners install`、`miners update` 和未显式指定
配置文件的 `api serve`/`miners start` 会检查项目的
`configs/config.toml` 和 `configs/miners.toml`。对应源文件存在时，
`config.toml` 会通过 `baseapi_config_update.update_config` 解析路径并调用
`config_update.update`，先更新项目源文件，再复制到 `PathLayout.config_file`；
`miners.toml` 随后复制到
`PathLayout.miners_catalog_file`。已有目标内容会被覆盖。
`config.toml` 的复制权限为 `0600`，`miners.toml` 的复制权限为 `0644`。
对应源文件不存在时不会执行复制。

`api serve --config /path/to/node.toml`、`node up --config ...` 和
`miners start --config ...` 使用显式文件及其所在目录，不再从项目
`configs/config.toml` 覆盖目标配置；`node-auth.toml` 默认位于该配置文件同一
目录。

`config.toml`、`miners.toml` 和 `runtime.toml` 不接受 `bin`、`binary`、
`workdir`、`ld_library_path` 或 `miners_dir`。GOST 路径由
`BaseApiInstallGost` 解析，矿工路径和工作目录由
`BaseApiInstallMiners.get_miner_path()` / `get_miner_workdir()` 根据
`PathLayout` 派生。

`runtime.toml` 是生成文件，不是用户维护的输入。它使用
`PathLayout.runtime_state_file`，位于当前选定的配置目录；仓库内运行通常为
`configs/runtime.toml`。
`active_pool` 和 `active_miner` 取自 `miners start --pool ... --miner ...`
参数；生成的 `[client]` endpoint 来自 `config.toml` 的 `[gost.client]`，
`[miner]` pool 和 argv 来自选中的 `[profiles.<pool>]` 及
`[profile_defaults]`。运行时文件、GOST 配置和 systemd unit 的路径全部来自
同一个 `PathLayout`，CLI 不接受路径参数。

当 `PathLayout.system()` 对应的 systemd unit 或配置目录已经存在时，
`install`、`start`、`profiles use`、`miners install/update` 和
`services install` 会把配置同步到 `PathLayout.system()`。项目
`configs/config.toml` 存在时，`baseapi_config_update.update_config` 先更新该
项目源文件，再通过 `config_update.update` 和 `install` 原子复制到系统
`config_file`；项目源不存在时可回退到当前用户配置目录的 `config.toml`。
`miners.toml` 和存在的 `runtime.toml` 从当前用户配置目录同步。
`config.toml` 和 `runtime.toml` 使用 `0600`，`miners.toml` 使用 `0644`；
普通用户需要时自动调用 `sudo`。所有源路径和目标路径均由 `PathLayout` 提供。

## 前台运行

direct runner 已完全由 Python 实现，不读写 env 运行状态：

```bash
.venv/bin/gost-thread run direct \
  --pool luckypool \
  --miner srbminer
```

需要安装矿工 systemd 服务时：

```bash
sudo .venv/bin/gost-thread install
```

`--json` 也可以放在子命令前：

```bash
uv run gost-thread --json status
uv run gost-thread status --json
```

JSON 成功响应：

```json
{
  "ok": true,
  "data": {}
}
```

JSON 失败响应：

```json
{
  "ok": false,
  "error": {
    "type": "UnknownProfileError",
    "message": "Unknown pool: missing"
  }
}
```

退出码：

| 退出码 | 含义 |
| --- | --- |
| `0` | 操作成功或健康检查通过 |
| `1` | 操作失败、服务未运行或配置错误 |
| `2` | 命令行参数错误 |
| `130` | 用户中断 |

## 2. 服务状态

查询 GOST server、GOST client 和矿工：

```bash
uv run gost-thread status
uv run gost-thread status --json
```

默认以采矿数据链路是否正常作为退出码：GOST client 和矿工均运行时返回 `0`，
否则返回 `1`。

只查询指定 systemd unit：

```bash
uv run gost-thread status \
  --service gost-client.service \
  --service pearl-miner.service
```

## 3. Profiles

列出 profile：

```bash
uv run gost-thread profiles list
uv run gost-thread --json profiles list
```

查看单个 profile：

```bash
uv run gost-thread profiles show luckypool
uv run gost-thread profiles show kryptex --json
```

校验 profile 元数据：

```bash
uv run gost-thread profiles validate
uv run gost-thread profiles validate --json
```

当前校验范围是 pool 主机、端口范围、默认矿工和 supported miners 列表，不会
修改配置文件，也不会启动矿工。

应用 profile：

```bash
uv run gost-thread profiles use luckypool
uv run gost-thread profiles use luckypool --miner srbminer
uv run gost-thread profiles use luckypool --miner srbminer --no-restart
uv run gost-thread profiles use luckypool --no-restart --json
```

传递额外的矿工参数：

```bash
uv run gost-thread profiles use luckypool \
  --miner srbminer \
  --miner-arg=--no-tui \
  --miner-arg='space ; $(literal)' \
  --no-restart
```

`--miner-arg` 只作为一个字面 argv 元素传递，不执行 shell。CLI 的 JSON 输出不
包含完整 miner argv，只返回 `miner_args_count`，避免钱包、密码等敏感值出现在
自动化日志中。

`profiles` 的别名是 `profile`；`use` 的别名是 `switch` 和 `apply`。

## 4. Miners

查看所有已注册矿工：

```bash
uv run gost-thread miners status
uv run gost-thread miners status --json
```

查看指定矿工：

```bash
uv run gost-thread miners status srbminer wildrig
```

默认安装位置来自 `PathLayout`。普通用户运行使用用户数据目录；`sudo` 运行使用
`/var/lib/gost-thread/miners`。

安装缺失矿工：

```bash
# 安装 pearl-miner.service systemctl 执行文件
uv run gost-thread miners install --install-service 

# 安装全部缺失矿工
uv run gost-thread miners install

# 安装指定矿工
uv run gost-thread miners install srbminer onezerominer

# 安装缺失矿工，并更新已经安装的 GitHub 矿工
uv run gost-thread miners install --all --update

# root 用户安装缺失矿工 (推荐使用root用户升级)
sudo .venv/bin/gost-thread install --all --update
```

显式更新：

```bash
uv run gost-thread miners update --all
uv run gost-thread miners update wildrig onezerominer
```

系统范围部署直接使用 `sudo`，不再需要 scope 参数：

```bash
sudo .venv/bin/gost-thread install
```

启动矿工前先准备 GOST client：

```bash
uv run gost-thread start
uv run gost-thread start --pool peryn --miner onezerominer --timeout 60
uv run gost-thread start \
  --pool peryn \
  --miner onezerominer \
  --miner-arg=--no-tui
```

Node API 注册和启动与矿工启动相互独立。节点配置示例：

```toml
[api.enrollment]
code = "<共享引导密钥>"

[api.node]
enabled = true
host = "127.0.0.1"
port = 8765
gateway_url = "https://10.0.0.20:8766"
gateway_ca_bundle = "/etc/gost-thread/tls/gateway.crt"
advertised_endpoint = ""
allowed_gateway_sources = ["10.0.0.20"]
```

`advertised_endpoint` 留空时会从 `host`、`port` 和 TLS 配置自动推导；监听
`0.0.0.0` 或 `::` 时需额外设置 `advertised_host`。
同机 Gateway 使用回环 HTTP 时需要设置
`api.gateway.allow_node_http = true` 和
`api.gateway.allowed_node_hosts = ["127.0.0.1"]`。

注册并启动 Node API：

```bash
sudo .venv/bin/gost-thread node up
```

`node up` 也可以直接附加矿池和矿工参数：

```bash
sudo .venv/bin/gost-thread node up \
  --pool peryn \
  --miner onezerominer
```

`miners start` 或顶层 `start` 只管理 GOST client 和矿工，不读取 API 角色，
也不会触发节点注册。

停止并禁用矿工服务：

```bash
uv run gost-thread miners stop
```

`miners` 的别名是 `miner`。

## 5. GOST services

`services install` 只安装项目配置和 systemd unit，不会下载或安装 GOST 主程序
`gost_bin`。GOST 是外部前置依赖，默认查找 `/usr/local/bin/gost`；如果它不存在
或不可执行，命令会在写入系统目录前报错：

```text
gost is not installed or is not executable at /usr/local/bin/gost.
```

首次部署时，先使用 GOST 官方安装脚本安装到系统路径：

```bash
curl -fsSL https://github.com/go-gost/gost/raw/master/install.sh \
  | sudo bash -s -- \
      --install \
      --prefix /usr/local
```

不要把上述命令写成 `sudo bash <(curl ...)`。`sudo` 可能关闭进程替换生成的
`/dev/fd/*` 文件描述符，导致 bash 报错 `No such file or directory`。

确认 GOST 已安装且可以执行：

```bash
/usr/local/bin/gost -V
```

然后安装 GOST 配置和 systemd unit：

```bash
sudo "$PWD/.venv/bin/gost-thread" services install --role client
sudo "$PWD/.venv/bin/gost-thread" services install --role server
sudo "$PWD/.venv/bin/gost-thread" services install --role both
```

直接调用 `.venv/bin/gost-thread` 可以避免 `sudo` 的 `secure_path` 找不到用户目录
中的 `uv`。`services install` 会启用对应服务，但不会立即启动服务；需要现在启动时
执行：

```bash
sudo systemctl restart gost-client
```

只安装配置，不安装 systemd：

```bash
sudo .venv/bin/gost-thread install --role client --no-systemd
```

查看 GOST server/client 状态：

```bash
uv run gost-thread services status
```

启动、停止或重启：

```bash
uv run gost-thread services start
uv run gost-thread services stop
uv run gost-thread services restart
uv run gost-thread services start gost-server
uv run gost-thread services start all --no-sudo
```

未指定服务时默认操作 `gost-client.service`。`all` 表示同时操作
`gost-server.service` 和 `gost-client.service`。

`services` 的别名是 `service`。

## 6. HTTP API

启动本地 HTTP API：

先在 `config.toml` 中配置监听参数和鉴权信息：

```toml
[api]
host = "127.0.0.1"
port = 8765
log_level = "info"
access_log = true
use_sudo = false
api_token = "dev-token"
```

然后启动：

```bash
sudo .venv/bin/gost-thread api serve --standalone
sudo .venv/bin/gost-thread api serve --gateway
sudo .venv/bin/gost-thread api serve --standalone
```

`--host`、`--port`、`--log-level` 和访问日志选项仍可用于临时覆盖
`config.toml`。`--config` 可以显式选择配置文件和对应配置目录。

Node 和 Gateway 可以作为两个 systemd 服务独立启停：

```bash
sudo .venv/bin/gost-thread api start node
sudo .venv/bin/gost-thread api start gateway
sudo .venv/bin/gost-thread api start all
sudo .venv/bin/gost-thread api status
sudo .venv/bin/gost-thread api stop gateway
```

Swagger UI 位于 `http://127.0.0.1:8765/docs`。完整接口和安全说明见
[HTTP_API.md](HTTP_API.md)。

## 7. 开发与部署路径

`install`、`start` 和 `services install` 都通过 `PathLayout` 解析配置目录。
普通用户进程使用 user 路径；root 进程使用 system 路径。systemd unit 不再接收
任何路径参数：

```bash
sudo .venv/bin/gost-thread profiles list
sudo .venv/bin/gost-thread start --pool luckypool --miner srbminer
```

需要覆盖 `systemctl` 命令时仍可使用 `--systemctl`，它不是路径参数。系统服务
安装和运行通常需要 root 权限。

## 8. 当前兼容范围

本次实现聚焦可直接映射到 `base_apis` 的操作：

- 状态查询
- profile 列表、查看、元数据校验和应用
- 矿工状态、安装、更新、启动和停止
- GOST 配置安装以及服务启动、停止、重启

旧 Bash 中的 profile `add`、`update`、`remove` 等编辑能力尚未迁移到
Python CLI，仍可通过根目录 `./gost-thread` 使用。迁移时应在应用层增加显式
profile 编辑 API，而不是在 CLI 内直接改写 `.env` 文件。
