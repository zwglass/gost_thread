# GOST Thread Base APIs

`src/gost_thread/base_apis/` 提供不依赖 Bash 入口的业务 API。它们供
Python CLI、HTTP API、后台任务和测试直接调用，并保持现有脚本的服务名、
环境变量和配置格式兼容。

HTTP 传输层使用说明见项目根目录的 `HTTP_API.md`。

## 1. 设计约定

- 所有 systemd、重定向和外部程序调用都使用 argv 列表，不经过 shell。
- 需要返回值判断成败的操作优先返回结果对象；配置或参数错误使用异常。
- 结果对象提供 `succeeded` 和 `to_dict()`，其中 `to_dict()` 可直接交给
  `json.dumps()`。
- 类 API 支持依赖注入，便于测试或嵌入其他执行框架；模块级函数是常用场景的
  快捷入口。
- 路径通过参数显式传入。矿工安装器使用统一的 `PathLayout`，不要在业务代码
  中重新拼接应用数据目录。

当前公开模块：

| 模块 | 职责 | 常用入口 |
| --- | --- | --- |
| `baseapi_status` | 查询系统服务状态 | `get_mining_status`、`BaseApiStatus` |
| `baseapi_install_gost` | 安装 GOST 配置与 systemd unit | `install_gost`、`BaseApiInstallGost` |
| `baseapi_install_miners` | 下载、安装、更新和定位矿工 | `install_miner(s)`、`BaseApiInstallMiners` |
| `baseapi_switch_profile` | 验证并切换 pool/miner profile | `switch_profile`、`BaseApiSwitchProfile` |
| `baseapi_start_miners` | 准备 GOST client 后启动矿工 | `start_miner(s)`、`BaseApiStartMiners` |
| `baseapi_stop_miners` | 停止并禁用矿工服务 | `stop_miner(s)`、`BaseApiStopMiners` |
| `baseapi_restart_miners` | 准备 GOST client 后重启矿工 | `restart_miner(s)`、`BaseApiRestartMiners` |
| `baseapi_manage_services` | 启停 GOST systemd 服务 | `manage_service`、`BaseApiManageServices` |
| `baseapi_diagnostics` | 查询 GPU 和矿工 journal 命令输出 | `get_nvidia_smi_result`、`get_miner_journal_result` |
| `baseapi_service_control` | start/stop 共用的 systemd 控制层 | `BaseApiMinerServiceControl` |

## 2. 安装和运行

在项目根目录同步环境：

```bash
uv sync --locked
uv run python -c "import gost_thread; print('ok')"
```

统一本地 CLI 入口：

```bash
uv run gost-thread --help
uv run gost-thread status --json
uv run gost-thread profiles list
uv run gost-thread miners status
uv run gost-thread services status
```

完整参数和退出码见项目根目录的 `LOCAL_CLI.md`。

状态查询和 profile 切换模块仍保留独立模块入口，便于诊断：

```bash
uv run python -m gost_thread.base_apis.baseapi_status
uv run python -m gost_thread.base_apis.baseapi_status --json
uv run python -m gost_thread.base_apis.baseapi_switch_profile \
  --pool alphapool \
  --miner alpha-miner
```

`baseapi_status` 在 `mining_running` 为真时退出码为 `0`，否则为 `1`，
适合健康检查。

## 3. 查询状态

### 3.1 查询全部服务

```python
from gost_thread.base_apis.baseapi_status import get_mining_status

status = get_mining_status()

print(status.mining_running)
print(status.gost_client_running)
print(status.gost_server_running)
print(status.miner_running)

if status.miner is not None:
    print(status.miner.active_state, status.miner.main_pid)
```

`mining_running` 表示矿工和本地 GOST client 都在运行。仅服务端部署时，
`gost_server_running` 可以单独用于健康检查。`all_services_running`
要求本次查询中的所有 unit 都在运行。

结构化输出：

```python
payload = status.to_dict()
```

