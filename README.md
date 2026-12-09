# GOST Thread

GOST Thread is a small service wrapper for a GO Simple Tunnel relay server and client tunnel.

The process is managed by systemd, so it can:

- start in one command
- restart automatically after an unexpected exit
- start after reboot when enabled
- stop cleanly with systemctl or the helper scripts

## Layout

```text
configs/
  config.example.toml     # GOST, pools, credentials, and GPU settings
  miners.example.toml     # miner binaries and download sources
  runtime.example.toml    # generated active miner state
scripts/
  install_gost.sh         # install config and systemd services
  start_server.sh
  start_client.sh
  start_pearl_miners.sh
  stop_server.sh
  stop_client.sh
  stop_pearl_miners.sh
  status.sh
  uninstall.sh
gost-thread               # management CLI
CLI.md                    # CLI usage
systemd/
  gost-server.service
  gost-client.service
  pearl-miner.service
logs/
```

## CLI

CLI usage: [CLI.md](CLI.md)

Python local CLI usage: [LOCAL_CLI.md](LOCAL_CLI.md)

HTTP API usage: [HTTP_API.md](HTTP_API.md)

Identity-aware multi-node gateway: [AUTH_GATEWAY.md](AUTH_GATEWAY.md)

## TOML configuration

The Python runtime reads three TOML files:

```text
config.toml     # user configuration, mode 0600
miners.toml     # miner catalog, normally mode 0644
runtime.toml    # generated active profile and argv
```

Copy the examples to `config.example.toml` and `miners.example.toml` only on a
fresh checkout. The Python runtime requires `config.toml`; there is no fallback
to `profiles.env`.

```bash
cp configs/config.example.toml configs/config.toml
cp configs/miners.example.toml configs/miners.toml
```

Validate and inspect the result:

```bash
.venv/bin/gost-thread config validate
.venv/bin/gost-thread config show
```

`config show` masks passwords, wallets, relay credentials, and sensitive miner
arguments.

Runtime paths are deliberately not part of the TOML schema. In particular,
`bin`, `binary`, `workdir`, `ld_library_path`, and `miners_dir` are rejected.
GOST paths come from `BaseApiInstallGost`; miner paths and working directories
come from `BaseApiInstallMiners` and `PathLayout`.

## Requirements

Install `gost` first. Executable and miner directories are resolved by the
Python base APIs from `PATH`, explicit API arguments, and `PathLayout`; they
are not accepted in `config.toml` or `miners.toml`. Python-managed miner
downloads do not require external `curl`, `jq`, or `tar` commands.

Default path:

```bash
/usr/local/bin/gost
```

Check it:

```bash
which gost
gost -V
```

## Server

The server service runs:

```bash
gost -L=relay+tls://gostuser:CHANGE_ME_PASSWORD@0.0.0.0:8443
```

Configuration:

```bash
configs/config.toml: [gost.server]
```

## Client

The client service runs:

```bash
gost \
  -L=tcp://127.0.0.1:3333/pearl-ca1.luckypool.io:3360 \
  -F=relay+tls://gostuser:CHANGE_ME_PASSWORD@YOUR_SERVER_IP_OR_DOMAIN:8443
```

Configuration:

```bash
configs/config.toml: [gost.client]
```

## Pearl Miner

The `pearl-miner.service` unit runs the active local miner behind the local
client tunnel. The active miner and argv come from `runtime.toml`.

```bash
./SRBMiner-MULTI \
  --disable-cpu \
  --algorithm pearlhash \
  --pool tcp://127.0.0.1:3333 \
  --wallet prl1p22pq5hnskyrpysvtx8yqayq8vurrrfu0jzmyeqtjxs7r75k8jvuqpqspma.rtx3090 \
  --password x
```

Configuration:

```bash
configs/config.toml
configs/miners.toml
configs/runtime.toml
```

`miners.toml` contains download metadata. Executable paths and working
directories are owned by `BaseApiInstallMiners`. `config.toml` may contain only
the global selection fields and one target host/port per code-defined pool.
Default miners, supported combinations, miner-specific endpoints, passwords,
and argv are defined in
`src/gost_thread/base_apis/baseapi_profiles.py`.

Default expected binary:

```bash
~/programs/pearl_miners/srbminer/SRBMiner-MULTI
```

Installation and update commands are documented in [CLI.md](CLI.md).

The installer supports `alpha-miner`, WildRig Multi, Pearl Fortune, PeakMiner,
SRBMiner-Multi, Krig Miner, and OneZeroMiner. On a fresh
installation it derives an absolute directory from the project location and
installs local binaries under `<project-directory>/miners/` by default:

