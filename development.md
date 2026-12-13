# GOST Thread 开发说明

本文定义项目下一阶段的技术方向：逐步把配置管理、矿工下载更新、profile 切换、
服务操作和路径解析迁移到 Python，并使用 `uv` 管理 Python 环境、使用
`platformdirs` 统一解析运行时目录。

当前实现以 Python CLI 为主入口。用户配置只使用 `config.toml` 和
`miners.toml`；`.env` 配置不再读取。

## 开发原则

所有文件夹和文件路径必须从 `src/gost_thread/base_utils/paths.py` 中的
`PathLayout` 获取。业务代码、CLI、API、安装器和测试辅助代码不得使用
`Path.home()`、手工拼接应用目录，或直接声明 `/etc/gost-thread` 等路径常量；
用户、系统、配置、数据、缓存、运行时和 systemd 路径都必须通过对应的
`PathLayout` 属性或方法解析。

所有 `config.toml` 配置更新必须统一调用
`src/gost_thread/base_apis/baseapi_config_update.py` 的 `update_config`。该入口
负责调用 `PathLayout` 解析项目的 `configs/config.toml`、root 配置和用户配置，
再调用 `src/gost_thread/base_utils/config_update.py` 的 `update`。底层
`config_update` 只接收明确的 `project_config`、`root_config` 和 `user_config`
路径，不得引用 `PathLayout`。

项目的 `configs/config.toml` 是配置源文件；更新必须先在源文件完成迁移、默认值
合并或字段修改，再复制到当前 root 或用户配置目录。`install`、`start`、
`api serve` 等入口不得各自直接写入运行时 `config.toml`。`runtime.toml`、
`node-auth.toml` 等生成状态或凭据文件不属于此配置源，继续使用其专用安全写入
流程。

## 1. 当前基线

项目目前包含以下主要入口：

| 入口 | 当前职责 | 迁移目标 |
| --- | --- | --- |
| `gost-thread` | Python CLI 的兼容启动脚本 | Python CLI |
| `install.sh` | 已删除 | Python CLI 直接安装和管理 |
| `scripts/install_gost.sh` | 委托 Python `services install` | Python `services install` |
| `scripts/install_pearl_miners.sh` | 已删除 | `BaseApiInstallMiners` 和 Python `miners install/update` |
| `scripts/switch_profile.sh` | 校验 profile 并生成运行时配置 | Python `profiles use` |
| `scripts/run_pearl_miners_direct.sh` | 已删除 | `BaseApiRunDirect` 和 Python `run direct` |
| `scripts/start_*.sh`、`scripts/stop_*.sh` | systemd 服务控制 | Python `services start/stop/status` |
| `scripts/uninstall.sh` | 删除已安装服务，保留用户配置 | Python `uninstall` |
| `configs/*.env` | 已删除 | TOML 是唯一配置格式 |

当前版本已经具备 `pyproject.toml`、`.python-version`、`uv.lock` 和
`platformdirs` 依赖，但 Python 入口仍只是占位实现。正式迁移前应先完成配置模型
和路径模型，不能先在业务模块中散落新的路径常量。

## 2. 目标与约束

### 2.1 目标

1. 所有默认操作以 Python CLI 为主入口。
2. 使用 `uv` 创建、锁定和同步开发及部署环境。
3. 使用单一路径解析层管理配置、数据、缓存、状态、日志、运行时和矿工目录。
4. 使用 TOML 作为用户配置格式，Python 标准库 `tomllib` 负责读取。
5. 矿工安装和更新不再依赖 `jq`、`curl`、`tar` 命令，由 Python 完成。
6. 配置文件写入、矿工升级和服务切换具备原子性、备份和失败回滚能力。
7. 保持现有 profile、矿工 ID、命令行语义和已部署的 systemd 服务名称兼容。

### 2.2 非目标

- 不在迁移期间同时重命名矿池、矿工或 profile。
- 不因代码升级自动覆盖用户配置。
- 不自动下载未经用户显式要求更新的矿工。
- 不把钱包地址、密码或 GitHub token 写入日志。
- 不把 `/etc/systemd/system` 等操作系统约定目录强行当作用户数据目录。

### 2.3 运行环境

- Python 版本以 `.python-version` 为准，当前为 `3.15`。
- `pyproject.toml` 使用兼容上限，避免无意跨主版本运行：

  ```toml
  requires-python = ">=3.15,<3.16"
  ```