`payload` 包含：

```text
queried_at
mining_running
miner_running
gost_client_running
gost_server_running
all_services_running
services[]
```

每个 service 包含 `load_state`、`active_state`、`sub_state`、
`unit_file_state`、`main_pid`、退出码、时间和 `query_error`。

### 3.2 查询单个服务

```python
from gost_thread.base_apis.baseapi_status import (
    MINER_SERVICE,
    query_service_status,
)

service = query_service_status(MINER_SERVICE)
if service.query_error:
    print(f"query failed: {service.query_error}")
```

`query_service_status()` 不自动使用 sudo。systemctl 缺失、权限不足或超时会
记录到 `query_error`，而不是让查询本身抛异常。非法服务名和非法超时仍是
`ValueError`。

可指定自定义 systemctl 和超时：

```python
status = get_mining_status(
    systemctl_command=("/usr/bin/systemctl",),
    timeout=3.0,
)
```

### 3.3 对象接口

```python
from gost_thread.base_apis.baseapi_status import (
    BaseApiStatus,
    GOST_CLIENT_SERVICE,
    MINER_SERVICE,
)

api = BaseApiStatus(service_names=(GOST_CLIENT_SERVICE, MINER_SERVICE))
status = api.get_status()
payload = api.get_status_dict()
```

## 4. 安装 GOST

`BaseApiInstallGost` 从 `PATH` 或显式 API 参数解析 GOST 可执行文件，只安装
`config.toml`、`miners.toml` 和 TOML-based systemd unit，并保留已有配置。

### 4.1 标准部署

默认读取 `/etc/gost-thread`，写入 `/etc/systemd/system`，通常需要 root：

```python
from gost_thread.base_apis.baseapi_install_gost import install_gost

result = install_gost(role="client")
print(result.status)                 # installed 或 config-only
print(result.enabled_services)
print(result.preserved_config_files)
```

`role` 支持：

| 值 | 启用的服务 |
| --- | --- |
| `server` | `gost-server.service` |
| `client` | `gost-client.service` |
| `both` | 两个 GOST 服务 |

只安装配置、不安装 systemd：

```python
result = install_gost(role="both", no_systemd=True)
```

如果 `systemctl` 不可用，API 自动降级为 `config-only`，并在
`result.warning` 中说明原因。

### 4.2 显式路径

开发或测试时建议传入全部相关路径：

```python
from pathlib import Path
from gost_thread.base_apis.baseapi_install_gost import BaseApiInstallGost

installer = BaseApiInstallGost(
    config_dir=Path("./test-config"),
    project_dir=Path("."),
    template_dir=Path("./configs"),
    systemd_dir=Path("./test-systemd"),
    systemd_template_dir=Path("./systemd"),
    role="client",
    require_root=False,
)
result = installer.install()
```

名称和入口：

```python
installer.effective_config_file("config.toml")
installer.effective_config_file("miners.toml")
installer.get_gost_bin_path()
installer.get_gost_bin_path_info()
installer.check_gost_installed()
installer.install_config_files()
```

`effective_config_file()` 只接受 `config.toml` 和 `miners.toml`，优先使用
已安装配置，缺失时回退到项目模板。
`install_config_files()` 返回以下两个元组：

```python
installed_files, preserved_files = installer.install_config_files()
```

已有配置不会被覆盖。

### 4.3 GOST 路径检查

不需要构造安装器时可直接调用：

```python
from gost_thread.base_apis.baseapi_install_gost import (
    get_gost_bin_path,
    get_gost_bin_path_info,
)

path = get_gost_bin_path(config_dir="./config", require_executable=False)
info = get_gost_bin_path_info(config_dir="./config")
```

常见异常：

| 异常 | 含义 |
| --- | --- |
| `GostConfigError` | 配置缺失或内容无效 |
| `GostBinConfigError` | `GOST_BIN` 缺失、不一致或不是绝对路径 |
| `GostBinNotExecutableError` | 配置的 gost 不存在或不可执行 |
| `GostPermissionError` | 非 root 写入系统默认目录 |
| `GostSystemdError` | unit 安装或 systemctl 操作失败 |