```text
<project-directory>/miners/alpha_miner/alpha-miner
<project-directory>/miners/wildrig/wildrig-multi
<project-directory>/miners/pearlfortune/miner-cuda13
<project-directory>/miners/peakminer/peakminer
<project-directory>/miners/srbminer/SRBMiner-MULTI
<project-directory>/miners/onezerominer/onezerominer
<project-directory>/miners/krig-miner/krig-miner
```

Without `--update`, an existing executable is left unchanged. With `--update`,
GitHub miners query the latest stable Release, select exactly one configured
Linux asset, verify its published SHA-256 digest when available, and update only
when the release tag or asset changed. `alpha-miner` remains pinned to its fixed
URL even when `--update` is supplied. `lpminer` is now manually managed: the
installer keeps an existing executable but never downloads it.

Set an absolute `PEARL_MINERS_DIR` only when you intentionally want a different
location; it remains supported for existing deployments and custom layouts.

Profile switching commands and options are documented in [CLI.md](CLI.md).

The following `config.toml` fields are user-editable:

```text
profile_defaults.default_pool
profile_defaults.local_listen
profile_defaults.worker_name
profile_defaults.wallet_address
profile_defaults.non_chain_address
profiles.<pool>.target_host
profiles.<pool>.target_port
```

All other profile behavior is code-owned in `baseapi_profiles.py`.

The `pearlhash` profile uses WildRig Multi from
https://github.com/andru-kun/wildrig-multi. The project documents this command
shape:

```bash
./wildrig-multi \
  --algo pearl \
  --url stratum+tcp://pool.pearlhash.xyz:9000 \
  --user <address> \
  --pass x \
  --worker <worker>
```

In this project the miner still connects to the local GOST tunnel:

```bash
${PEARL_MINERS_DIR}/wildrig/wildrig-multi \
  --algo pearl \
  --url stratum+tcp://127.0.0.1:3333 \
  --user prl1p22pq5hnskyrpysvtx8yqayq8vurrrfu0jzmyeqtjxs7r75k8jvuqpqspma \
  --pass x \
  --worker rtx3090
```

The resulting path is:

```text
wildrig-multi -> 127.0.0.1:3333 -> gost-client.service -> pool.pearlhash.xyz:9000
```

