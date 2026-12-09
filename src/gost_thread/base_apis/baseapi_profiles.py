"""Code-owned profile definitions.

Users may select a code-defined profile and configure its target endpoint.
Default miners, supported combinations, miner-specific endpoints, and argv are
owned here and cannot be overridden by configuration files.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from gost_thread.base_utils.config_store import ConfigStore, ConfigStoreError
from gost_thread.base_utils.nvidia_gpu_status import CommandRunner, NvidiaGPUStatus


@dataclass(frozen=True, slots=True)
class MinerEndpoint:
    host: str
    port: int


@dataclass(frozen=True, slots=True)
class ProfileSpec:
    name: str
    default_miner: str
    supported_miners: tuple[str, ...]
    miner_args: dict[str, tuple[str, ...]]
    target_overrides: dict[str, MinerEndpoint]


def _args(*values: str) -> tuple[str, ...]:
    return tuple(values)


MINER_GPU_CLOCK_ARGUMENTS: Final = {
    "krig-miner": (
        ("--gpu-cclock", "lock_core_clock"),
        ("--gpu-coffset", "core_clock_offset"),
        ("--gpu-mclock", "memory_clock"),
    ),
    "mhminer": (
        ("--cclk", "lock_core_clock"),
        ("--coff", "core_clock_offset"),
        ("--mclk", "memory_clock"),
    ),
    "onezerominer": (
        ("--cclk", "lock_core_clock"),
        ("--coff", "core_clock_offset"),
        ("--mclk", "memory_clock"),
    ),
    "peakminer": (
        ("--gpu-lcore", "lock_core_clock"),
        ("--gpu-core", "core_clock_offset"),
        ("--gpu-lmem", "memory_clock"),
    ),
    "srbminer": (
        ("--gpu-cclock0", "lock_core_clock"),
        ("--gpu-coffset0", "core_clock_offset"),
        ("--gpu-mclock0", "memory_clock"),
    ),
    "wildrig": (
        ("--gpu-core-clock", "lock_core_clock"),
        ("--gpu-core-offset", "core_clock_offset"),
        ("--gpu-memory-clock", "memory_clock"),
    ),
}


PROFILE_SPECS: Final[dict[str, ProfileSpec]] = {
    "luckypool": ProfileSpec(
        name="luckypool",
        default_miner="srbminer",
        supported_miners=("lpminer", "srbminer"),
        miner_args={
            "lpminer": _args(
                "--algo",
                "pearl",
                "--pool",
                "stratum+tcp://{LOCAL_ADDRESS}",
                "--wallet",
                "{WALLET}+mdl1pgsyjwlla6vaqfp428s2ltf78zhh3kkklx8rmvehxpa6dph8kghrskygxsh",
                "--worker",
                "{WORKER}",
            ),
            "srbminer": _args(
                "--disable-cpu",
                "--algorithm",
                "pearlhash",
                "--pool",
                "{LOCAL_ADDRESS}",
                "--wallet",
                "{WALLET}.{WORKER}",
                "--password",
                "{PASSWORD}",
            ),
        },
        target_overrides={},
    ),
    "alphapool": ProfileSpec(
        name="alphapool",
        default_miner="alpha-miner",
        supported_miners=("alpha-miner",),
        miner_args={
            "alpha-miner": _args(
                "--pool",
                "stratum+tcp://{LOCAL_ADDRESS}",
                "--address",
                "{WALLET}",
                "--worker",
                "{WORKER}",
                "--password",
                "x;d=262144;mdl=mdl1pgsyjwlla6vaqfp428s2ltf78zhh3kkklx8rmvehxpa6dph8kghrskygxsh",
            ),
        },
        target_overrides={},
    ),
    "pearlhash": ProfileSpec(
        name="pearlhash",
        default_miner="wildrig",
        supported_miners=("wildrig",),
        miner_args={
            "wildrig": _args(
                "--algo",
                "pearl",
                "--url",
                "stratum+tcp://{LOCAL_ADDRESS}",
                "--user",
                "{WALLET}",
                "--worker",
                "{WORKER}",
                "--pass",
                "{PASSWORD}",
            ),
        },
        target_overrides={},
    ),
    "pearlfortune": ProfileSpec(
        name="pearlfortune",
        default_miner="pearlfortune",
        supported_miners=("pearlfortune",),
        miner_args={
            "pearlfortune": _args(
                "--proxy",
                "{LOCAL_ADDRESS}",
                "--address",
                "{WALLET}",
                "--worker",
                "{WORKER}",
                "-gpu",
            ),
        },
        target_overrides={},
    ),
    "herominers": ProfileSpec(
        name="herominers",
        default_miner="peakminer",
        supported_miners=("peakminer",),
        miner_args={
            "peakminer": _args(
                "--url",
                "{LOCAL_ADDRESS}",
                "--user",
                "{WALLET}.{WORKER}",
            ),
        },
        target_overrides={},
    ),
    "kryptex": ProfileSpec(
        name="kryptex",
        default_miner="srbminer",
        supported_miners=("srbminer", "peakminer", "krig-miner", "onezerominer"),
        miner_args={
            "srbminer": _args(
                "--disable-cpu",
                "--algorithm",
                "pearlhash",
                "--pool",
                "{LOCAL_ADDRESS}",
                "--wallet",
                "{WALLET}.{WORKER}",
                "--password",
                "{PASSWORD}",
            ),
            "peakminer": _args(
                "--url",
                "{LOCAL_ADDRESS}",
                "--user",
                "{WALLET}.{WORKER}",
                "--coin",
                "pearl",
            ),
            "krig-miner": _args(
                "--url",
                "stratum+ssl://{TARGET_HOST}:{TARGET_PORT}",
                "--user",
                "{WALLET}/{WORKER}",
                "--password",
                "{PASSWORD}",
            ),
            "onezerominer": _args(
                "--algo",
                "pearl",
                "--pool",
                "stratum+tcp://{LOCAL_ADDRESS}",
                "--wallet",
                "{WALLET}.{WORKER}",
                "--pass",
                "{PASSWORD}",
            ),
        },
        target_overrides={
            "krig-miner": MinerEndpoint("prl.kryptex.network", 8048),
        },
    ),
    "peryn": ProfileSpec(
        name="peryn",
        default_miner="onezerominer",
        supported_miners=("onezerominer", "mhminer"),
        miner_args={
            "onezerominer": _args(
                "--algo",
                "pearl",
                "--pool",
                "stratum+tcp://{LOCAL_ADDRESS}",
                "--wallet",
                "{WALLET}",
                "--worker",
                "{WORKER}",
                "--cclk",
                "2295",
                "--coff",
                "--mclk",
                "810",
                "--fan",
                "50",
                "--vcore-target",
                "775",
                "--pass",
                "{PASSWORD}",
            ),
            "mhminer": _args(
                "--mine",
                "--algo",
                "pearl",
                "--protocol",
                "v2",
                "--pool",
                "stratum+tcp://{LOCAL_ADDRESS}",
                "--wallet",
                "{WALLET}",
                "--worker",
                "{WORKER}",
                "--pass",
                "{PASSWORD}",
                "--device",
                "all",
                "--seconds",
                "0",
            ),
        },
        target_overrides={},
    ),
}


def get_profile_spec(name: str) -> ProfileSpec:
    try:
        return PROFILE_SPECS[name]
    except KeyError as exc:
        available = ", ".join(sorted(PROFILE_SPECS))
        raise ValueError(
            f"Unknown code-defined profile {name!r}; available: {available}"
        ) from exc


def get_miner_gpu_arguments(
    *,
    miner: str,
    config_file: Path,
    command_runner: CommandRunner | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Return configured clock arguments for a supported miner."""

    options = MINER_GPU_CLOCK_ARGUMENTS.get(miner)
    if options is None:
        return ()

    try:
        gpu_names = NvidiaGPUStatus(
            command_runner=command_runner,
            environ=environ,
        ).get_gpu_names()
    except (RuntimeError, ValueError):
        return ()
    if not gpu_names:
        return ()

    config_path = Path(config_file)
    try:
        document = ConfigStore(
            config_file=config_path,
            backup_dir=config_path.parent / ".backups",
        ).read()
    except ConfigStoreError:
        return ()

    gpus = document.get("gpus")
    if not isinstance(gpus, Mapping):
        return ()

    gpu_config = _find_gpu_config(gpus, gpu_names)
    if not isinstance(gpu_config, Mapping):
        return ()

    arguments: list[str] = []
    for flag, key in options:
        value = gpu_config.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        arguments.extend((flag, str(value)))
    return tuple(arguments)