## 5. 安装和更新矿工

Python 安装器默认把矿工放在用户数据目录：

```text
PathLayout(scope="user").data_dir/miners/<miner-id>/<binary>
```

在 Linux 上通常位于：

```text
~/.local/share/gost-thread/miners/<miner-id>/<binary>
```

部署时若要复用其他数据目录，应显式构造 `PathLayout`，不要改写脚本内部
路径常量。

### 5.1 常用调用

```python
from gost_thread.base_utils.paths import PathLayout
from gost_thread.base_apis.baseapi_install_miners import (
    BaseApiInstallMiners,
)

layout = PathLayout.from_environment(scope="user")
installer = BaseApiInstallMiners(layout=layout)

installed = installer.install_miner("srbminer")
updated = installer.install_miner("srbminer", update=True)
```

批量安装不会因为单个矿工失败而中断：

```python
results = installer.install_miners(
    ("srbminer", "wildrig", "peakminer"),
    update=True,
)
for result in results:
    print(result.miner_id, result.status, result.error)
```

模块级快捷入口：

```python
from gost_thread.base_apis.baseapi_install_miners import (
    install_miner,
    install_miners,
)

result = install_miner("alpha-miner", layout=layout)
results = install_miners(
    ("srbminer", "wildrig"),
    layout=layout,
    update=True,
)
```

### 5.2 安装状态

| 状态 | 含义 |
| --- | --- |
| `installed` | 首次安装成功 |
| `updated` | 已安装矿工升级成功 |
| `unchanged` | 已安装且无需更新 |
| `manual` | 矿工需手工管理，API 未自动下载 |
| `failed` | 批量调用中单项失败 |

`install_miner()` 失败时直接抛出 `MinerInstallError` 的子类；
`install_miners()` 会把异常收集成状态为 `failed` 的结果。

当前注册的矿工：

```text
lpminer
alpha-miner
wildrig
pearlfortune
peakminer
srbminer
krig-miner
onezerominer
mhminer
```

`lpminer` 是手工管理项；`alpha-miner` 使用固定 URL；GitHub 矿工使用
latest Release，选择唯一匹配的 Linux asset，并在发布方提供 digest 时验证
SHA-256。

### 5.3 查询矿工路径

```python
from gost_thread.base_apis.baseapi_install_miners import (
    get_miner_path,
    get_miner_path_info,
)

path = get_miner_path("srbminer", layout=layout)
info = get_miner_path_info("srbminer", layout=layout)
```

安装前检查预期路径：

```python
path = installer.get_miner_path("srbminer", require_installed=False)
```

`get_miner_path_info()` 返回 `miner_id`、`path`、`workdir`、
`binary_name`、`exists`、`executable`、`version` 和 `asset_name`。

GitHub API token 可通过构造参数传入；未显式传入时读取 `GITHUB_TOKEN`：

```python
installer = BaseApiInstallMiners(
    layout=layout,
    github_token="...",
    timeout=30.0,
    retries=3,
)
```

身份验证网关中的节点应从网关复制 GitHub 制品：

```python
installer = BaseApiInstallMiners(
    layout=layout,
    download_source="gateway",
    gateway_url="https://10.0.0.20:8766",
    node_id="<node-id>",
    node_signing_key="<node-signing-key>",
)
result = installer.install_miner("srbminer", update=True)
```

这些参数也可通过 `GOST_THREAD_GATEWAY_URL`、`GOST_THREAD_NODE_ID`、
`GOST_THREAD_NODE_SIGNING_KEY` 和 `GOST_THREAD_MINER_DOWNLOAD_SOURCE`
提供。网关下载模式不会在失败时回退到 GitHub。

常见异常：