- 开发依赖建议使用 `pytest` 和 `ruff`，放入 `[dependency-groups].dev`。
- 新增依赖的最低集合：

  ```text
  platformdirs
  tomli-w
  ```

  读取 TOML 使用 `tomllib`；写入 TOML 使用 `tomli-w`。CLI 参数解析使用
  `argparse`，不额外引入 CLI 框架。

## 3. Python 项目结构

建议逐步整理为以下结构：

```text
src/gost_thread/
  __init__.py
  __main__.py
  cli.py
  base_utils/
    __init__.py
    paths.py
    config_store.py
    config_update.py
  config/
    model.py
    loader.py
    writer.py
    legacy.py
  profiles/
    service.py
    arguments.py
  miners/
    catalog.py
    github.py
    downloader.py
    installer.py
    metadata.py
  services/
    systemd.py
    runner.py
  resources/
    config.example.toml
    miners.toml
    systemd/
      gost-server.toml.service
      gost-client.toml.service
      pearl-miner.toml.service
tests/
  test_paths.py
  test_config_migration.py
  test_profiles.py
  test_miner_update.py
  test_cli_compat.py
  test_systemd_render.py
```

模块职责必须清晰：

- `base_utils/paths.py` 是运行时路径的唯一来源。
- `base_utils/config_store.py` 接收显式配置路径，负责读取、备份和原子写入。
- `base_utils/config_update.py` 是用户配置版本升级的唯一入口，不直接操作路径。
- `config` 只负责模型、读取、校验、迁移和原子写入。
- `miners` 负责 Release 解析、下载、校验、暂存、升级和回滚。
- `services` 负责 systemd 单元渲染和服务控制，不包含 profile 业务规则。
- `cli.py` 只做参数解析和用例编排，不直接拼接磁盘路径。

## 4. uv 工作流

开发环境使用项目内 `.venv`，`.venv` 不提交。

首次初始化：

```bash
uv python install 3.15
uv sync --locked
uv run gost-thread --help
```

修改依赖后：

```bash
uv add platformdirs
uv add tomli-w
uv add --dev pytest ruff
uv lock
uv sync --locked
```

日常开发和质量检查：

```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run python -m compileall -q src
```

部署环境只安装运行依赖：

```bash
uv sync --locked --no-dev
./.venv/bin/gost-thread --help
```

`uv.lock`、`.python-version` 和 `pyproject.toml` 必须一起提交。部署时固定使用
项目内 `.venv/bin/gost-thread`，systemd 不依赖登录 shell 的 `PATH`。

## 5. 统一路径模型

### 5.1 PathLayout

路径接口已经实现于 `src/gost_thread/base_utils/paths.py`。所有应用路径都必须由
`PathLayout` 生成并返回 `pathlib.Path`：

| 属性 | 用途 |
| --- | --- |
| `config_dir` | 主配置、profile、token 引用、用户覆盖项和 runtime 状态 |
| `data_dir` | 持久应用数据、默认矿工目录 |
| `cache_dir` | Release 元数据、下载文件和可清理缓存 |
| `state_dir` | 安装元数据、数据库和锁文件 |
| `log_dir` | 应用自身日志；有 journald 时只作为调试输出 |
| `runtime_dir` | PID、临时 socket、运行锁 |
| `miners_dir` | 矿工安装根目录 |
| `config_file` | `config.toml` |
| `miners_catalog_file` | 矿工目录定义或用户覆盖文件 |
| `runtime_state_file` | Python 管理的当前活动 profile 状态 |

业务模块不得自行调用 `Path.home()`、拼接 `/etc/gost-thread` 或读取
`PEARL_MINERS_DIR`。兼容环境变量的转换也只允许发生在
`base_utils/paths.py` 和迁移适配层。

使用方式：

```python
from gost_thread.base_utils.paths import (
    AppScope,
    DirectoryKind,
    FileKind,
    PathLayout,
)

paths = PathLayout.from_environment(scope=AppScope.SYSTEM)
config_file = paths.file(FileKind.CONFIG)
miner_dir = paths.directory(DirectoryKind.MINERS, "srbminer")
miner_bin = paths.miner_binary("srbminer", "SRBMiner-MULTI")
paths.ensure_directories()
```

除 `base_utils/paths.py` 及验证 platformdirs 默认值的测试外，生产代码不得
直接导入 `platformdirs` 或自行声明应用目录常量。

### 5.2 platformdirs 默认值

基础实例使用：

```text
PlatformDirs("gost-thread", appauthor=False, opinion=True)
```

用户模式下使用 `user_*` 属性。Linux/XDG 典型值为：

