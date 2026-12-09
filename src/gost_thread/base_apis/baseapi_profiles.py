"""Code-owned profile definitions.

Users may select a code-defined profile and configure its target endpoint.
Default miners, supported combinations, miner-specific endpoints, and argv are
owned here and cannot be overridden by configuration files.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final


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