| 异常 | 含义 |
| --- | --- |
| `UnknownMinerError` | 矿工 ID 未注册 |
| `MinerNotInstalledError` | 要求的可执行文件不存在 |
| `MinerDownloadError` | Release 或 asset 下载失败 |
| `MinerAssetError` | 未找到或无法选择唯一 asset |
| `MinerDigestError` | SHA-256 校验失败 |
| `MinerArchiveError` | 压缩包无效或缺少目标文件 |

## 6. 切换 Profile

`BaseApiSwitchProfile` 读取用户可编辑的全局字段和 pool 目标地址；
默认矿工、支持组合、矿工专用端点和 argv 由 `baseapi_profiles.py`
统一提供。切换操作只原子更新生成的 `runtime.toml`。

### 6.1 切换并应用

```python
from gost_thread.base_apis.baseapi_switch_profile import switch_profile

result = switch_profile(
    "alphapool",
    miner="alpha-miner",
    miner_args=("--no-tui",),
)

print(result.pool, result.miner)
print(result.target_host, result.target_port)
print(result.miner_bin)
print(result.miner_args)
```

部署环境默认使用 `/etc/gost-thread`，非 root 切换会被拒绝。建议显式传入
配置和项目目录：

```python
from gost_thread.base_apis.baseapi_switch_profile import BaseApiSwitchProfile

api = BaseApiSwitchProfile(
    config_dir="./test-config",
    project_dir=".",
    restart_services=False,
    manage_krig_redirect=False,
    require_root=False,
)
result = api.switch(
    "alphapool",
    miner="alpha-miner",
    miner_args=("--worker", "rig-01"),
)
```

`miner` 省略时使用该 pool 的默认矿工。额外 `miner_args` 作为独立 argv
元素追加，不会被 shell 解释。

### 6.2 服务重启和 KRig

默认行为与旧脚本一致：

- `restart_services` 默认读取 `GOST_THREAD_RESTART_SERVICES`，缺省为开启。
- 使用 `/etc/gost-thread` 时，KRig 重定向默认由 API 管理。
- 非标准配置目录默认不修改主机级 KRig 重定向。

嵌入启动流程或测试时，应显式设置这两个开关：

```python
api = BaseApiSwitchProfile(
    config_dir=config_dir,
    restart_services=False,
    manage_krig_redirect=False,
)
```

返回对象的主要字段：

```text
pool, miner
target_host, target_port, local_forward
miner_bin, miner_workdir, miner_args
client_config_file, miner_config_file
restored_profile_values
krig_redirect_action
services_restarted
restored_config_files
```

切换失败属于配置或运行环境错误，使用异常报告：

| 异常 | 含义 |
| --- | --- |
| `ProfileConfigError` | profile、miner 或 client 配置无效 |
| `UnknownProfileError` | pool、miner 或组合不存在/不受支持 |
| `ProfilePermissionError` | 非 root 修改系统配置 |
| `ProfileCommandError` | 关联 systemctl 或 KRig 命令失败 |

## 7. 启动矿工

`start_miner()` 会先确认 GOST client 可用及其本地 `MINER_POOL` 可连接，
查询 `pearl-miner.service` 的 `UnitFileState`，仅在尚未启用时执行
`systemctl enable`，最后启动服务。它不会在每次启动时重复执行 `enable`。

启动、停止、重启和通用服务动作的函数默认使用 60 秒的单命令超时，为交互式
sudo/polkit 认证和 `daemon-reload` 留出时间；纯状态查询仍默认使用 5 秒。

### 7.1 启动当前 profile

```python
from gost_thread.base_apis.baseapi_start_miners import start_miner

result = start_miner()
print(result.status)
print(result.succeeded)
print(result.message, result.error)
```

### 7.2 切换后启动

提供 `pool` 时先切换 profile，再重启 client：

```python
result = start_miner(
    pool="alphapool",
    miner="alpha-miner",
    miner_args=("--no-tui",),
)
```

