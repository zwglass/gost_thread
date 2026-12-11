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
--config-dir PATH      覆盖 config.toml、miners.toml 和 runtime.toml 所在目录
                       （api serve 除外）
--project-dir PATH     覆盖包含 configs/、systemd/ 的项目目录
--systemctl COMMAND    覆盖 systemctl 命令
--timeout SECONDS      覆盖本次操作超时
--no-sudo              系统服务操作不自动添加 sudo
```

## 配置要求

Python 运行时读取用户维护的 `config.toml`、`miners.toml`，以及由
`miners start` 动态生成的 `runtime.toml`。`config.toml` 缺失时直接报错，
不会读取其它旧格式配置文件：

```bash
.venv/bin/gost-thread config validate
.venv/bin/gost-thread config show
```

`config show` 默认遮蔽密码、钱包、relay 地址和敏感矿工参数。

`miners start` 会检查项目的 `configs/config.toml` 和 `configs/miners.toml`。
对应源文件存在时，命令会先将它们强制复制到 `PathLayout.config_file` 和
`PathLayout.miners_catalog_file`，再使用目标目录启动；已有目标内容会被覆盖。
`config.toml` 的复制权限为 `0600`，`miners.toml` 的复制权限为 `0644`。
对应源文件不存在时不会执行复制。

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
`[profile_defaults]`。运行时文件、GOST 配置和 systemd unit 中的
`--config-dir` 都来自同一个 `PathLayout`。不传 `--config-dir` 时默认使用
用户配置目录；需要系统范围路径时统一传入 `--scope system`。

## 前台运行

direct runner 已完全由 Python 实现，不读写 env 运行状态：

```bash
.venv/bin/gost-thread run direct \
  --pool luckypool \
  --miner srbminer
```

需要安装矿工 systemd 服务时：

```bash
sudo .venv/bin/gost-thread miners install --all --install-service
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

默认安装位置来自 `PathLayout`。开发和测试可显式指定目录：

```bash
uv run gost-thread miners status \
  --miners-dir "$PWD/test-miners" \
  --json
```

安装缺失矿工：

```bash
# 安装全部缺失矿工
uv run gost-thread miners install

# 安装指定矿工
uv run gost-thread miners install srbminer onezerominer

# 安装缺失矿工，并更新已经安装的 GitHub 矿工
uv run gost-thread miners install --all --update
```

显式更新：

```bash
uv run gost-thread miners update --all
uv run gost-thread miners update wildrig onezerominer
```

部署环境可选择 system scope：

```bash
sudo uv run gost-thread miners install \
  --scope system \
  --miners-dir /var/lib/gost-thread/miners \
  --all
```

启动矿工前先准备 GOST client：

```bash
uv run gost-thread miners start
uv run gost-thread miners start --pool peryn --miner onezerominer
uv run gost-thread miners start \
  --pool peryn \
  --miner onezerominer \
  --miner-arg=--no-tui
```

当 `config.toml` 使用 `api.role = "node"` 时，`miners start` 还会从配置读取：

```toml
[api.gateway]
url = "https://10.0.0.20:8766"
enrollment_code = "<共享引导密钥>"
advertised_endpoint = "https://10.0.0.21:8765"
allowed_gateway_sources = ["10.0.0.20"]
```

它会先用共享引导密钥注册或刷新本机 endpoint，写入 `node-auth.toml`，然后
安装、启动并检查 `gost-thread-api.service`，最后启动 GOST client 和矿工。
共享引导密钥和 endpoint 不从命令行参数读取。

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
uv run gost-thread services install \
  --role client \
  --config-dir "$PWD/test-config" \
  --no-systemd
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
role = "standalone"
use_sudo = false
api_token = "dev-token"
```

然后启动：

```bash
GOST_THREAD_CONFIG_DIR="$PWD/configs" \
uv run gost-thread api serve \
  --project-dir "$PWD"
```

`--host`、`--port`、`--log-level` 和访问日志选项仍可用于临时覆盖
`config.toml`。`api serve` 的配置路径由 `PathLayout` 解析，不接受
`--config-dir` 或 `--config-file`。

Swagger UI 位于 `http://127.0.0.1:8765/docs`。完整接口和安全说明见
[HTTP_API.md](HTTP_API.md)。

## 7. 开发与部署路径

`miners install --install-service`、`miners start` 和 `services install`
都通过 `PathLayout` 解析配置目录。默认使用用户配置目录；统一传入
`--scope system` 时使用系统配置目录。静态配置、`runtime.toml` 和生成的
systemd service 因此不需要手工输入 `--config-dir` 也能保持一致。环境变量
或命令行选项只用于自定义路径：

```bash
uv run gost-thread profiles list

GOST_THREAD_SCOPE=system sudo -E .venv/bin/gost-thread profiles use luckypool \
  --miner srbminer
```

也可以使用兼容环境变量：

```bash
export GOST_THREAD_CONFIG_DIR=/etc/gost-thread
export GOST_THREAD_PROJECT_DIR=/opt/gost_thread
export GOST_THREAD_SYSTEMCTL=/usr/bin/systemctl
```

`services install` 的配置目录来自 `PathLayout`；不传 `--scope` 时默认为
用户配置目录。systemd unit 仍默认写入 `/etc/systemd/system`，因此通常是
需要 root 的操作。

## 8. 当前兼容范围

本次实现聚焦可直接映射到 `base_apis` 的操作：

- 状态查询
- profile 列表、查看、元数据校验和应用
- 矿工状态、安装、更新、启动和停止
- GOST 配置安装以及服务启动、停止、重启

旧 Bash 中的 profile `add`、`update`、`remove` 等编辑能力尚未迁移到
Python CLI，仍可通过根目录 `./gost-thread` 使用。迁移时应在应用层增加显式
profile 编辑 API，而不是在 CLI 内直接改写 `.env` 文件。
