"""Run an isolated foreground GOST tunnel and miner pair."""

from __future__ import annotations

import os
import socket
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from gost_thread.base_apis.baseapi_install_gost import BaseApiInstallGost
from gost_thread.base_apis.baseapi_install_miners import BaseApiInstallMiners
from gost_thread.base_apis.baseapi_service_control import parse_pool_address
from gost_thread.base_apis.baseapi_switch_profile import BaseApiSwitchProfile
from gost_thread.base_utils.paths import PathLayout
from gost_thread.config import (
    AppConfig,
    RuntimeState,
    load_app_config,
    load_miner_catalog,
    load_runtime_state,
)


class DirectRunError(RuntimeError):
    """Raised when direct mode cannot prepare or supervise its processes."""


class Process(Protocol):
    pid: int

    def poll(self) -> int | None:
        """Return the process exit code or ``None`` while running."""


ProcessFactory = Callable[..., Process]


@dataclass(frozen=True, slots=True)
class DirectRunResult:
    returncode: int
    active_pool: str
    active_miner: str
    client_pid: int
    miner_pid: int
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "returncode": self.returncode,
            "active_pool": self.active_pool,
            "active_miner": self.active_miner,
            "client_pid": self.client_pid,
            "miner_pid": self.miner_pid,
            "message": self.message,
        }


