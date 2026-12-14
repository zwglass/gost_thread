"""Local command-line interface for GOST Thread.

The CLI is a transport adapter over ``base_apis``. It performs argument
parsing and output formatting only, so the same operations can later be called
by an HTTP adapter without duplicating business logic.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from gost_thread import __version__
from gost_thread.base_apis.baseapi_config_update import update_config
from gost_thread.base_apis.baseapi_gateway_bootstrap import (
    ensure_gateway_enrollment_code,
)
from gost_thread.base_apis.baseapi_install_gost import (
    BaseApiInstallGost,
    GostInstallError,
    GostRole,
    install_gost,
)
from gost_thread.base_apis.baseapi_install_miners import (
    BaseApiInstallMiners,
    MinerInstallPhase,
    MinerInstallProgress,
    MinerInstallError,
)
from gost_thread.base_apis.baseapi_manage_services import manage_service
from gost_thread.base_apis.baseapi_node_runtime import (
    GATEWAY_API_SERVICE,
    BaseApiNodeRuntime,
    ensure_node_enrollment,
)
from gost_thread.base_apis.baseapi_profiles import validate_profile_names
from gost_thread.base_apis.baseapi_run_direct import (
    BaseApiRunDirect,
    DirectRunError,
)
from gost_thread.base_apis.baseapi_service_control import (
    DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS,
    MinerServiceControlError,
)
from gost_thread.base_apis.baseapi_start_miners import BaseApiStartMiners
from gost_thread.base_apis.baseapi_status import (
    DEFAULT_SERVICE_NAMES,
    GOST_CLIENT_SERVICE,
    GOST_SERVER_SERVICE,
    MINER_SERVICE,
    format_mining_status,
    get_mining_status,
    query_service_status,
)
from gost_thread.base_apis.baseapi_stop_miners import stop_miner
from gost_thread.base_apis.baseapi_switch_profile import (
    BaseApiSwitchProfile,
    ProfileSwitchError,
    ProfileSummary,
    ProfileValidationResult,
)
from gost_thread.base_utils.config_store import CONFIG_FILE_MODE, ConfigStore
from gost_thread.base_utils.paths import PathLayout
from gost_thread.config import (
    APIConfig,
    ConfigError,
    load_app_config,
    load_miner_catalog,
    load_node_auth,
    load_runtime_state,
    node_auth_document,
    redact_document,
    validate_app_against_catalog,
)

GOST_SERVICES = (GOST_SERVER_SERVICE, GOST_CLIENT_SERVICE)


def _positive_float(value: str) -> float:
    number = float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("timeout must be greater than zero")
    return number


def _port(value: str) -> int:
    port = int(value)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def _layout(args: argparse.Namespace | None = None) -> PathLayout:
    """Return the one process-wide path layout used by the CLI."""

    layout = PathLayout.current()
    config_file = getattr(args, "config_file", None)
    if config_file:
        return layout.with_config_file(config_file)
    return layout


def _project_dir(args: argparse.Namespace | None = None) -> Path:
    return _layout(args).project_dir


def _runtime_config_dir(args: argparse.Namespace | None = None) -> Path:
    return _layout(args).config_dir


def _config_file(args: argparse.Namespace | None = None) -> Path:
    return _layout(args).config_file


def _copy_start_file(
    *,
    source_file: Path,
    destination_file: Path,
    mode: int,
) -> Path | None:
    """Replace a start configuration file when its source exists."""

    source = source_file
    if not source.is_file():
        return None

    destination = Path(destination_file)
    if source.resolve() == destination.resolve():
        return source

    temporary = destination.with_name(
        f".{destination.name}.{os.getpid()}.tmp"
    )
    try:
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary.write_bytes(source.read_bytes())
        temporary.chmod(mode)
        os.replace(temporary, destination)
    except OSError as exc:
        raise ConfigError(
            f"Unable to copy configuration file {source} "
            f"to {destination}: {exc}"
        ) from exc
    finally:
        temporary.unlink(missing_ok=True)
    return source


def _copy_project_config_files(layout: PathLayout) -> None:
    """Update project config, then synchronize runtime TOML configuration."""

    update_config(layout)
    _copy_start_file(
        source_file=layout.config_template_dir / "miners.toml",
        destination_file=layout.miners_catalog_file,
        mode=0o644,
    )


def _system_deployment_active(layout: PathLayout) -> bool:
    """Return whether the layout already represents a system deployment."""

    if layout.config_dir.is_dir():
        return True
    return any(
        (layout.systemd_dir / service).is_file()
        for service in (*GOST_SERVICES, MINER_SERVICE)
    )


def _run_config_sync_command(
    arguments: Sequence[str],
    *,
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(arguments),
        check=False,
        stdout=subprocess.PIPE,
        stderr=None,
        text=True,
        timeout=timeout,
    )


def _sync_user_config_to_system(
    source_layout: PathLayout,
    *,
    target_layout: PathLayout | None = None,
    timeout: float = 30.0,
    command_runner: (
        Callable[..., subprocess.CompletedProcess[str]] | None
    ) = None,
) -> tuple[Path, ...]:
    """Copy generated user TOML files into an active system deployment."""

    target = target_layout or PathLayout.system()
    if source_layout.scope.value == "system":
        return ()
    if (
        source_layout.config_dir.resolve(strict=False)
        == target.config_dir.resolve(strict=False)
    ):
        return ()
    if not _system_deployment_active(target):
        return ()

    prefix = (
        ()
        if getattr(os, "geteuid", lambda: 1)() == 0
        else ("sudo",)
    )
    runner = command_runner or _run_config_sync_command

    def run_sync(arguments: tuple[str, ...]) -> None:
        try:
            completed = runner(arguments, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise ConfigError(
                f"Timed out while synchronizing system configuration: "
                f"{arguments[0]}"
            ) from exc
        except OSError as exc:
            raise ConfigError(
                f"Unable to synchronize system configuration: {exc}"
            ) from exc
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).strip()
            suffix = f": {detail}" if detail else ""
            raise ConfigError(
                "Unable to synchronize system configuration"
                f"{suffix}"
            )

    run_sync(
        (
            *prefix,
            "install",
            "-d",
            "-m",
            "0755",
            str(target.config_dir),
        )
    )
    copied: list[Path] = []
    project_config = source_layout.config_template_dir / "config.toml"
    if project_config.is_file() or source_layout.config_file.is_file():

        def copy_config(source: Path, destination: Path) -> None:
            run_sync(
                (
                    *prefix,
                    "install",
                    "-m",
                    f"{CONFIG_FILE_MODE:04o}",
                    str(source),
                    str(destination),
                )
            )

        update_config(
            source_layout,
            target_layout=target,
            copy_file=copy_config,
        )
        copied.append(target.config_file)

    entries = tuple(
        entry
        for entry in (
            (
                source_layout.miners_catalog_file,
                target.miners_catalog_file,
                0o644,
            ),
            (
                source_layout.runtime_state_file,
                target.runtime_state_file,
                CONFIG_FILE_MODE,
            ),
        )
        if entry[0].is_file()
    )
    for source, destination, mode in entries:
        run_sync(
            (
                *prefix,
                "install",
                "-m",
                f"{mode:04o}",
                str(source),
                str(destination),
            )
        )
        copied.append(destination)
    return tuple(copied)


def _runtime_file(args: argparse.Namespace | None = None) -> Path:
    return _layout(args).runtime_state_file


def _miners_layout(args: argparse.Namespace | None = None) -> PathLayout:
    return _layout(args)


def _timeout(
    args: argparse.Namespace,
    default: float,
) -> float:
    configured = getattr(args, "timeout", None)
    return default if configured is None else configured


def _wants_json(args: argparse.Namespace) -> bool:
    return bool(
        getattr(args, "json", False)
        or getattr(args, "global_json", False)
    )


def _print_json(data: Any) -> None:
    print(
        json.dumps(
            {"ok": True, "data": data},
            ensure_ascii=False,
            indent=2,
        )
    )


def _print_error(args: argparse.Namespace, error: Exception) -> None:
    if _wants_json(args):
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": {
                        "type": type(error).__name__,
                        "message": str(error),
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    print(f"error: {error}", file=sys.stderr)


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    rendered = [
        tuple("" if item is None else str(item) for item in row)
        for row in rows
    ]
    widths = [
        max(len(header), *(len(row[index]) for row in rendered))
        if rendered
        else len(header)
        for index, header in enumerate(headers)
    ]
    lines = [
        "  ".join(
            header.ljust(widths[index])
            for index, header in enumerate(headers)
        )
    ]
    for row in rendered:
        lines.append(
            "  ".join(
                value.ljust(widths[index])
                for index, value in enumerate(row)
            ).rstrip()
        )
    return "\n".join(lines)


def _profile_summary_text(profile: ProfileSummary) -> str:
    return "\n".join(
        (
            f"Name: {profile.name}",
            f"Target: {profile.target_host}:{profile.target_port}",
            f"Default miner: {profile.default_miner}",
            f"Supported miners: {' '.join(profile.supported_miners)}",
        )
    )


def _profile_validation_text(result: ProfileValidationResult) -> str:
    lines = [
        f"Profiles: {len(result.profiles)}",
        f"Valid: {'yes' if result.valid else 'no'}",
    ]
    for issue in result.issues:
        lines.append(
            f"{issue.profile}.{issue.field}: {issue.message}"
        )
    return "\n".join(lines)


def _profile_result_data(result: Any) -> dict[str, Any]:
    """Return profile switch metadata without exposing miner arguments."""

    return {
        "pool": result.pool,
        "miner": result.miner,
        "target_host": result.target_host,
        "target_port": result.target_port,
        "local_forward": result.local_forward,
        "miner_bin": result.miner_bin,
        "miner_workdir": result.miner_workdir,
        "miner_args_count": len(result.miner_args),
        "client_config_file": str(result.client_config_file),
        "miner_config_file": str(result.miner_config_file),
        "restored_profile_values": list(result.restored_profile_values),
        "krig_redirect_action": result.krig_redirect_action,
        "services_restarted": list(result.services_restarted),
        "restored_config_files": [
            str(path) for path in result.restored_config_files
        ],
        "succeeded": result.succeeded,
    }


def _add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        help="print a machine-readable JSON response",
    )
    parser.add_argument(
        "--systemctl",
        help="override the systemctl command",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_float,
        help="operation timeout in seconds",
    )
    parser.add_argument(
        "--no-sudo",
        action="store_true",
        help="do not prefix service-control commands with sudo",
    )
    parser.add_argument(
        "--config",
        dest="config_file",
        help="use an explicit TOML configuration file",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gost-thread",
        description="Manage GOST Thread from the local machine.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--json",
        dest="global_json",
        action="store_true",
        help="print a machine-readable JSON response",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    install = commands.add_parser(
        "install",
        help="install all components using the automatic path layout",
    )
    _add_common_options(install)
    _add_miner_selection(install)
    install.add_argument(
        "--role",
        choices=tuple(role.value for role in GostRole),
        default=GostRole.BOTH.value,
    )
    install.add_argument(
        "--update",
        action="store_true",
        help="also update installed GitHub-managed miners",
    )
    install.add_argument(
        "--no-systemd",
        action="store_true",
        help="install configuration and miners without systemd units",
    )
    install.add_argument(
        "--no-progress",
        action="store_true",
        help="disable live installation progress",
    )
    install.set_defaults(handler=_command_install)

    start = commands.add_parser(
        "start",
        help="start the configured miner service",
    )
    _add_common_options(start)
    _add_miner_start_options(start)
    start.set_defaults(handler=_command_miners_start)

    stop = commands.add_parser(
        "stop",
        help="stop and disable the miner service",
    )
    _add_common_options(stop)
    stop.set_defaults(handler=_command_miners_stop)

    status = commands.add_parser(
        "status",
        help="query GOST and miner service status",
    )
    _add_common_options(status)
    status.add_argument(
        "--service",
        action="append",
        dest="services",
        help="systemd unit to query; may be repeated",
    )
    status.set_defaults(handler=_command_status)

    profiles = commands.add_parser(
        "profiles",
        aliases=("profile",),
        help="inspect or activate pool profiles",
    )
    profile_commands = profiles.add_subparsers(
        dest="profile_command",
        required=True,
    )

    profiles_list = profile_commands.add_parser(
        "list",
        help="list configured profiles",
    )
    _add_common_options(profiles_list)
    profiles_list.set_defaults(handler=_command_profiles_list)

    profiles_show = profile_commands.add_parser(
        "show",
        help="show one configured profile",
    )
    _add_common_options(profiles_show)
    profiles_show.add_argument("pool")
    profiles_show.set_defaults(handler=_command_profiles_show)

    profiles_validate = profile_commands.add_parser(
        "validate",
        help="validate profile metadata without changing files",
    )
    _add_common_options(profiles_validate)
    profiles_validate.set_defaults(handler=_command_profiles_validate)

    profiles_use = profile_commands.add_parser(
        "use",
        aliases=("switch", "apply"),
        help="activate a pool/miner profile",
    )
    _add_common_options(profiles_use)
    profiles_use.add_argument("pool")
    profiles_use.add_argument("--miner", help="compatible miner name")
    profiles_use.add_argument(
        "--miner-arg",
        action="append",
        default=[],
        help="literal extra miner argument; may be repeated",
    )
    restart_group = profiles_use.add_mutually_exclusive_group()
    restart_group.add_argument(
        "--restart",
        dest="restart_services",
        action="store_true",
        help="restart installed GOST client and miner services",
    )
    restart_group.add_argument(
        "--no-restart",
        dest="restart_services",
        action="store_false",
        help="update runtime configs without restarting services",
    )
    profiles_use.set_defaults(
        handler=_command_profiles_use,
        restart_services=None,
    )

    miners = commands.add_parser(
        "miners",
        aliases=("miner",),
        help="inspect, install, update, start, or stop miners",
    )
    miner_commands = miners.add_subparsers(
        dest="miner_command",
        required=True,
    )
    miner_status = miner_commands.add_parser(
        "status",
        help="show installed miner paths and versions",
    )
    _add_common_options(miner_status)
    _add_miner_selection(miner_status)
    miner_status.set_defaults(handler=_command_miners_status)

    miner_install = miner_commands.add_parser(
        "install",
        help="install missing miners",
    )
    _add_common_options(miner_install)
    _add_miner_selection(miner_install)
    miner_install.add_argument(
        "--update",
        action="store_true",
        help="also update installed GitHub-managed miners",
    )
    miner_install.add_argument(
        "--install-service",
        action="store_true",
        help="install and enable the TOML-based pearl-miner.service",
    )
    miner_install.add_argument(
        "--no-progress",
        action="store_true",
        help="disable live installation progress",
    )
    miner_install.set_defaults(handler=_command_miners_install)

    miner_update = miner_commands.add_parser(
        "update",
        help="explicitly update installed miners",
    )
    _add_common_options(miner_update)
    _add_miner_selection(miner_update)
    miner_update.add_argument(
        "--no-progress",
        action="store_true",
        help="disable live installation progress",
    )
    miner_update.set_defaults(handler=_command_miners_update)

    miner_start = miner_commands.add_parser(
        "start",
        help="prepare the GOST client and start the miner",
    )
    _add_common_options(miner_start)
    _add_miner_start_options(miner_start)
    miner_start.set_defaults(handler=_command_miners_start)

    miner_stop = miner_commands.add_parser(
        "stop",
        help="stop and disable the miner service",
    )
    _add_common_options(miner_stop)
    miner_stop.set_defaults(handler=_command_miners_stop)

    services = commands.add_parser(
        "services",
        aliases=("service",),
        help="install or control GOST systemd services",
    )
    service_commands = services.add_subparsers(
        dest="service_command",
        required=True,
    )
    services_install = service_commands.add_parser(
        "install",
        help="install GOST configs and systemd units",
    )
    _add_common_options(services_install)
    services_install.add_argument(
        "--role",
        choices=tuple(role.value for role in GostRole),
        default=GostRole.BOTH.value,
    )
    services_install.add_argument(
        "--no-systemd",
        action="store_true",
        help="install configuration only",
    )
    services_install.set_defaults(handler=_command_services_install)

    services_status = service_commands.add_parser(
        "status",
        help="query GOST server and client status",
    )
    _add_common_options(services_status)
    services_status.set_defaults(handler=_command_services_status)

    services_exec = service_commands.add_parser(
        "exec",
        help=argparse.SUPPRESS,
    )
    _add_common_options(services_exec)
    services_exec.add_argument(
        "target",
        choices=("gost-server", "gost-client", "pearl-miner"),
    )
    services_exec.set_defaults(handler=_command_services_exec)

    services_wait = service_commands.add_parser(
        "wait-miner-pool",
        help=argparse.SUPPRESS,
    )
    _add_common_options(services_wait)
    services_wait.add_argument(
        "--attempts",
        type=int,
        default=60,
    )
    services_wait.add_argument(
        "--delay",
        type=float,
        default=1.0,
    )
    services_wait.set_defaults(handler=_command_services_wait_miner_pool)

    for action in ("start", "stop", "restart"):
        service_action = service_commands.add_parser(
            action,
            help=f"{action} a GOST service",
        )
        _add_common_options(service_action)
        service_action.add_argument(
            "service",
            nargs="?",
            choices=(*GOST_SERVICES, "all"),
            default=GOST_CLIENT_SERVICE,
        )
        service_action.set_defaults(
            handler=_command_services_action,
            action=action,
        )

    api = commands.add_parser(
        "api",
        help="run the local HTTP API server",
    )
    api_commands = api.add_subparsers(dest="api_command", required=True)
    api_serve = api_commands.add_parser(
        "serve",
        help="start the FastAPI/Uvicorn server",
    )
    _add_common_options(api_serve)
    api_serve.add_argument(
        "--host",
        help="override the configured bind address",
    )
    api_serve.add_argument(
        "--port",
        type=_port,
        help="override the configured bind port",
    )
    api_serve.add_argument(
        "--log-level",
        choices=("critical", "error", "warning", "info", "debug", "trace"),
        help="override the configured Uvicorn log level",
    )
    api_serve.add_argument(
        "--ssl-certfile",
        help="override [api].ssl_certfile for direct HTTPS",
    )
    api_serve.add_argument(
        "--ssl-keyfile",
        help="override [api].ssl_keyfile for direct HTTPS",
    )
    api_mode = api_serve.add_mutually_exclusive_group()
    api_mode.add_argument(
        "--node",
        dest="api_role",
        action="store_const",
        const="node",
        help="run the node API from api.node",
    )
    api_mode.add_argument(
        "--gateway",
        dest="api_role",
        action="store_const",
        const="gateway",
        help="run the gateway API from api.gateway",
    )
    api_mode.add_argument(
        "--standalone",
        dest="api_role",
        action="store_const",
        const="standalone",
        help="run the local standalone API",
    )
    access_log = api_serve.add_mutually_exclusive_group()
    access_log.add_argument(
        "--access-log",
        dest="access_log",
        action="store_true",
        help="enable Uvicorn request access logs",
    )
    access_log.add_argument(
        "--no-access-log",
        dest="access_log",
        action="store_false",
        help="disable Uvicorn request access logs",
    )
    api_serve.set_defaults(access_log=None)
    api_serve.set_defaults(handler=_command_api_serve)

    for action in ("start", "stop"):
        api_action = api_commands.add_parser(
            action,
            help=f"{action} one or both API services",
        )
        _add_common_options(api_action)
        api_action.add_argument(
            "target",
            nargs="?",
            choices=("node", "gateway", "all"),
            default="all",
        )
        api_action.set_defaults(
            handler=_command_api_action,
            api_action=action,
        )

    api_status = api_commands.add_parser(
        "status",
        help="query node and gateway API service status",
    )
    _add_common_options(api_status)
    api_status.set_defaults(handler=_command_api_status)

    gateway = commands.add_parser(
        "gateway",
        help="enroll this computer with an identity API gateway",
    )
    gateway_commands = gateway.add_subparsers(
        dest="gateway_command",
        required=True,
    )
    gateway_enroll = gateway_commands.add_parser(
        "enroll",
        help="manually enroll a node with a shared or compatibility code",
    )
    gateway_enroll.add_argument(
        "--json",
        action="store_true",
        help="print a machine-readable JSON response",
    )
    gateway_enroll.add_argument(
        "--gateway",
        help="override [api.gateway].url",
    )
    gateway_enroll.add_argument(
        "--code",
        required=True,
        help="one-time enrollment code",
    )
    gateway_enroll.add_argument(
        "--name",
        default=socket.gethostname(),
        help="display name for this node",
    )
    gateway_enroll.add_argument(
        "--endpoint",
        required=True,
        help="HTTP API URL reachable by the gateway",
    )
    gateway_enroll.set_defaults(handler=_command_gateway_enroll)

    gateway_serve = gateway_commands.add_parser(
        "serve",
        help="start the gateway API in the foreground",
    )
    _add_common_options(gateway_serve)
    gateway_serve.set_defaults(
        handler=_command_api_serve,
        api_role="gateway",
        host=None,
        port=None,
        log_level=None,
        ssl_certfile=None,
        ssl_keyfile=None,
        access_log=None,
    )

    node = commands.add_parser(
        "node",
        help="enroll or run this computer as a gateway node",
    )
    node_commands = node.add_subparsers(
        dest="node_command",
        required=True,
    )
    node_enroll = node_commands.add_parser(
        "enroll",
        help="enroll or refresh node credentials",
    )
    _add_common_options(node_enroll)
    node_enroll.add_argument(
        "--name",
        help="display name shown by the gateway",
    )
    node_enroll.set_defaults(handler=_command_node_enroll)

    node_serve = node_commands.add_parser(
        "serve",
        help="start the node API in the foreground",
    )
    _add_common_options(node_serve)
    node_serve.set_defaults(
        handler=_command_api_serve,
        api_role="node",
        host=None,
        port=None,
        log_level=None,
        ssl_certfile=None,
        ssl_keyfile=None,
        access_log=None,
    )

    node_up = node_commands.add_parser(
        "up",
        help="enroll, start the node API, and optionally start the miner",
    )
    _add_common_options(node_up)
    _add_miner_start_options(node_up)
    node_up.set_defaults(handler=_command_node_up)

    config = commands.add_parser(
        "config",
        help="validate, show, or migrate TOML configuration",
    )
    config_commands = config.add_subparsers(
        dest="config_command",
        required=True,
    )
    config_validate = config_commands.add_parser(
        "validate",
        help="validate TOML configuration without changing files",
    )
    _add_common_options(config_validate)
    config_validate.set_defaults(handler=_command_config_validate)

    config_show = config_commands.add_parser(
        "show",
        help="show configuration with sensitive values redacted",
    )
    _add_common_options(config_show)
    config_show.set_defaults(handler=_command_config_show)

    config_migrate = config_commands.add_parser(
        "migrate",
        help="migrate configuration to the current schema",
    )
    _add_common_options(config_migrate)
    config_migrate.set_defaults(handler=_command_config_migrate)

    run = commands.add_parser(
        "run",
        help="run isolated foreground processes",
    )
    run_commands = run.add_subparsers(dest="run_command", required=True)
    run_direct = run_commands.add_parser(
        "direct",
        help="run one GOST client and miner in the foreground",
    )
    _add_common_options(run_direct)
    run_direct.add_argument("--pool")
    run_direct.add_argument("--miner")
    run_direct.add_argument(
        "--miner-arg",
        action="append",
        default=[],
    )
    run_direct.add_argument(
        "--client-ready-attempts",
        type=int,
        default=60,
    )
    run_direct.add_argument(
        "--client-ready-delay",
        type=float,
        default=0.2,
    )
    run_direct.set_defaults(handler=_command_run_direct)

    return parser


def _add_miner_selection(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "miners",
        nargs="*",
        metavar="MINER",
        help="miner IDs; omit or use --all for every registered miner",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="select every registered miner",
    )


def _add_miner_start_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--pool", help="switch profile before starting")
    parser.add_argument("--miner", help="compatible miner name")
    parser.add_argument(
        "--miner-arg",
        action="append",
        default=[],
        help="literal extra miner argument; may be repeated",
    )


def _selected_miners(args: argparse.Namespace) -> tuple[str, ...] | None:
    requested = tuple(args.miners)
    if args.all and requested:
        raise ValueError("MINER arguments and --all cannot be used together")
    if args.all or not requested:
        return None
    return requested


def _command_status(args: argparse.Namespace) -> int:
    service_names = tuple(args.services) if args.services else DEFAULT_SERVICE_NAMES
    status = get_mining_status(
        service_names=service_names,
        systemctl_command=args.systemctl,
        timeout=_timeout(args, 5.0),
    )
    if _wants_json(args):
        _print_json(status.to_dict())
    else:
        print(format_mining_status(status))
    if args.services:
        return 0 if all(service.is_running for service in status.services) else 1
    return 0 if status.mining_running else 1


def _profile_api(args: argparse.Namespace) -> BaseApiSwitchProfile:
    return BaseApiSwitchProfile(
        config_dir=_runtime_config_dir(args),
        project_dir=_project_dir(args),
        runtime_file=_runtime_file(args),
        restart_services=getattr(args, "restart_services", None),
        systemctl_command=getattr(args, "systemctl", None),
    )


def _command_profiles_list(args: argparse.Namespace) -> int:
    profiles = _profile_api(args).list_profiles()
    data = [profile.to_dict() for profile in profiles]
    if _wants_json(args):
        _print_json(data)
    elif profiles:
        print(
            _table(
                ("NAME", "TARGET", "DEFAULT", "SUPPORTED"),
                [
                    (
                        profile.name,
                        f"{profile.target_host}:{profile.target_port}",
                        profile.default_miner,
                        " ".join(profile.supported_miners),
                    )
                    for profile in profiles
                ],
            )
        )
    else:
        print("No profiles configured.")
    return 0


def _command_profiles_show(args: argparse.Namespace) -> int:
    profile = _profile_api(args).get_profile(args.pool)
    if _wants_json(args):
        _print_json(profile.to_dict())
    else:
        print(_profile_summary_text(profile))
    return 0


def _command_profiles_validate(args: argparse.Namespace) -> int:
    result = _profile_api(args).validate_profiles()
    if _wants_json(args):
        _print_json(result.to_dict())
    else:
        print(_profile_validation_text(result))
    return 0 if result.valid else 1


def _command_profiles_use(args: argparse.Namespace) -> int:
    result = _profile_api(args).switch(
        args.pool,
        miner=args.miner,
        miner_args=args.miner_arg,
    )
    _sync_user_config_to_system(
        _layout(args),
        timeout=_timeout(args, 30.0),
    )
    if _wants_json(args):
        _print_json(_profile_result_data(result))
    else:
        print(f"Switched pool/miner: {result.pool}/{result.miner}")
        print(f"GOST target: {result.target_host}:{result.target_port}")
        print(f"Local forward: {result.local_forward}")
        print(f"Miner binary: {result.miner_bin}")
        print(f"Miner arguments: {len(result.miner_args)}")
        for service in result.services_restarted:
            print(f"Restarted: {service}")
        for path in result.restored_config_files:
            print(f"Restored missing config: {path}")
    return 0


def _command_miners_status(args: argparse.Namespace) -> int:
    selected = _selected_miners(args)
    installer = BaseApiInstallMiners(
        layout=_miners_layout(args),
        timeout=_timeout(args, 30.0),
    )
    miner_ids = installer.miner_ids if selected is None else selected
    miners = [
        installer.get_miner_path_info(miner_id)
        for miner_id in miner_ids
    ]
    if _wants_json(args):
        _print_json(
            {
                "miners_dir": str(installer.miners_dir),
                "miners": miners,
            }
        )
    else:
        print(
            _table(
                ("MINER", "STATE", "VERSION", "PATH"),
                [
                    (
                        miner["miner_id"],
                        "installed" if miner["executable"] else "missing",
                        miner["version"] or "-",
                        miner["path"],
                    )
                    for miner in miners
                ],
            )
        )
    return 0


def _format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


class _MinerProgressPrinter:
    """Render installer progress without affecting stdout or JSON output."""

    def __init__(self) -> None:
        self._total: int | None = None
        self._index = 0
        self._interactive = sys.stderr.isatty()
        self._download_line = ""
        self._download_bucket: int | None = None

    def set_total(self, total: int) -> None:
        self._total = max(total, 1)

    def __call__(self, progress: MinerInstallProgress) -> None:
        if progress.phase is MinerInstallPhase.CHECKING:
            self._finish_download()
            self._index += 1
            self._download_bucket = None
            self._print_line(
                f"{self._prefix(progress.miner_id)} checking"
            )
            return

        if progress.phase is MinerInstallPhase.DOWNLOADING:
            self._show_download(progress)
            return

        self._finish_download()
        phase_label = {
            MinerInstallPhase.RESOLVING: (
                progress.message or "resolving release"
            ),
            MinerInstallPhase.VERIFYING: (
                progress.message or "verifying download"
            ),
            MinerInstallPhase.INSTALLING: (
                progress.message or "installing"
            ),
            MinerInstallPhase.COMPLETED: (
                progress.message or "completed"
            ),
            MinerInstallPhase.FAILED: (
                progress.message or "failed"
            ),
        }.get(progress.phase)
        if phase_label:
            self._print_line(
                f"{self._prefix(progress.miner_id)} {phase_label}"
            )

    def _prefix(self, miner_id: str) -> str:
        total = "?" if self._total is None else str(self._total)
        return f"[{max(self._index, 1)}/{total}] {miner_id}:"

    def _show_download(self, progress: MinerInstallProgress) -> None:
        if progress.total_bytes is not None and progress.total_bytes > 0:
            percent = min(
                100,
                int(progress.downloaded_bytes * 100 / progress.total_bytes),
            )
            details = (
                f"{_format_bytes(progress.downloaded_bytes)} / "
                f"{_format_bytes(progress.total_bytes)} ({percent}%)"
            )
            bucket = percent // 25
        else:
            details = (
                f"{_format_bytes(progress.downloaded_bytes)} downloaded"
            )
            bucket = progress.downloaded_bytes // (16 * 1024 * 1024)
        if progress.attempt > 1:
            details += f" (attempt {progress.attempt})"
        line = f"{self._prefix(progress.miner_id)} downloading {details}"

        if self._interactive:
            padding = max(0, len(self._download_line) - len(line))
            print(
                f"\r{line}{' ' * padding}",
                end="",
                file=sys.stderr,
                flush=True,
            )
            self._download_line = line
            return
        if self._download_bucket != bucket:
            print(line, file=sys.stderr, flush=True)
            self._download_bucket = bucket

    def _finish_download(self) -> None:
        if self._interactive and self._download_line:
            print(file=sys.stderr, flush=True)
        self._download_line = ""
        self._download_bucket = None

    @staticmethod
    def _print_line(line: str) -> None:
        print(line, file=sys.stderr, flush=True)


def _run_miner_install(
    args: argparse.Namespace,
    *,
    update: bool,
    install_service: bool = False,
    emit: bool = True,
) -> int:
    selected = _selected_miners(args)
    layout = _miners_layout(args)
    _copy_project_config_files(layout)
    _sync_user_config_to_system(
        layout,
        timeout=_timeout(args, 30.0),
    )
    progress_printer: _MinerProgressPrinter | None = None
    progress_callback = None
    if not _wants_json(args) and not getattr(args, "no_progress", False):
        progress_printer = _MinerProgressPrinter()
        progress_callback = progress_printer
    installer = BaseApiInstallMiners(
        layout=layout,
        timeout=_timeout(args, 30.0),
        progress_callback=progress_callback,
    )
    selected_miners = installer.miner_ids if selected is None else selected
    if progress_printer is not None:
        progress_printer.set_total(len(selected_miners))
    results = installer.install_miners(selected_miners, update=update)
    data = [result.to_dict() for result in results]
    succeeded = all(result.succeeded for result in results)
    service_data: dict[str, Any] | None = None
    if succeeded and install_service:
        if progress_printer is not None:
            print("Installing and enabling systemd service...", file=sys.stderr)
        service_data = installer.install_service(
            systemd_dir=layout.systemd_dir,
            systemctl_command=args.systemctl,
            use_sudo=(
                False
                if args.no_sudo
                else layout.scope.value == "system"
                and getattr(os, "geteuid", lambda: 1)() != 0
            ),
            timeout=_timeout(args, 30.0),
        ).to_dict()
    if emit and _wants_json(args):
        payload: Any = data
        if service_data is not None:
            payload = {"miners": data, "service": service_data}
        _print_json(payload)
    elif emit:
        print(
            _table(
                ("MINER", "STATUS", "VERSION", "PATH"),
                [
                    (
                        result.miner_id,
                        result.status.value,
                        result.version or "-",
                        result.path,
                    )
                    for result in results
                ],
            )
        )
        for result in results:
            if result.error:
                print(
                    f"{result.miner_id}: {result.error}",
                    file=sys.stderr,
                )
        if service_data is not None:
            print(f"Installed service: {service_data['unit_file']}")
    return 0 if succeeded else 1


def _command_miners_install(args: argparse.Namespace) -> int:
    return _run_miner_install(
        args,
        update=args.update,
        install_service=args.install_service,
    )


def _command_install(args: argparse.Namespace) -> int:
    layout = _layout(args)
    _copy_project_config_files(layout)
    _sync_user_config_to_system(
        layout,
        timeout=_timeout(args, 30.0),
    )
    service_result = install_gost(
        role=args.role,
        no_systemd=args.no_systemd,
        config_dir=layout.config_dir,
        project_dir=layout.project_dir,
        template_dir=layout.config_template_dir,
        systemd_dir=layout.systemd_dir,
        systemd_template_dir=layout.systemd_template_dir,
        systemctl_command=args.systemctl,
        timeout=_timeout(args, 30.0),
    )
    miner_result = _run_miner_install(
        args,
        update=args.update,
        install_service=not args.no_systemd,
        emit=not _wants_json(args),
    )
    if miner_result != 0:
        return miner_result
    if _wants_json(args):
        _print_json(
            {
                "services": service_result.to_dict(),
                "miners": {
                    "status": "installed",
                    "directory": str(layout.miners_dir),
                },
            }
        )
    else:
        print(f"Configuration: {layout.config_dir}")
        print(f"Miners: {layout.miners_dir}")
        for service in service_result.enabled_services:
            print(f"Enabled: {service}")
    return 0


def _command_miners_update(args: argparse.Namespace) -> int:
    return _run_miner_install(args, update=True)


def _command_miners_start(args: argparse.Namespace) -> int:
    layout = _layout(args)
    if not getattr(args, "config_file", None):
        _copy_project_config_files(layout)
    config_file = layout.config_file
    config = load_app_config(config_file)
    use_sudo = (
        False
        if args.no_sudo
        else (
            config.api.use_sudo
            if config.api.use_sudo is not None
            else True
        )
    )
    result = BaseApiStartMiners(
        systemctl_command=args.systemctl,
        use_sudo=use_sudo,
        runtime_file=layout.runtime_state_file,
        config_dir=layout.config_dir,
        configuration_syncer=lambda: _sync_user_config_to_system(
            layout,
            timeout=_timeout(args, 30.0),
        ),
        timeout=_timeout(args, DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS),
    ).start_miner(
        pool=args.pool,
        miner=args.miner,
        miner_args=tuple(args.miner_arg),
    )
    if _wants_json(args):
        _print_json(result.to_dict())
    else:
        print(result.message)
        if result.error:
            print(f"error: {result.error}", file=sys.stderr)
    return 0 if result.succeeded else 1


def _command_miners_stop(args: argparse.Namespace) -> int:
    result = stop_miner(
        systemctl_command=args.systemctl,
        use_sudo=False if args.no_sudo else None,
        timeout=_timeout(args, DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS),
    )
    if _wants_json(args):
        _print_json(result.to_dict())
    else:
        print(result.message)
        if result.error:
            print(f"error: {result.error}", file=sys.stderr)
    return 0 if result.succeeded else 1


def _command_services_install(args: argparse.Namespace) -> int:
    layout = _layout(args)
    _copy_project_config_files(layout)
    result = install_gost(
        role=args.role,
        no_systemd=args.no_systemd,
        config_dir=layout.config_dir,
        project_dir=layout.project_dir,
        template_dir=layout.config_template_dir,
        systemd_dir=layout.systemd_dir,
        systemd_template_dir=layout.systemd_template_dir,
        systemctl_command=args.systemctl,
        timeout=_timeout(args, 30.0),
    )
    _sync_user_config_to_system(
        layout,
        timeout=_timeout(args, 30.0),
    )
    if _wants_json(args):
        _print_json(result.to_dict())
    else:
        print(f"Install status: {result.status.value}")
        print(f"Role: {result.role.value}")
        print(f"GOST binary: {result.gost_bin}")
        print(f"Config directory: {result.config_dir}")
        for service in result.enabled_services:
            print(f"Enabled: {service}")
        if result.warning:
            print(f"warning: {result.warning}", file=sys.stderr)
    return 0


def _command_services_status(args: argparse.Namespace) -> int:
    status = get_mining_status(
        service_names=GOST_SERVICES,
        systemctl_command=args.systemctl,
        timeout=_timeout(args, 5.0),
    )
    if _wants_json(args):
        _print_json(status.to_dict())
    else:
        print(format_mining_status(status))
    return 0 if all(service.is_running for service in status.services) else 1


def _command_services_action(args: argparse.Namespace) -> int:
    services = GOST_SERVICES if args.service == "all" else (args.service,)
    results = [
        manage_service(
            service,
            args.action,
            systemctl_command=args.systemctl,
            use_sudo=False if args.no_sudo else None,
            timeout=_timeout(
                args,
                DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS,
            ),
        )
        for service in services
    ]
    data = [result.to_dict() for result in results]
    if _wants_json(args):
        _print_json(data)
    else:
        for result in results:
            print(result.message)
            if result.error:
                print(f"error: {result.error}", file=sys.stderr)
    return 0 if all(result.succeeded for result in results) else 1


def _command_services_exec(args: argparse.Namespace) -> int:
    config = load_app_config(_config_file(args))
    if args.target == "gost-server":
        gost_bin = BaseApiInstallGost(
            config_dir=_runtime_config_dir(args),
            project_dir=_project_dir(args),
            template_dir=_layout(args).config_template_dir,
            environ=os.environ,
            require_root=False,
        ).get_gost_bin_path()
        executable = str(gost_bin)
        arguments = [executable, f"-L={config.server.listen}"]
        environment = os.environ.copy()
    elif args.target == "gost-client":
        runtime_path = _runtime_file(args)
        if not runtime_path.is_file():
            raise ConfigError(
                f"Runtime state not found: {runtime_path}; "
                "run profiles use or miners start first"
            )
        runtime = load_runtime_state(runtime_path)
        if (
            not runtime.client_local_forward
            or not runtime.client_remote_relay
        ):
            raise ConfigError(
                f"{runtime_path} is missing generated client endpoints; "
                "run profiles use or miners start again"
            )
        gost_bin = BaseApiInstallGost(
            config_dir=_runtime_config_dir(args),
            project_dir=_project_dir(args),
            template_dir=_layout(args).config_template_dir,
            environ=os.environ,
            require_root=False,
        ).get_gost_bin_path()
        executable = str(gost_bin)
        arguments = [
            executable,
            f"-L={runtime.client_local_forward}",
            f"-F={runtime.client_remote_relay}",
        ]
        environment = os.environ.copy()
    else:
        runtime = load_runtime_state(_runtime_file(args))
        installer = BaseApiInstallMiners(
            layout=_miners_layout(args),
        )
        executable = str(installer.get_miner_path(runtime.active_miner))
        arguments = [executable, *runtime.miner_args]
        environment = os.environ.copy()
        os.chdir(installer.get_miner_workdir(runtime.active_miner))

    os.execvpe(executable, arguments, environment)
    return 0


def _command_services_wait_miner_pool(args: argparse.Namespace) -> int:
    if args.attempts < 1:
        raise ValueError("attempts must be at least one")
    if args.delay < 0:
        raise ValueError("delay must not be negative")
    runtime = load_runtime_state(_runtime_file(args))
    from gost_thread.base_apis.baseapi_service_control import parse_pool_address

    host, port = parse_pool_address(runtime.miner_pool)
    last_error: OSError | None = None
    for attempt in range(1, args.attempts + 1):
        try:
            with socket.create_connection((host, port), timeout=1):
                return 0
        except OSError as exc:
            last_error = exc
            if attempt < args.attempts:
                time.sleep(args.delay)
    raise OSError(
        f"{host}:{port} is not ready after {args.attempts} attempts: "
        f"{last_error}"
    )


def _config_relative_path(value: str, config_dir: Path) -> str:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = config_dir / path
    return str(path.resolve(strict=False))


def _command_api_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from gost_thread.http_api import APISettings, create_app
    from gost_thread.http_api.settings import APIRole

    path_layout = _layout(args)
    if not getattr(args, "config_file", None):
        _copy_project_config_files(path_layout)
    config_file = path_layout.config_file
    config = load_app_config(config_file)
    selected_role = _select_api_role(config.api, args)
    if (
        selected_role is APIRole.GATEWAY
        and not config.api.enrollment.code.strip()
        and not config.api.gateway.enrollment_code.strip()
    ):
        update_config(
            path_layout,
            project_config=(
                path_layout.config_file
                if getattr(args, "config_file", None)
                else None
            ),
            mutation=ensure_gateway_enrollment_code,
        )
        config = load_app_config(config_file)
    api_config = config.api
    node_auth = None
    if selected_role is APIRole.NODE:
        if not path_layout.node_auth_file.is_file():
            raise ValueError(
                f"node role requires node credentials at "
                f"{path_layout.node_auth_file}"
            )
        node_auth = load_node_auth(path_layout.node_auth_file)
    settings = APISettings.from_config(
        api_config,
        node_auth=node_auth,
        role=selected_role,
        config_dir=path_layout.config_dir,
        project_dir=path_layout.project_dir,
        systemd_dir=path_layout.systemd_dir,
        miners_dir=path_layout.miners_dir,
        scope=path_layout.scope,
        systemctl_command=args.systemctl,
        use_sudo=False if args.no_sudo else None,
        timeout=args.timeout,
        layout=path_layout,
    )
    host = args.host or settings.host
    port = args.port or settings.port
    log_level = args.log_level or api_config.log_level
    access_log = (
        api_config.access_log
        if args.access_log is None
        else args.access_log
    )
    ssl_certfile = (args.ssl_certfile or settings.ssl_certfile).strip()
    ssl_keyfile = (args.ssl_keyfile or settings.ssl_keyfile).strip()
    if bool(ssl_certfile) != bool(ssl_keyfile):
        raise ValueError(
            "ssl-certfile and ssl-keyfile must be configured together"
        )
    if ssl_certfile:
        ssl_certfile = _config_relative_path(
            ssl_certfile,
            path_layout.config_dir,
        )
        ssl_keyfile = _config_relative_path(
            ssl_keyfile,
            path_layout.config_dir,
        )
    has_remote_identity = (
        settings.role is APIRole.GATEWAY
        and settings.oidc_issuer is not None
        and settings.oidc_audience is not None
    ) or (
        settings.role is APIRole.NODE
        and settings.node_id is not None
        and settings.node_signing_key is not None
    )
    if (
        host not in {"127.0.0.1", "::1", "localhost"}
        and settings.api_token is None
        and not has_remote_identity
    ):
        raise ValueError(
            "remote API binding requires OIDC gateway configuration, "
            "node enrollment, or api.api_token"
        )
    uvicorn_options: dict[str, Any] = {
        "host": host,
        "port": port,
        "log_level": log_level,
        "access_log": access_log,
    }
    if ssl_certfile:
        uvicorn_options.update(
            ssl_certfile=ssl_certfile,
            ssl_keyfile=ssl_keyfile,
        )
    uvicorn.run(create_app(settings), **uvicorn_options)
    return 0


def _select_api_role(
    api_config: APIConfig,
    args: argparse.Namespace,
):
    from gost_thread.http_api.settings import APIRole

    requested = getattr(args, "api_role", None)
    if requested:
        return APIRole(requested)
    enabled: list[APIRole] = []
    if api_config.node.enabled or api_config.role == "node":
        enabled.append(APIRole.NODE)
    if api_config.gateway.enabled or api_config.role == "gateway":
        enabled.append(APIRole.GATEWAY)
    if not enabled:
        return APIRole.STANDALONE
    if len(enabled) > 1:
        raise ValueError(
            "both api.node and api.gateway are enabled; use "
            "`api serve --node` or `api serve --gateway`"
        )
    return enabled[0]


def _api_roles_from_target(
    config: APIConfig,
    target: str,
) -> tuple[str, ...]:
    if target in {"node", "gateway"}:
        return (target,)
    roles: list[str] = []
    if config.node.enabled or config.role == "node":
        roles.append("node")
    if config.gateway.enabled or config.role == "gateway":
        roles.append("gateway")
    if not roles:
        raise ValueError(
            "neither api.node nor api.gateway is enabled"
        )
    return tuple(roles)


def _api_service_runtime(
    *,
    role: str,
    config: APIConfig,
    layout: PathLayout,
    args: argparse.Namespace,
) -> BaseApiNodeRuntime:
    import ssl

    import httpx

    if role == "gateway":
        host = config.gateway.host
        port = config.gateway.port
        certfile = config.gateway.ssl_certfile
        keyfile = config.gateway.ssl_keyfile
        template = GATEWAY_API_SERVICE
        service = GATEWAY_API_SERVICE
    else:
        host = config.node.host
        port = config.node.port
        certfile = config.node.ssl_certfile
        keyfile = config.node.ssl_keyfile
        template = "gost-thread-api.service"
        service = "gost-thread-api.service"
    selected_certfile = Path(certfile).expanduser()
    if certfile and not selected_certfile.is_absolute():
        selected_certfile = layout.config_dir / selected_certfile

    def health_probe(url: str) -> bool:
        try:
            if certfile:
                context = ssl.create_default_context(
                    cafile=str(selected_certfile)
                )
                response = httpx.get(
                    url,
                    timeout=2,
                    follow_redirects=False,
                    verify=context,
                )
            else:
                response = httpx.get(
                    url,
                    timeout=2,
                    follow_redirects=False,
                )
        except (OSError, httpx.HTTPError):
            return False
        return response.status_code == 200

    use_sudo = (
        False
        if getattr(args, "no_sudo", False)
        else (
            config.use_sudo
            if config.use_sudo is not None
            else True
        )
    )
    return BaseApiNodeRuntime(
        config_dir=layout.config_dir,
        config_file=layout.config_file,
        project_dir=layout.project_dir,
        api_host=host,
        api_port=port,
        scope=layout.scope.value,
        systemd_dir=layout.systemd_dir,
        systemctl_command=getattr(args, "systemctl", None),
        use_sudo=use_sudo,
        timeout=getattr(args, "timeout", None) or 30.0,
        service_name=service,
        service_template=template,
        health_scheme=(
            "https" if certfile and keyfile else "http"
        ),
        refresh_service=bool(getattr(args, "config_file", None)),
        health_probe=health_probe,
    )


def _command_api_action(args: argparse.Namespace) -> int:
    layout = _layout(args)
    if not getattr(args, "config_file", None):
        _copy_project_config_files(layout)
    config = load_app_config(layout.config_file)
    roles = _api_roles_from_target(config.api, args.target)
    failures: list[str] = []
    for role in roles:
        if role == "gateway":
            if not config.api.enrollment.code.strip():
                update_config(
                    layout,
                    project_config=(
                        layout.config_file
                        if getattr(args, "config_file", None)
                        else None
                    ),
                    mutation=ensure_gateway_enrollment_code,
                )
                config = load_app_config(layout.config_file)
        runtime = _api_service_runtime(
            role=role,
            config=config.api,
            layout=layout,
            args=args,
        )
        error = (
            runtime.start_api()
            if getattr(args, "api_action") == "start"
            else runtime.stop_api()
        )
        if error:
            failures.append(error)
    if failures:
        print("; ".join(failures), file=sys.stderr)
        return 1
    print(
        f"{getattr(args, 'api_action').capitalize()} "
        f"API service(s): {', '.join(roles)}"
    )
    return 0


def _command_api_status(args: argparse.Namespace) -> int:
    layout = _layout(args)
    service_names = (
        "gost-thread-api.service",
        GATEWAY_API_SERVICE,
    )
    statuses = [
        query_service_status(
            name,
            systemctl_command=getattr(args, "systemctl", None),
            timeout=getattr(args, "timeout", None) or 10.0,
        )
        for name in service_names
    ]
    if _wants_json(args):
        _print_json([status.to_dict() for status in statuses])
    else:
        for status in statuses:
            pid = (
                f", pid={status.main_pid}"
                if status.main_pid is not None
                else ""
            )
            error = (
                f", error={status.query_error}"
                if status.query_error
                else ""
            )
            print(
                f"{status.name}: {status.active_state}/{status.sub_state} "
                f"(load={status.load_state}{pid}{error})"
            )
    return 0


def _command_gateway_enroll(args: argparse.Namespace) -> int:
    import ssl

    import httpx

    layout = _layout(args)
    config_file = layout.config_file
    config = load_app_config(config_file) if config_file.is_file() else None
    gateway_url = (
        args.gateway
        or (
            (
                config.api.node.gateway_url
                or config.api.gateway.url
            )
            if config is not None
            else ""
        )
        or ""
    ).strip().rstrip("/")
    if not gateway_url:
        raise ValueError(
            "--gateway or api.node.gateway_url in config.toml is required"
        )
    if not gateway_url.startswith(("http://", "https://")):
        raise ValueError("gateway URL must use http:// or https://")
    if "\n" in gateway_url or "\r" in gateway_url:
        raise ValueError("gateway URL must not contain a newline")
    endpoint = args.endpoint.strip().rstrip("/")
    node_auth_file = layout.node_auth_file
    verify: bool | ssl.SSLContext = True
    if config is not None and config.api.node.gateway_ca_bundle.strip():
        ca_path = Path(
            config.api.node.gateway_ca_bundle
        ).expanduser()
        if not ca_path.is_absolute():
            ca_path = layout.config_dir / ca_path
        verify = ssl.create_default_context(cafile=str(ca_path))
    try:
        response = httpx.post(
            f"{gateway_url}/api/v1/gateway/enroll",
            json={
                "code": args.code,
                "name": args.name,
                "endpoint": endpoint,
            },
            timeout=30,
            follow_redirects=False,
            verify=verify,
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        detail = ""
        if "response" in locals():
            try:
                detail = str(response.json().get("error", {}).get("message"))
            except ValueError:
                detail = response.text[:500]
        raise ValueError(
            f"gateway enrollment failed: {detail or exc}"
        ) from exc
    if not payload.get("ok"):
        error = payload.get("error") or {}
        raise ValueError(
            "gateway enrollment failed: "
            f"{error.get('message', 'unknown error')}"
        )
    data = payload["data"]
    node_id = str(data["node_id"])
    node_signing_key = str(data["node_signing_key"])
    enrolled_gateway_url = str(
        data.get("gateway_url") or gateway_url
    ).strip().rstrip("/")
    store = ConfigStore(
        config_file=node_auth_file,
        backup_dir=layout.backups_dir,
    )
    if store.exists():
        store.backup()
    store.write(
        node_auth_document(
            gateway_url=enrolled_gateway_url,
            node_id=node_id,
            signing_key=node_signing_key,
        )
    )
    result = {
        "node_id": node_id,
        "gateway_url": enrolled_gateway_url,
        "node_auth_file": str(node_auth_file),
        "credentials_file": str(node_auth_file),
    }
    if _wants_json(args):
        _print_json(result)
    else:
        print(f"Node enrolled: {node_id}")
        print(f"Gateway: {enrolled_gateway_url}")
        print(f"Node authentication: {node_auth_file}")
    return 0


def _command_node_enroll(args: argparse.Namespace) -> int:
    layout = _layout(args)
    if not getattr(args, "config_file", None):
        _copy_project_config_files(layout)
    config = load_app_config(layout.config_file)
    result = ensure_node_enrollment(
        config,
        config_dir=layout.config_dir,
        backup_dir=layout.backups_dir,
        name=getattr(args, "name", None),
    )
    if _wants_json(args):
        _print_json(
            {
                "node_id": result.node_id,
                "gateway_url": result.gateway_url,
                "node_auth_file": str(result.node_auth_file),
                "enrolled": result.enrolled,
            }
        )
    else:
        print(f"Node: {result.node_id}")
        print(f"Gateway: {result.gateway_url}")
        print(f"Node authentication: {result.node_auth_file}")
    return 0


def _command_node_up(args: argparse.Namespace) -> int:
    layout = _layout(args)
    if not getattr(args, "config_file", None):
        _copy_project_config_files(layout)
    config = load_app_config(layout.config_file)
    if not (config.api.node.enabled or config.api.role == "node"):
        raise ValueError("api.node.enabled must be true for `node up`")
    enrollment = ensure_node_enrollment(
        config,
        config_dir=layout.config_dir,
        backup_dir=layout.backups_dir,
    )
    runtime = _api_service_runtime(
        role="node",
        config=config.api,
        layout=layout,
        args=args,
    )
    error = runtime.start_api()
    if error:
        raise ValueError(error)
    if args.pool is not None or args.miner is not None or args.miner_arg:
        return _command_miners_start(args)
    if _wants_json(args):
        _print_json(
            {
                "node_id": enrollment.node_id,
                "enrolled": enrollment.enrolled,
                "api_started": True,
            }
        )
    else:
        print(f"Node API started for {enrollment.node_id}")
    return 0


def _command_config_validate(args: argparse.Namespace) -> int:
    layout = _layout(args)
    config_file = layout.config_file
    config = load_app_config(config_file)
    catalog = load_miner_catalog(layout.miners_catalog_file)
    validate_app_against_catalog(config, catalog)
    validate_profile_names(dict(config.profiles))
    loaded = [str(config_file), str(layout.miners_catalog_file)]
    node_auth_path = layout.node_auth_file
    if node_auth_path.is_file():
        load_node_auth(node_auth_path)
        loaded.append(str(node_auth_path))
    elif config.api.node.enabled or config.api.role == "node":
        raise ConfigError(
            f"node role requires node credentials at {node_auth_path}"
        )
    runtime_path = layout.runtime_state_file
    if runtime_path.is_file():
        load_runtime_state(runtime_path)
        loaded.append(str(runtime_path))
    data = {
        "valid": True,
        "loaded_files": loaded,
        "profiles": len(config.profiles),
        "miners": len(catalog.miners),
    }
    if _wants_json(args):
        _print_json(data)
    else:
        print("Configuration is valid.")
        print(f"Profiles: {data['profiles']}")
        print(f"Miners: {data['miners']}")
    return 0


def _command_config_show(args: argparse.Namespace) -> int:
    config = load_app_config(_layout(args).config_file)
    data = redact_document(config.document)
    if _wants_json(args):
        _print_json(data)
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def _command_config_migrate(args: argparse.Namespace) -> int:
    layout = _layout(args)
    result = update_config(
        layout,
        project_config=(
            layout.config_file
            if getattr(args, "config_file", None)
            else None
        ),
    )
    if result is None:
        raise ConfigError(
            f"configuration file not found: {layout.config_file}"
        )
    if _wants_json(args):
        _print_json(result.summary())
    else:
        print(f"Status: {result.status.value}")
        print(f"Configuration: {result.config_file}")
        print(
            f"Schema: {result.previous_version} -> "
            f"{result.current_version}"
        )
        if result.backup_file is not None:
            print(f"Backup: {result.backup_file}")
    return 0


def _command_run_direct(args: argparse.Namespace) -> int:
    layout = _layout(args)
    result = BaseApiRunDirect(
        config_dir=layout.config_dir,
        config_file=layout.config_file,
        miners_catalog_file=layout.miners_catalog_file,
        runtime_file=layout.runtime_state_file,
        layout=layout,
        project_dir=layout.project_dir,
        environ=os.environ,
    ).run(
        pool=args.pool,
        miner=args.miner,
        miner_args=tuple(args.miner_arg),
        client_ready_attempts=args.client_ready_attempts,
        client_ready_delay=args.client_ready_delay,
    )
    if _wants_json(args):
        _print_json(result.to_dict())
    else:
        print(result.message)
    return result.returncode


def main(argv: Sequence[str] | None = None) -> int:
    """Run the local CLI and return a stable process exit code."""

    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except (
        GostInstallError,
        MinerInstallError,
        MinerServiceControlError,
        ProfileSwitchError,
        DirectRunError,
        ConfigError,
        OSError,
        ValueError,
    ) as exc:
        if os.environ.get("GOST_THREAD_DEBUG") == "1":
            raise
        _print_error(args, exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