```text
~/.config/gost-thread
~/.local/share/gost-thread
~/.cache/gost-thread
~/.local/state/gost-thread
~/.local/state/gost-thread/log
```

系统模式下使用 `site_*` 属性，不使用当前登录用户的家目录。Linux 典型值为：

```text
/etc/xdg/gost-thread
/usr/local/share/gost-thread
/var/cache/gost-thread
/var/lib/gost-thread
/var/log/gost-thread
```

由 `PathLayout` 选择 `user` 或 `system` scope，不能只根据 `euid == 0` 隐式决定。
显式 scope 可以避免管理员用 `sudo` 编辑普通用户配置时误写系统目录。

矿工二进制属于可升级数据，建议使用：

```text
<data_dir>/miners/<miner-id>/
```

下载临时文件和 Release JSON 使用：

```text
<cache_dir>/miners/
```

安装锁、版本元数据和数据库使用：

```text
<state_dir>/
```

动态生成的当前活动配置使用：

```text
<config_dir>/runtime.toml
```

### 5.3 路径优先级

公开 CLI 不提供任何路径参数。路径统一由 `PathLayout.current()` 解析：

1. root 进程使用 system 路径。
2. 普通用户进程使用 `platformdirs` 的 user 路径。
3. 测试和内部依赖注入可显式构造 `PathLayout`。
4. 兼容环境变量只在 `base_utils/paths.py` 内读取，不属于公开 CLI 接口。

以下变量仅作为测试和迁移兼容入口：

```text
GOST_THREAD_CONFIG_DIR
GOST_THREAD_PROFILES_FILE
GOST_THREAD_MINERS_FILE
PEARL_MINERS_DIR
```

解析后必须：

- 转为绝对路径或相对于明确的根目录。
- 阻止根目录、父目录穿越和越界 write。
- 确保矿工工作目录及二进制位于 `miners_dir` 内。
- 通过 `Path.resolve()` 检查实际目标，而不仅是检查原字符串。

### 5.4 与原部署的兼容

现有部署使用 `/etc/gost-thread`。升级后首次运行应：

1. 检测旧目录和旧 `.env` 文件。
2. 只执行只读扫描并展示迁移计划。
3. 执行 `gost-thread config migrate --dry-run` 时不得写文件。
4. 正式迁移前创建带时间戳的备份。
5. 用户确认后才切换路径和 systemd 单元。
6. 原目录默认保留，不在升级时直接删除。

不允许在普通 `install` 或 `miners update` 中静默搬移用户配置。

## 6. 配置文件设计

### 6.1 文件划分

建议使用两个应用配置文件：

```text
config.toml          # 用户和部署实例配置
miners.toml          # 用户维护的矿工定义
```

仓库提供不含真实凭据的模板：

```text
configs/config.example.toml
configs/miners.example.toml
```

`config.toml` 可能包含钱包和密码，创建后权限必须为 `0600`。`miners.toml`
不包含凭据，可以使用 `0644`。日志和 `config show` 默认遮蔽敏感字段。

### 6.2 配置骨架

```toml
schema_version = 1

[app]
role = "client"

[network]
github_api = "https://api.github.com"
timeout_seconds = 30

[miners.update]
channel = "latest"
verify_sha256 = true
restart_active_service = true

[gost.server]
user = "gostuser"
password = "change-me"
listen = "relay+tls://gostuser:change-me@0.0.0.0:8443"

[gost.client]
server = "server.example.com:8443"
user = "gostuser"
password = "change-me"

[profile_defaults]
default_pool = "luckypool"
worker_name = "worker"
wallet_address = "wallet"
non_chain_address = ""

[profiles.luckypool]
target_host = "pearl-eu1.luckypool.io"
target_port = 3360
```

矿工定义的推荐结构：

```toml
[[miners]]
id = "wildrig"
source = "github"
repo = "andru-kun/wildrig-multi"
asset_regex = '^wildrig-multi-linux-[0-9]+\.[0-9]+\.[0-9]+(\.[0-9]+)?\.tar\.gz$'
install_type = "archive-dir"
binary_name = "wildrig-multi"

[[miners]]
id = "alpha-miner"
source = "fixed"
url = "https://pearl.alphapool.tech/downloads/alpha-miner"
install_type = "binary"
binary_name = "alpha-miner"
```

具体 schema 在实现前应固化为数据类，未知字段和未知矿工 ID 必须报错，而不是忽略。
用户配置不得包含 `bin`、`binary`、`workdir`、`ld_library_path` 或
`miners_dir`。这些值由 `BaseApiInstallGost`、`BaseApiInstallMiners` 和
`PathLayout` 统一解析。