如果 client 未运行或本地矿池端口未就绪，API 会重启 client 并在
`client_ready_attempts` 次探测内等待。只有随后 health check 通过才启动
矿工服务。

开发环境可关闭 sudo 并缩短等待：

```python
result = start_miner(
    use_sudo=False,
    runtime_file="./test-config/runtime.toml",
    config_dir="./test-config",
    client_ready_attempts=3,
    client_ready_delay=0.2,
    tcp_probe_timeout=0.5,
)
```

状态值：

| 状态 | 含义 |
| --- | --- |
| `started` | 服务启动且状态查询确认为 running |
| `not-installed` | `pearl-miner.service` 未安装 |
| `failed` | profile、client 准备或启动流程失败 |

`MinerStartStatus.ALREADY_RUNNING` 已保留在枚举中，但当前
`start_miner()` 启动成功统一返回 `started`。

`start_miners()` 返回单元素元组，便于和批量安装 API 保持一致的调用形状。

## 8. 停止矿工

```python
from gost_thread.base_apis.baseapi_stop_miners import stop_miner

result = stop_miner()
print(result.status)
print(result.miner_enabled)
```

指定开发环境：

```python
result = stop_miner(
    use_sudo=False,
    runtime_file="./test-config/runtime.toml",
)
```

状态值：

| 状态 | 含义 |
| --- | --- |
| `stopped` | stop 和 disable 成功，最终状态不是 running |
| `not-installed` | 服务不存在 |
| `failed` | stop、disable 或最终状态验证失败 |

即使 `systemctl stop` 返回成功，API 仍会查询最终服务状态；服务仍运行时结果
为 `failed`。

### 8.1 重启矿工

```python
from gost_thread.base_apis.baseapi_restart_miners import restart_miner

result = restart_miner()
print(result.status)
print(result.succeeded)
print(result.message, result.error)
```

重启前会检查 GOST client 及其本地矿池端口。client 未就绪时会先重启 client，
随后执行 `systemctl restart pearl-miner.service`。服务原本是否开机自启保持
不变，API 不会额外执行 `enable`。

可以同时切换 profile：

```python
result = restart_miner(
    pool="luckypool",
    miner="srbminer",
    miner_args=("--no-tui",),
)
```

开发环境示例：

```python
result = restart_miner(
    use_sudo=False,
    runtime_file="./test-config/runtime.toml",
    config_dir="./test-config",
    client_ready_attempts=3,
    client_ready_delay=0.2,
    tcp_probe_timeout=0.5,
)
```

状态值：

| 状态 | 含义 |
| --- | --- |
| `restarted` | restart 命令成功，最终状态查询确认为 running |
| `not-installed` | `pearl-miner.service` 未安装 |
| `failed` | profile、client 准备、restart 命令或最终状态验证失败 |

`restart_miners()` 返回单元素元组，调用形状与 start/stop 批量 API 一致。

## 9. 共用服务控制层

需要单独检查 client readiness 或复用 systemd 调用时，可使用：

```python
from gost_thread.base_apis.baseapi_service_control import (
    BaseApiMinerServiceControl,
)

control = BaseApiMinerServiceControl(
    use_sudo=False,
    runtime_file="./test-config/runtime.toml",
)

installed = control.service_exists("gost-client.service")
ready, error = control.client_is_ready()
```

重要方法：

| 方法 | 行为 |
| --- | --- |
| `run_command(argv, env=None)` | 执行命令并转换为 `CommandResult` |
| `run_systemctl(*args)` | 附加 sudo/systemctl 前缀 |
| `service_exists(name)` | 使用 `systemctl cat` 检查 unit |
| `get_service_status(name)` | 查询结构化 `ServiceStatus` |
| `restart_client()` | 返回 stop/start 两个 `CommandResult` |
| `client_is_ready()` | 检查 client active 和 MINER_POOL TCP 可达性 |

`CommandResult` 将常见执行错误归一为退出码：