def get_krig_gpu_arguments(
    *,
    config_file: Path,
    command_runner: CommandRunner | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Backward-compatible krig-miner GPU clock argument helper."""

    return get_miner_gpu_arguments(
        miner="krig-miner",
        config_file=config_file,
        command_runner=command_runner,
        environ=environ,
    )


def _find_gpu_config(
    gpus: Mapping[object, object],
    gpu_names: tuple[str, ...],
) -> Mapping[object, object] | None:
    for gpu_name in gpu_names:
        value = gpus.get(gpu_name)
        if isinstance(value, Mapping):
            return value

    normalized_config = {
        _normalize_gpu_name(str(name)): value
        for name, value in gpus.items()
        if isinstance(value, Mapping)
    }
    for gpu_name in gpu_names:
        value = normalized_config.get(_normalize_gpu_name(gpu_name))
        if value is not None:
            return value
    return None


def _normalize_gpu_name(name: str) -> str:
    return "".join(
        character
        for character in name.casefold()
        .replace("nvidia", "")
        .replace("geforce", "")
        if character.isalnum()
    )


def validate_profile_names(names: object) -> None:
    """Reject user profiles that are not defined by this API."""

    if not isinstance(names, dict):
        raise ValueError("profiles must be a table")
    unknown = sorted(set(names) - set(PROFILE_SPECS))
    if unknown:
        raise ValueError(
            "Unknown code-defined profiles: " + ", ".join(unknown)
        )


def validate_profile_miners(registered_miners: set[str]) -> None:
    """Ensure the miner catalog contains every code-required miner."""

    required = {
        miner
        for spec in PROFILE_SPECS.values()
        for miner in spec.supported_miners
    }
    missing = sorted(required - registered_miners)
    if missing:
        raise ValueError(
            "Miner catalog is missing code-required miners: "
            + ", ".join(missing)
        )