`config.toml` 的用户可编辑业务字段包括 `[profile_defaults]`、代码定义
profile 的 `target_host`/`target_port`，以及 `[gost.client]` 中用于建立
连接的 `server`、`user`、`password`。默认矿工、支持组合、矿工专用端点和
argv 由 `base_apis/baseapi_profiles.py` 提供。

`gost.client.server`、`gost.client.user` 和 `gost.client.password` 是客户端
连接输入。`local_listen`、`local_forward` 和 `remote_relay` 由
`profiles use` 或 `miners start` 生成到 `runtime.toml`，不得写入
`config.toml`。

### 6.3 配置行为

- 使用 `tomllib.loads()` 读取，拒绝重复键和错误 TOML。
- 使用临时文件、`fsync`、`os.replace()` 原子替换配置。
- 写入前保留一份有限数量的备份。
- 配置升级按 `schema_version` 执行，不能直接覆盖旧版本。
- 配置写入必须保留文件权限，敏感文件不得落到全局可读临时文件。
- `config validate` 不修改文件。
- `config show` 默认遮蔽密码、token、钱包等敏感字段。
- 地址、端口、矿工兼容性、profile 参数数组和矿工路径必须统一校验。

### 6.4 用户配置升级

版本化用户配置更新已实现于 `base_utils/config_update.py`。配置文件路径通过
`ConfigStore` 显式传入；`ConfigUpdater` 只使用注入的 store，不自行解析或操作
路径。升级应用时，通过 `migrate_user_config()` 或 `ConfigUpdater` 读取用户
原有配置，执行注册的迁移步骤，再补齐新增默认参数：

```python
from gost_thread.base_utils.config_store import ConfigStore
from gost_thread.base_utils.config_update import (
    MigrationStep,
    migrate_user_config,
)

store = ConfigStore(
    config_file=config_file,
    backup_dir=backup_directory,
)

def migrate_1_to_2(document: dict) -> dict:
    old = document.pop("old_section")
    document["new_section"] = old
    return document

result = migrate_user_config(
    store,
    defaults=APP_CONFIG_DEFAULTS,
    target_version=2,
    migrations={
        1: MigrationStep(migrate_1_to_2, "move old_section"),
    },
    dry_run=True,
)
```

该接口保证：

- 用户已有值优先于默认值，未知配置项不会因版本升级丢失。
- 只执行从用户版本到目标版本的连续迁移步骤。
- 配置版本高于当前应用时拒绝降级。
- 迁移失败时不覆盖原配置。
- 正式写入前备份，并通过同目录临时文件和原子替换写入。
- 新配置权限为 `0600`；`dry_run` 不创建目录、备份或配置文件。
- `ConfigUpdateResult.summary()` 只返回变更元数据，不包含配置值或凭据。

### 6.5 旧 env 迁移映射

| 旧文件/变量 | 新位置 |
| --- | --- |
| `server.env` | `[gost.server]` |
| `client.env` | `[gost.client]` |
| `profiles.env` | `[profile_defaults]`、代码定义 profile 的目标地址和 `[gpus.*]` |
| `miners.env` | `miners.toml` |
| `miner.env` | `<config_dir>/runtime.toml` |
| `PEARL_MINERS_DIR` | `PathLayout.miners_dir` |
| Bash 参数数组 | TOML 字符串数组 |

旧配置中的引号、空参数和命令替换文本必须按字面值迁移，不能通过执行 shell
来解析。迁移器需要对不支持的数组表达式给出明确错误和行号。

## 7. Python CLI

保留现有命令语义，逐步增加子命令：

```bash
uv run gost-thread config validate
uv run gost-thread config show
uv run gost-thread config migrate --dry-run
uv run gost-thread config migrate --backup

uv run gost-thread profiles list
uv run gost-thread profiles show luckypool
uv run gost-thread profiles validate
uv run gost-thread profiles use luckypool --miner srbminer

uv run gost-thread miners status
uv run gost-thread miners check wildrig
uv run gost-thread miners install onezerominer
uv run gost-thread miners update --all

uv run gost-thread services install --role client
uv run gost-thread services start
uv run gost-thread services stop
uv run gost-thread services status

uv run gost-thread run direct --pool luckypool --miner srbminer
```

兼容层要求：