The `peryn` profile uses
[OneZeroMiner](https://github.com/OneZeroMiner/onezerominer/releases) with
Peryn's documented `PearlHash` command shape:

```bash
onezerominer \
  --algo pearlhash \
  --pool stratum+tcp://pool.peryn.ai:3333 \
  --wallet <pearl-address> \
  --worker <worker-name> \
  --pass x
```

In this project the miner connects through the local GOST tunnel:

```bash
${PEARL_MINERS_DIR}/onezerominer/onezerominer \
  --algo pearlhash \
  --pool stratum+tcp://127.0.0.1:3333 \
  --wallet prl1p22pq5hnskyrpysvtx8yqayq8vurrrfu0jzmyeqtjxs7r75k8jvuqpqspma \
  --worker rtx3090 \
  --pass x
```

The resulting path is:

```text
onezerominer -> 127.0.0.1:3333 -> gost-client.service -> pool.peryn.ai:3333
```

Select it with:

```bash
sudo ./scripts/start_pearl_miners.sh --pool peryn --miner onezerominer
```

Peryn also publishes regional hosts such as `hk.pool.peryn.ai` and
`singapore.pool.peryn.ai`. Change the target through the profile endpoint
settings when a closer region is required; the onezerominer arguments continue
to use the local GOST address.

The `pearlfortune` pool follows the CUDA command shape from
https://github.com/pearlfortune/pearl-miner. The installer selects the stable
Linux `pearlfortune-vX.Y.Z.tar.gz` Release asset (including the optional `fix` suffix) and uses `miner-cuda13`:

```bash
./miner-cuda13 \
  --proxy global.pearlfortune.org:8888 \
  --address {prl-address} \
  --worker $(hostname) \
  -gpu
```

In this project the miner still connects to the local GOST tunnel:

```bash
${PEARL_MINERS_DIR}/pearlfortune/miner-cuda13 \
  --proxy 127.0.0.1:3333 \
  --address prl1p22pq5hnskyrpysvtx8yqayq8vurrrfu0jzmyeqtjxs7r75k8jvuqpqspma \
  --worker rtx3090 \
  -gpu
```

The resulting path is:

```text
miner-cuda13 -> 127.0.0.1:3333 -> gost-client.service -> global.pearlfortune.org:8888
```

The `herominers` profile uses PeakMiner from
https://github.com/peakminer/peakminer. PeakMiner documents Pearl support over
Stratum V1, Linux support with a bundled CUDA 12 runtime, and this command shape
for HeroMiners:

```bash
peakminer \
  --url de.pearl.herominers.com:1200 \
  --user <wallet>.<worker>
```

This project resolves PeakMiner's latest stable Linux tar archive through the
GitHub Releases API.

In this project the miner still connects to the local GOST tunnel:

```bash
${PEARL_MINERS_DIR}/peakminer/peakminer \
  --url 127.0.0.1:3333 \
  --user prl1p22pq5hnskyrpysvtx8yqayq8vurrrfu0jzmyeqtjxs7r75k8jvuqpqspma.rtx3090
```

The resulting path is:

```text
peakminer -> 127.0.0.1:3333 -> gost-client.service -> de.pearl.herominers.com:1200
```

The `kryptex` profile uses SRBMiner-Multi by default, and also supports
[Krig Miner](https://github.com/kryptex/krig-miner). Krig Miner requires a
TLS-only pool connection, so its selection uses Kryptex's TLS endpoint while
the other miners continue to use the existing non-SSL endpoint.

[OneZeroMiner](https://github.com/OneZeroMiner/onezerominer) is also supported
with `--algo pearlhash`. The installer selects `onezerominer-linux-X.Y.Z.tar.gz`
from the latest stable GitHub Release. Its pool connection uses the existing
local GOST tunnel and the configured `<wallet>.<worker>` username.

OneZeroMiner is included in the code-defined profile catalog. Install or update
it with `gost-thread miners install onezerominer --update`.

KRig validates the official pool address. Its host-level redirect routes the
official TLS connection through the local GOST listener using an iptables
OUTPUT DNAT rule, not an `/etc/hosts` override. DNS must continue resolving
`prl.kryptex.network` to its public address. Redirect commands are documented
in [CLI.md](CLI.md).
[SRBMiner-Multi](https://github.com/doktor83/SRBMiner-Multi) is the default;
Kryptex lists Pearl as the
`PearlHash` algorithm and the Global non-SSL endpoint as:

```text
prl.kryptex.network:7048
```

SRBMiner-Multi documents this general command shape:

```bash
./SRBMiner-MULTI \
  --algorithm <algorithm> \
  --pool <pool-host:port> \
  --wallet <wallet>
```

In this project the miner still connects to the local GOST tunnel:

```bash
${PEARL_MINERS_DIR}/srbminer/SRBMiner-MULTI \
  --algorithm pearlhash \
  --pool 127.0.0.1:3333 \
  --wallet prl1p22pq5hnskyrpysvtx8yqayq8vurrrfu0jzmyeqtjxs7r75k8jvuqpqspma.rtx3090 \
  --password x
```

The resulting path is:

```text
SRBMiner-MULTI -> 127.0.0.1:3333 -> gost-client.service -> prl.kryptex.network:7048
```

Pool endpoints are user-configurable in `config.toml`. Pool/miner combinations
and argv are code-owned. `switch_profile.sh` delegates to Python, which applies
the selected code-defined profile through `pearl-miner.service`.

For profiles that use GOST, `start_pearl_miners.sh` checks `gost-client.service` and
the local pool endpoint before starting the miner. If the client tunnel is
inactive or the local pool port is not reachable, it runs `stop_client.sh` and
`start_client.sh` once, then verifies the tunnel again.

Service status, process diagnostics, and log commands are documented in
[CLI.md](CLI.md).

## Install

### Python Install

The shell project installer has been removed. Install dependencies and use the
Python CLI:

```bash
uv sync --locked
.venv/bin/gost-thread config validate
.venv/bin/gost-thread miners install --all --install-service
.venv/bin/gost-thread services install --role client
```

Configuration is installed under `/etc/gost-thread` and systemd units under
`/etc/systemd/system` when privileged paths are selected.

## Nvidia GPU Power Limit

```bash
sudo nvidia-smi -pl 250

nvidia-smi -q -d POWER

nvidia-smi -q -d POWER | grep -i "Power Limit"
```

## Nvidia GPU Set Lock Memory Frequency

```
# 查看支持的频率
nvidia-smi -q -d SUPPORTED_CLOCKS

# 查看当前功耗、显存频率
nvidia-smi --query-gpu=index,name,power.draw,clocks.mem,clocks.gr --format=csv

# 驱动支持显存频率锁定
sudo nvidia-smi -i 0 -lmc 810

# 恢复默认设置
sudo nvidia-smi -i 0 -rmc
```

## Direct Mode

Commands and requirements for running without systemd are documented in
[CLI.md](CLI.md).
