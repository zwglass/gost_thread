"""Local command-line interface for GOST Thread.

The CLI is a transport adapter over ``base_apis``. It performs argument
parsing and output formatting only, so the same operations can later be called
by an HTTP adapter without duplicating business logic.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from gost_thread import __version__
from gost_thread.base_apis.baseapi_install_gost import (
    GostInstallError,
    GostRole,
    install_gost,
)
from gost_thread.base_apis.baseapi_install_miners import (
    MINER_IDS,
    BaseApiInstallMiners,
    MinerInstallError,
)
from gost_thread.base_apis.baseapi_manage_services import manage_service
from gost_thread.base_apis.baseapi_service_control import (
    MinerServiceControlError,
)
from gost_thread.base_apis.baseapi_start_miners import start_miner
from gost_thread.base_apis.baseapi_status import (
    DEFAULT_SERVICE_NAMES,
    GOST_CLIENT_SERVICE,
    GOST_SERVER_SERVICE,
    format_mining_status,
    get_mining_status,
)
from gost_thread.base_apis.baseapi_stop_miners import stop_miner
from gost_thread.base_apis.baseapi_switch_profile import (
    BaseApiSwitchProfile,
    ProfileSwitchError,
    ProfileSummary,
    ProfileValidationResult,
)
from gost_thread.base_utils.paths import PathLayout

DEPLOYMENT_CONFIG_DIR = Path("/etc/gost-thread")
GOST_SERVICES = (GOST_SERVER_SERVICE, GOST_CLIENT_SERVICE)


def _absolute_path(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve(strict=False)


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


def _project_dir(args: argparse.Namespace) -> Path:
    configured = getattr(args, "project_dir", None)
    if configured is not None:
        return configured
    environment = os.environ.get("GOST_THREAD_PROJECT_DIR")
    if environment:
        return _absolute_path(environment)

    candidates = [
        Path.cwd(),
        Path(__file__).resolve().parents[2],
        *Path.cwd().resolve().parents,
    ]
    for candidate in candidates:
        if (
            (candidate / "configs").is_dir()
            and (candidate / "systemd").is_dir()
        ):
            return candidate
    return Path(__file__).resolve().parents[2]


def _runtime_config_dir(args: argparse.Namespace) -> Path:
    configured = getattr(args, "config_dir", None)
    if configured is not None:
        return configured
    environment = os.environ.get("GOST_THREAD_CONFIG_DIR")
    if environment:
        return _absolute_path(environment)

    project = _project_dir(args)
    if (project / ".git").exists() and (project / "configs").is_dir():
        return project / "configs"
    return DEPLOYMENT_CONFIG_DIR


def _deployment_config_dir(args: argparse.Namespace) -> Path:
    configured = getattr(args, "config_dir", None)
    if configured is not None:
        return configured
    environment = os.environ.get("GOST_THREAD_CONFIG_DIR")
    if environment:
        return _absolute_path(environment)
    return DEPLOYMENT_CONFIG_DIR


def _miners_layout(args: argparse.Namespace) -> PathLayout:
    layout = PathLayout.from_environment(scope=args.scope)
    configured_dir = getattr(args, "miners_dir", None)
    config_dir = getattr(args, "config_dir", None)
    if configured_dir is None and config_dir is None:
        return layout
    return PathLayout(
        scope=layout.scope,
        config_dir=config_dir or layout.config_dir,
        data_dir=layout.data_dir,
        cache_dir=layout.cache_dir,
        state_dir=layout.state_dir,
        log_dir=layout.log_dir,
        runtime_dir=layout.runtime_dir,
        miners_dir=configured_dir or layout.miners_dir,
    )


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
        "--config-dir",
        type=_absolute_path,
        help="override the directory containing client.env and profiles.env",
    )
    parser.add_argument(
        "--project-dir",
        type=_absolute_path,
        help="override the project root containing configs/ and systemd/",
    )
    parser.add_argument(
        "--systemctl",
        help="systemctl command; defaults to $GOST_THREAD_SYSTEMCTL",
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
    miner_status.add_argument(
        "--miners-dir",
        type=_absolute_path,
        help="override the miner installation root",
    )
    miner_status.add_argument(
        "--scope",
        choices=("user", "system"),
        help="select platformdirs user or system paths",
    )
    miner_status.set_defaults(handler=_command_miners_status)

    miner_install = miner_commands.add_parser(
        "install",
        help="install missing miners",
    )
    _add_common_options(miner_install)
    _add_miner_selection(miner_install)
    miner_install.add_argument(
        "--miners-dir",
        type=_absolute_path,
        help="override the miner installation root",
    )
    miner_install.add_argument(
        "--scope",
        choices=("user", "system"),
        help="select platformdirs user or system paths",
    )
    miner_install.add_argument(
        "--update",
        action="store_true",
        help="also update installed GitHub-managed miners",
    )
    miner_install.set_defaults(handler=_command_miners_install)

    miner_update = miner_commands.add_parser(
        "update",
        help="explicitly update installed miners",
    )
    _add_common_options(miner_update)
    _add_miner_selection(miner_update)
    miner_update.add_argument(
        "--miners-dir",
        type=_absolute_path,
        help="override the miner installation root",
    )
    miner_update.add_argument(
        "--scope",
        choices=("user", "system"),
        help="select platformdirs user or system paths",
    )
    miner_update.set_defaults(handler=_command_miners_update)

    miner_start = miner_commands.add_parser(
        "start",
        help="prepare the GOST client and start the miner",
    )
    _add_common_options(miner_start)
    miner_start.add_argument("--pool", help="switch profile before starting")
    miner_start.add_argument("--miner", help="compatible miner name")
    miner_start.add_argument(
        "--miner-arg",
        action="append",
        default=[],
        help="literal extra miner argument; may be repeated",
    )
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
        "--systemd-dir",
        type=_absolute_path,
        help="override the systemd unit directory",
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
        default="127.0.0.1",
        help="bind address (default: 127.0.0.1)",
    )
    api_serve.add_argument(
        "--port",
        type=_port,
        default=8765,
        help="bind port (default: 8765)",
    )
    api_serve.add_argument(
        "--systemd-dir",
        type=_absolute_path,
        help="override the systemd unit directory",
    )
    api_serve.add_argument(
        "--miners-dir",
        type=_absolute_path,
        help="override the miner installation root",
    )
    api_serve.add_argument(
        "--scope",
        choices=("user", "system"),
        help="select platformdirs user or system paths",
    )
    api_serve.add_argument(
        "--log-level",
        choices=("critical", "error", "warning", "info", "debug", "trace"),
        default="info",
    )
    api_serve.add_argument(
        "--no-access-log",
        action="store_true",
        help="disable Uvicorn request access logs",
    )
    api_serve.set_defaults(handler=_command_api_serve)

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
    miner_ids = MINER_IDS if selected is None else selected
    installer = BaseApiInstallMiners(
        layout=_miners_layout(args),
        timeout=_timeout(args, 30.0),
    )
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


def _run_miner_install(
    args: argparse.Namespace,
    *,
    update: bool,
) -> int:
    selected = _selected_miners(args)
    installer = BaseApiInstallMiners(
        layout=_miners_layout(args),
        timeout=_timeout(args, 30.0),
    )
    results = installer.install_miners(selected, update=update)
    data = [result.to_dict() for result in results]
    succeeded = all(result.succeeded for result in results)
    if _wants_json(args):
        _print_json(data)
    else:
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
    return 0 if succeeded else 1


def _command_miners_install(args: argparse.Namespace) -> int:
    return _run_miner_install(args, update=args.update)


def _command_miners_update(args: argparse.Namespace) -> int:
    return _run_miner_install(args, update=True)


def _command_miners_start(args: argparse.Namespace) -> int:
    config_dir = _runtime_config_dir(args)
    result = start_miner(
        pool=args.pool,
        miner=args.miner,
        miner_args=tuple(args.miner_arg),
        systemctl_command=args.systemctl,
        use_sudo=False if args.no_sudo else None,
        miner_env_file=config_dir / "miner.env",
        config_dir=config_dir,
        timeout=_timeout(args, 5.0),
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
        timeout=_timeout(args, 5.0),
    )
    if _wants_json(args):
        _print_json(result.to_dict())
    else:
        print(result.message)
        if result.error:
            print(f"error: {result.error}", file=sys.stderr)
    return 0 if result.succeeded else 1


def _command_services_install(args: argparse.Namespace) -> int:
    result = install_gost(
        role=args.role,
        no_systemd=args.no_systemd,
        config_dir=_deployment_config_dir(args),
        project_dir=_project_dir(args),
        systemd_dir=args.systemd_dir,
        systemctl_command=args.systemctl,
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
            timeout=_timeout(args, 5.0),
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


def _command_api_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from gost_thread.http_api import APISettings, create_app

    settings = APISettings.from_environment(
        config_dir=args.config_dir,
        project_dir=args.project_dir,
        systemd_dir=args.systemd_dir,
        miners_dir=args.miners_dir,
        scope=args.scope,
        systemctl_command=args.systemctl,
        use_sudo=False if args.no_sudo else None,
        timeout=_timeout(args, 60.0),
    )
    if (
        args.host not in {"127.0.0.1", "::1", "localhost"}
        and settings.api_token is None
    ):
        raise ValueError(
            "GOST_THREAD_API_TOKEN is required when the API binds "
            "to a non-loopback address"
        )
    uvicorn.run(
        create_app(settings),
        host=args.host,
        port=args.port,
        log_level=args.log_level,
        access_log=not args.no_access_log,
    )
    return 0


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
        OSError,
        ValueError,
    ) as exc:
        if os.environ.get("GOST_THREAD_DEBUG") == "1":
            raise
        _print_error(args, exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