| 退出码 | 含义 |
| --- | --- |
| `124` | 命令超时 |
| `125` | 其他启动错误 |
| `126` | 权限不足 |
| `127` | 命令不存在 |

## 10. 推荐调用顺序

客户端部署：

```python
from pathlib import Path

from gost_thread.base_apis.baseapi_install_gost import install_gost
from gost_thread.base_apis.baseapi_install_miners import install_miner
from gost_thread.base_apis.baseapi_switch_profile import switch_profile
from gost_thread.base_apis.baseapi_start_miners import start_miner
from gost_thread.base_apis.baseapi_status import get_mining_status
from gost_thread.base_utils.paths import PathLayout

# 1. 安装 GOST 配置和服务。
install_gost(role="client")

# 2. 安装 Python 管理的矿工。
layout = PathLayout.from_environment(scope="user")
install_miner("srbminer", layout=layout)

# 3. 应用 profile。
switch_profile("luckypool", miner="srbminer")

# 4. 准备 client 并启动矿工。
result = start_miner()
if not result.succeeded:
    raise RuntimeError(result.error or result.message)

# 5. 验证数据路径。
status = get_mining_status()
if not status.mining_running:
    raise RuntimeError("mining services are not running")
```

注意：`switch_profile()` 默认可能重启服务；如果由调用方统一编排重启，应传入
`restart_services=False`。`start_miner()` 自己负责 client readiness 和 miner
启动。

## 11. JSON 和错误处理

所有主要结果对象都可序列化：

```python
import json

payload = result.to_dict()
text = json.dumps(payload, ensure_ascii=False, indent=2)
```

推荐按模块区分错误策略：

```python
from gost_thread.base_apis.baseapi_install_miners import (
    MinerInstallError,
)
from gost_thread.base_apis.baseapi_switch_profile import (
    ProfileSwitchError,
)

try:
    install_miner("srbminer", layout=layout)
    switch_profile("luckypool", miner="srbminer")
except (MinerInstallError, ProfileSwitchError) as exc:
    print(f"operation failed: {exc}")
```

不要把 `to_dict()` 当作成功判断。应使用 `succeeded`、具体 `status`，或在
抛异常型 API 中处理异常。

## 12. 测试注入

类 API 可替换外部边界，测试不应真的操作 systemd、网络或 `/etc`：

| 依赖 | 用途 |
| --- | --- |
| `command_runner` | 替换 subprocess 命令执行 |
| `status_provider` | 替换服务状态查询 |
| `tcp_probe` | 替换 client readiness 端口探测 |
| `sleep` | 消除 readiness 重试等待 |
| `systemctl_available` | 模拟 systemd 不可用 |
| `opener` | 模拟 GitHub/asset HTTP 响应 |
| `profile_switcher` | 模拟 start API 内的 profile 切换 |
| `environ` | 隔离环境变量 |
| `PathLayout` | 将矿工安装限制在临时目录 |

`command_runner` 的协议为：

```python
def runner(
    arguments: Sequence[str],
    *,
    timeout: float,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    ...
```

状态 provider 的协议为：

```python
def provider(service_name: str) -> ServiceStatus:
    ...
```

矿工安装器的 `opener` 接收 `urllib.request.Request` 和 `timeout`，返回带
context manager 的二进制响应对象。

运行相关测试：

```bash
uv run pytest -q tests/test_baseapi_*.py
```

如果 uv 缓存目录不可写，可临时指定：

```bash
UV_CACHE_DIR=/tmp/gost-thread-uv-cache uv run pytest -q \
  tests/test_baseapi_*.py
```

## 13. 环境变量

常用兼容变量：