class BaseApiRunDirect:
    """Prepare and supervise direct mode using API-owned paths and argv."""

    def __init__(
        self,
        *,
        config_dir: str | os.PathLike[str] | None = None,
        config_file: str | os.PathLike[str] | None = None,
        miners_catalog_file: str | os.PathLike[str] | None = None,
        runtime_file: str | os.PathLike[str] | None = None,
        layout: PathLayout | None = None,
        project_dir: str | os.PathLike[str] | None = None,
        environ: Mapping[str, str] | None = None,
        process_factory: ProcessFactory | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.environment = dict(os.environ if environ is None else environ)
        self.layout = layout or PathLayout.current(environ=self.environment)
        self.config_dir = Path(config_dir or self.layout.config_dir)
        self.config_file = Path(config_file or self.layout.config_file)
        self.miners_catalog_file = Path(
            miners_catalog_file or self.layout.miners_catalog_file
        )
        self.runtime_file = Path(
            runtime_file or self.layout.runtime_state_file
        )
        self.project_dir = Path(
            project_dir or self.layout.project_dir
        )
        self._process_factory = process_factory or subprocess.Popen
        self._sleep = sleep or time.sleep

    def run(
        self,
        *,
        pool: str | None = None,
        miner: str | None = None,
        miner_args: Sequence[str] = (),
        client_ready_attempts: int = 60,
        client_ready_delay: float = 0.2,
    ) -> DirectRunResult:
        if client_ready_attempts < 1:
            raise DirectRunError("client_ready_attempts must be at least one")
        if client_ready_delay < 0:
            raise DirectRunError("client_ready_delay must not be negative")

        config = load_app_config(self.config_file)
        load_miner_catalog(self.miners_catalog_file)
        with tempfile.TemporaryDirectory(prefix="gost-thread-direct-") as temporary:
            selected_runtime_file = self.runtime_file
            if pool is not None or not self.runtime_file.is_file():
                selected_runtime_file = Path(temporary) / "runtime.toml"
                BaseApiSwitchProfile(
                    config_dir=self.config_dir,
                    project_dir=self.project_dir,
                    config_file=self.config_file,
                    miners_catalog_file=self.miners_catalog_file,
                    runtime_file=selected_runtime_file,
                    restart_services=False,
                    manage_krig_redirect=False,
                    environ=self.environment,
                    require_root=False,
                    layout=self.layout,
                ).switch(
                    pool or config.default_pool,
                    miner=miner,
                    miner_args=miner_args,
                )
            runtime = load_runtime_state(selected_runtime_file)
            if runtime.active_miner == "krig-miner":
                raise DirectRunError(
                    "Direct mode does not support KRig host-wide redirects"
                )
            return self._supervise(
                config,
                runtime,
                local_forward=runtime.client_local_forward,
                remote_relay=runtime.client_remote_relay,
                client_ready_attempts=client_ready_attempts,
                client_ready_delay=client_ready_delay,
            )

    def _supervise(
        self,
        config: AppConfig,
        runtime: RuntimeState,
        *,
        local_forward: str,
        remote_relay: str,
        client_ready_attempts: int,
        client_ready_delay: float,
    ) -> DirectRunResult:
        if not local_forward or not remote_relay:
            raise DirectRunError(
                "runtime.toml is missing generated client endpoints; "
                "run profiles use or miners start again"
            )
        gost_bin = BaseApiInstallGost(
            config_dir=self.config_dir,
            project_dir=self.project_dir,
            environ=self.environment,
            require_root=False,
            layout=self.layout,
        ).get_gost_bin_path()
        installer = BaseApiInstallMiners(layout=self.layout)
        miner_bin = installer.get_miner_path(runtime.active_miner)
        miner_workdir = installer.get_miner_workdir(runtime.active_miner)
        host, port = parse_pool_address(runtime.miner_pool)
        self._require_port_available(host, port)

        client = self._process_factory(
            [str(gost_bin), f"-L={local_forward}", f"-F={remote_relay}"],
            env=self.environment,
        )
        miner_process: Process | None = None
        try:
            self._wait_for_pool(
                host,
                port,
                attempts=client_ready_attempts,
                delay=client_ready_delay,
                client=client,
            )
            miner_process = self._process_factory(
                [str(miner_bin), *runtime.miner_args],
                cwd=miner_workdir,
                env=self.environment,
            )
            return self._wait_for_exit(
                client,
                miner_process,
                active_pool=runtime.active_pool,
                active_miner=runtime.active_miner,
            )
        except KeyboardInterrupt:
            self._terminate(client)
            if miner_process is not None:
                self._terminate(miner_process)
            return DirectRunResult(
                returncode=130,
                active_pool=runtime.active_pool,
                active_miner=runtime.active_miner,
                client_pid=client.pid,
                miner_pid=miner_process.pid if miner_process is not None else 0,
                message="Interrupted",
            )
        except Exception:
            self._terminate(client)
            if miner_process is not None:
                self._terminate(miner_process)
            raise

    def _wait_for_pool(
        self,
        host: str,
        port: int,
        *,
        attempts: int,
        delay: float,
        client: Process,
    ) -> None:
        for attempt in range(1, attempts + 1):
            try:
                with socket.create_connection((host, port), timeout=1):
                    return
            except OSError:
                if client.poll() is not None:
                    raise DirectRunError("GOST client exited before its port became ready")
                if attempt < attempts:
                    self._sleep(delay)
        raise DirectRunError(
            f"{host}:{port} is not ready after {attempts} attempts"
        )

    def _wait_for_exit(
        self,
        client: Process,
        miner: Process,
        *,
        active_pool: str,
        active_miner: str,
    ) -> DirectRunResult:
        while True:
            client_code = client.poll()
            miner_code = miner.poll()
            if miner_code is not None:
                if client_code is None:
                    self._terminate(client)
                return DirectRunResult(
                    returncode=miner_code,
                    active_pool=active_pool,
                    active_miner=active_miner,
                    client_pid=client.pid,
                    miner_pid=miner.pid,
                    message="Miner exited",
                )
            if client_code is not None:
                self._terminate(miner)
                return DirectRunResult(
                    returncode=client_code or 1,
                    active_pool=active_pool,
                    active_miner=active_miner,
                    client_pid=client.pid,
                    miner_pid=miner.pid,
                    message="Tunnel exited before miner",
                )
            self._sleep(0.2)

    def _terminate(self, process: Process) -> None:
        if process.poll() is not None:
            return
        try:
            os.kill(process.pid, 15)
        except OSError:
            return
        for _ in range(25):
            if process.poll() is not None:
                return
            self._sleep(0.1)
        try:
            os.kill(process.pid, 9)
        except OSError:
            pass

    @staticmethod
    def _require_port_available(host: str, port: int) -> None:
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind((host, port))
            except OSError as exc:
                raise DirectRunError(
                    f"Configured local port {host}:{port} is already in use"
                ) from exc