- 现有 `gost-thread profiles ...` 调用应继续工作。
- 现有 Bash 脚本文件名在过渡期保留，但只作为调用 Python 的薄包装。
- 退出码保持稳定，脚本自动化不能依赖解析人类可读文本。
- `--dry-run`、`--yes`、`--force`、`--all` 的语义必须明确且可测试。
- 需要 root 的命令在真正写入前检查权限和目标 scope。

## 8. 矿工下载与更新

### 8.1 Python 实现范围

使用以下标准库替代外部命令：

| 当前依赖 | Python 替代 |
| --- | --- |
| `curl` | `urllib.request`，继续读取代理环境变量 |
| `jq` | `json` |
| `tar` | `tarfile` |
| `sha256sum`/`shasum` | `hashlib.sha256` |
| `mktemp` | `tempfile.TemporaryDirectory` |

GitHub API 使用 `/releases/latest`，只选择 `prerelease=false` 的稳定 Release。
支持可选 `GITHUB_TOKEN`，但 token 不得进入命令行、日志、异常文本或元数据。

多节点部署时，`gateway` 角色是唯一 GitHub 出口。网关按 SHA-256 缓存制品，
节点使用已注册的 `GOST_THREAD_NODE_ID` 和 `GOST_THREAD_NODE_SIGNING_KEY`
请求 Release 清单及制品，不直连 GitHub。IP 地址只作为网络信息，不用于替代
机器签名。

### 8.2 更新规则

1. 未传 `update` 时，已安装矿工保持不变。
2. `fixed` 来源只在缺失时安装，更新时保持现有版本。
3. `manual` 来源永不自动下载。
4. `github` 来源查询最新稳定 Release；`node` 角色通过身份验证网关查询。
5. 资产名必须与每个矿工的 `asset_regex` 精确匹配。
6. 多个资产匹配时只允许交互选择；非交互模式直接失败并要求收窄 regex。
7. 上游提供 digest 时必须验证 SHA-256；未提供时明确警告，并记录本地计算值。
8. Release tag、资产名和 SHA-256 都未变化时跳过下载。
9. 已安装但没有版本元数据的旧版本，可在显式 `update` 时替换并记录原因。
10. 更新当前活动矿工后，仅在服务原本 active 时重启。

### 8.3 安全下载与回滚

安装流程必须遵守：

1. 获取每个矿工的安装锁，避免并发更新。
2. 下载到 `cache_dir` 或受控临时目录。
3. 限制响应大小和下载超时，失败重试有上限。
4. 校验状态码、内容长度、digest 和归档格式。
5. 解包时阻止绝对路径、`..`、越界 symlink 和异常大的归档。
6. 只在目标二进制存在且可执行后才生成版本元数据。
7. 在同级暂存目录完成解包和权限设置。
8. 使用目录交换或原子替换激活新版本。
9. 激活失败时恢复旧目录，并清理临时内容。
10. 成功元数据至少包含：

   ```toml
   source = "github"
   repo = "owner/repository"
   release_tag = "v1.2.3"
   asset_name = "miner-linux-x86_64.tar.gz"
   expected_digest = "sha256:..."
   actual_digest = "..."
   installed_at = "2026-12-07T00:00:00Z"
   ```

11. 所有破坏性清理只能针对已验证的 `miners_dir` 子目录，不能使用宽泛通配路径。

### 8.4 命令行为

```bash
# 安装缺失矿工，不升级已有版本
gost-thread miners install

# 只检查版本，不下载
gost-thread miners check --all

# 显式更新所有 GitHub 管理矿工
gost-thread miners update --all

# 更新指定矿工
gost-thread miners update wildrig onezerominer

# 输出路径、版本和状态
gost-thread miners status
```

## 9. systemd 与服务

新的 systemd 单元不再让 `/bin/sh` 展开 `.env` 参数，而是调用 Python：

```ini
ExecStart=/opt/gost_thread/.venv/bin/gost-thread service exec gost-client
```

服务执行子命令从 `runtime.toml` 读取生成后的客户端端点和 miner argv，验证
二进制后使用 `os.execvpe()` 启动目标进程。客户端端点缺失时不会回退到
`config.toml`。这样参数中的空格、分号和特殊字符不会再次经过 shell。

部署位置仍遵守操作系统约定：

```text
/opt/gost_thread                         # 应用和 uv venv
/usr/local/bin/gost-thread               # 可选 CLI 软链接
/etc/systemd/system/*.service            # systemd
/usr/local/lib/gost-thread/*             # 必要的系统辅助程序
```

这些位置与运行时目录职责不同。systemd 和软链接路径必须集中在一个
`SystemIntegrationPaths` 模块中，不接受业务模块自行拼接。

