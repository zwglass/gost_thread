# GOST Thread CLI

The Python CLI is now the only supported management entry point.

```bash
uv run gost-thread --help
.venv/bin/gost-thread --help
```

The root `./gost-thread` file delegates to the same Python CLI.

## Configuration

```bash
sudo .venv/bin/gost-thread config validate
sudo .venv/bin/gost-thread config show
```

`config.toml` and `miners.toml` are the only user-maintained configuration
inputs. Runtime file locations come from `PathLayout`; runtime endpoint fields
cannot be configured in `config.toml`, and the CLI does not accept path
overrides.

```bash
sudo .venv/bin/gost-thread install
sudo .venv/bin/gost-thread start --pool pearlhash --miner wildrig
```

Profile business definitions are code-owned in
`src/gost_thread/base_apis/baseapi_profiles.py`.

The GOST client endpoints are generated from `gost.client.server`,
`gost.client.user`, and the selected pool target. Do not configure
`local_listen`, `local_forward`, or `remote_relay` in `config.toml`.

## Profiles

```bash
uv run gost-thread profiles list
uv run gost-thread profiles show luckypool
uv run gost-thread profiles validate
uv run gost-thread profiles use luckypool --miner srbminer
uv run gost-thread start --pool peryn --miner onezerominer
```

## Miners

```bash
uv run gost-thread miners status
uv run gost-thread miners install --all
uv run gost-thread miners install --all --update
sudo .venv/bin/gost-thread install
```

## Direct Mode

```bash
uv run gost-thread run direct --pool luckypool --miner srbminer
```

Direct mode runs GOST and the miner in the foreground without systemd or shell
command assembly.

## Services

```bash
uv run gost-thread services status
sudo uv run gost-thread services install --role client
sudo uv run gost-thread services restart gost-client.service
```

## Identity Gateway

Gateway and node listener settings are read from `[api.gateway]` and
`[api.node]`. The shared enrollment key is stored once in
`[api.enrollment].code`. API mode is selected explicitly:

```bash
uv run gost-thread api serve --gateway
uv run gost-thread api serve --node
uv run gost-thread api start all
```

`miner start`, `miners start`, and the top-level `start` command only manage
GOST and the miner. Node enrollment and API startup use `node up`, `node
enroll`, or `node serve`.

The explicit compatibility command can still enroll one computer:

```bash
uv run gost-thread gateway enroll \
  --code '<one-time-code>' \
  --name worker-a \
  --endpoint https://10.0.0.21:8765
```

See [AUTH_GATEWAY.md](AUTH_GATEWAY.md) for gateway, OIDC, and node deployment.

Detailed command examples are maintained in [LOCAL_CLI.md](LOCAL_CLI.md) and
[HTTP_API.md](HTTP_API.md).