| 变量 | 使用模块 | 默认/说明 |
| --- | --- | --- |
| `GOST_THREAD_CONFIG_DIR` | GOST、profile、start/stop | `/etc/gost-thread` |
| `GOST_THREAD_SYSTEMD_DIR` | GOST 安装 | `/etc/systemd/system` |
| `GOST_THREAD_PROJECT_DIR` | GOST、profile | 自动查找项目根目录 |
| `GOST_THREAD_SYSTEMCTL` | 全部服务模块 | `systemctl` |
| `GOST_THREAD_USE_SUDO` | start/stop | 缺省按 `1` 处理 |
| `GOST_THREAD_RESTART_SERVICES` | profile switch | 缺省按 `1` 处理 |
| `GOST_THREAD_MANAGE_KRIG_REDIRECT` | profile switch | 系统配置目录默认开启 |
| `GOST_THREAD_KRIG_REDIRECT_SCRIPT` | profile switch | 项目脚本路径 |
| `GOST_THREAD_DATA_DIR` | `PathLayout` | platformdirs 用户数据目录 |
| `GOST_THREAD_MINERS_DIR` | `PathLayout` | 优先于 `PEARL_MINERS_DIR` |
| `GOST_THREAD_NVIDIA_SMI` | diagnostics | `nvidia-smi` 命令覆盖 |
| `GOST_THREAD_JOURNALCTL` | diagnostics | `journalctl` 命令覆盖 |
| `GITHUB_TOKEN` | 矿工安装 | 可选，用于 GitHub API 请求 |

显式构造参数优先于环境变量。服务解析、业务编排和安全边界不应依赖调用进程
中遗留的环境变量，生产代码建议显式传参。

## 14. 安全边界

- 不要用 `shell=True` 自行执行 `CommandResult.arguments`；它们已经是独立
  argv。
- `switch_profile()` 会原子更新配置并可能重启服务，先在测试目录验证。
- 写 `/etc/gost-thread`、`/etc/systemd/system` 和主机级 KRig 规则通常需要
  root。
- installer 不自动覆盖已有 GOST 配置，也不自动更新不需要更新的矿工。
- KRig 重定向是非标准测试目录时应显式关闭，避免修改宿主机 iptables。
- GitHub token、relay 密码和钱包地址不应写入日志。`to_dict()` 只包含操作
  结果和路径，但调用方仍应避免自行记录敏感配置全文。

## 15. 诊断命令

`baseapi_diagnostics` 通过 argv 执行命令并返回原始标准输出、标准错误和退出
码，不直接打印，也不经过 shell。

查询 `nvidia-smi`：

```python
from gost_thread.base_apis.baseapi_diagnostics import (
    get_nvidia_smi_result,
)

result = get_nvidia_smi_result()
if result.succeeded:
    print(result.stdout)
else:
    print(result.returncode, result.stderr)
```

可以传入字面 GPU 查询参数：

```python
result = get_nvidia_smi_result(
    "--query-gpu=index,name,memory.used,memory.total",
    "--format=csv,noheader",
)
```

读取最近 100 行矿工 journal：

```python
from gost_thread.base_apis.baseapi_diagnostics import (
    get_miner_journal_result,
)

result = get_miner_journal_result()
```

默认执行的命令等价于：

```bash
journalctl -u pearl-miner -n 100 --no-pager
```

可覆盖 unit 和行数：

```python
result = get_miner_journal_result(
    unit="pearl-miner.service",
    lines=200,
)
```

结果对象可序列化为 JSON：

```python
payload = result.to_dict()
```

字段包括 `name`、`command`、`returncode`、`stdout`、`stderr`、`output`、
`timed_out` 和 `succeeded`。命令不存在、权限不足或超时分别返回退出码
`127`、`126`、`124`，不会作为执行异常抛出。非法 unit、行数、参数或超时才
会抛出 `ValueError`。

需要测试或嵌入执行框架时，可使用类接口注入 runner：

```python
from gost_thread.base_apis.baseapi_diagnostics import BaseApiDiagnostics

api = BaseApiDiagnostics(command_runner=fake_runner)
gpu = api.nvidia_smi()
logs = api.miner_journal(lines=100)
```
