"""Exercise the Python direct runner without real miners or systemd."""

from __future__ import annotations

import ast
import os
import socket
import subprocess
import tempfile
from pathlib import Path

import tomli_w

ROOT = Path(__file__).resolve().parents[1]


def executable(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


with tempfile.TemporaryDirectory() as temporary:
    root = Path(temporary)
    config_dir = root / "config"
    config_dir.mkdir()
    miners_dir = root / "miners"
    miner_bin = miners_dir / "srbminer/SRBMiner-MULTI"
    miner_bin.parent.mkdir(parents=True)
    args_file = root / "args"
    executable(
        miner_bin,
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from pathlib import Path\n"
        f"Path({str(args_file)!r}).write_text(repr(sys.argv[1:]))\n",
    )

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    gost = executable(
        root / "gost",
        "#!/usr/bin/env python3\n"
        "import socket,sys\n"
        "target=sys.argv[1].split('://',1)[1].split('/',1)[0]\n"
        "host,port=target.rsplit(':',1)\n"
        "server=socket.socket()\n"
        "server.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
        "server.bind((host,int(port)))\n"
        "server.listen()\n"
        "while True:\n"
        " connection,_=server.accept()\n"
        " connection.close()\n",
    )
    config_dir.joinpath("config.toml").write_text(
        tomli_w.dumps(
            {
                "schema_version": 1,
                "gost": {
                    "server": {
                        "listen": "relay+tls://example:8443",
                    },
                    "client": {
                        "local_forward": f"tcp://127.0.0.1:{port}/pool:1234",
                        "remote_relay": "relay+tls://example:8443",
                    },
                },
                "profile_defaults": {
                    "default_pool": "luckypool",
                    "local_listen": f"tcp://127.0.0.1:{port}",
                    "worker_name": "rtx3090",
                    "wallet_address": "wallet",
                },
                "profiles": {
                    "luckypool": {
                        "target_host": "pool",
                        "target_port": 1234,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    config_dir.joinpath("miners.toml").write_text(
        (ROOT / "configs/miners.example.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    config_before = config_dir.joinpath("config.toml").read_bytes()

    environment = dict(
        os.environ,
        PATH=f"{root}:{os.environ['PATH']}",
    )
    command = [
        str(ROOT / ".venv/bin/python"),
        "-m",
        "gost_thread",
        "run",
        "direct",
        "--config-dir",
        str(config_dir),
        "--miners-dir",
        str(miners_dir),
        "--miner",
        "srbminer",
        "--miner-arg",
        "space ; $(literal)",
        "--miner-arg",
        "",
    ]
    completed = subprocess.run(
        command,
        env=environment,
        check=False,
        timeout=20,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stdout + completed.stderr)
    expected_args = (
        "--disable-cpu",
        "--algorithm",
        "pearlhash",
        "--pool",
        f"127.0.0.1:{port}",
        "--wallet",
        "wallet.rtx3090",
        "--password",
        "x",
        "space ; $(literal)",
        "",
    )
    actual_args = tuple(ast.literal_eval(args_file.read_text()))
    assert actual_args == expected_args, (actual_args, expected_args)
    assert config_dir.joinpath("config.toml").read_bytes() == config_before
    assert not config_dir.joinpath("runtime.toml").exists()

    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen()
        blocked = subprocess.run(
            command,
            env=environment,
            check=False,
            timeout=10,
            capture_output=True,
            text=True,
        )
    assert blocked.returncode != 0
    assert "already in use" in (blocked.stdout + blocked.stderr)

print("Direct runner tests passed.")