worker 和 profile 处理还应保持当前 KRig 特例：

- KRig 使用官方 TLS hostname。
- 对应的本地 GOST 监听端口由 profile 计算。
- iptables 重定向只在 root/system 部署路径下启用。
- direct mode 继续拒绝主机级重定向。

## 10. 兼容和迁移步骤

按以下顺序实施，每一步都要可独立测试和回滚。

### 阶段 0：文档和基线测试

- 增加本文档。
- 记录现有 CLI 的退出码、输出关键字段和配置结果。
- 为当前 Bash 行为补回归测试。

验收：现有测试通过，已有部署命令不变。

### 阶段 1：uv 和路径层

- 完善 `pyproject.toml`、dev dependency group 和构建配置。
- 实现 `PathLayout`、scope、环境变量优先级和路径安全校验。
- 增加 Linux、macOS、root/system、XDG 覆盖的单元测试。
- 业务代码暂不切换主入口。

验收：同一平台下所有路径只由 `PathLayout` 产生。

### 阶段 2：TOML 配置和迁移

- 定义配置数据类、schema 和校验错误。
- 实现只读加载、原子写入、备份、脱敏和旧 env 迁移。
- 实现 `config validate/show/migrate`。
- 默认不迁移，`--dry-run` 必须零写入。

验收：迁移前后 profile、参数、端口和路径语义一致，旧配置可恢复。

### 阶段 3：Python 矿工管理

- 实现 GitHub Release、资产选择、下载和版本元数据。
- 移除安装器对 `curl`、`jq`、`tar` 的系统命令依赖。
- 增加 digest 错误、归档穿越、断线、并发和回滚测试。
- 提供 `miners status/check/install/update`。

验收：网络失败或校验失败不会破坏已安装版本。

### 阶段 4：Python 默认操作

- 迁移 profile 切换、运行、服务启停、状态和卸载。
- systemd 单元改为调用 Python。
- 旧 Bash 脚本变成兼容包装，并输出弃用提示。

验收：现有 systemd 服务名、profile 名称和常用命令不变，服务可正常启动和重启。

### 阶段 5：收敛和文档

- 删除重复的 Bash 参数构建和路径逻辑。
- 更新 `README.md`、`CLI.md` 和安装示例。
- 补充升级、回滚、备份和故障排查说明。
- 保留一个明确的旧配置读取周期，再规划移除。

验收：运行时代码中不再存在分散的路径常量、shell 命令执行或重复矿工更新实现。

## 11. 测试要求

单元测试不得访问真实矿池或真实 GitHub，也不得调用真实 systemd。

必须覆盖：

- `PathLayout` 在用户/系统 scope 和 XDG 环境变量下的结果。
- 相对路径、父目录穿越、符号链接越界和根目录拒绝。
- 配置读取、校验、原子写入、备份、权限和敏感字段脱敏。
- env 到 TOML 的等价迁移，包括空参数和包含空格/分号/引号的参数。
- GitHub stable Release、无匹配资产、多资产和 rate limit 响应。
- digest 匹配、digest 错误、无 digest 警告和下载中断。
- 归档路径穿越、symlink、异常文件和临时文件清理。
- 升级成功、激活失败、旧版本恢复、活动服务重启条件。
- 旧 CLI 命令的兼容退出码和关键输出。
- systemd 单元模板在包含空格的路径和参数下仍正确。

测试环境使用 `tmp_path`、`TemporaryDirectory` 和明确的 `PathLayout` 覆盖，
禁止写入真实的 `~/.config`、`/etc`、`/var` 或用户已有配置。

## 12. 完成标准

以下条件全部满足后，才能认为 Python 迁移完成：

1. 开发、测试、部署均可只依靠 `uv sync --locked` 和项目内 `.venv` 运行。
2. 应用运行时路径由 `PathLayout` 和 `platformdirs` 统一产生。
3. `config.toml` 是明确、可验证、可迁移的唯一用户配置入口。
4. 矿工查询、下载、校验、更新和回滚由 Python 完成。
5. 配置和矿工升级失败时保留旧版本并返回非零退出码。
6. 现有 profile、服务名和常用命令保持兼容。
7. 旧 `/etc/gost-thread` 环境有可执行的迁移和回滚路径。
8. 文档不再要求安装 `curl`、`jq` 或 `tar` 来更新矿工；`gost` 本身仍可独立管理。
9. 测试不依赖真实网络、真实服务或真实用户目录。
