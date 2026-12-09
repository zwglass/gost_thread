from __future__ import annotations

import csv
import io
import os
import shlex
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from math import isfinite
from typing import Any, Final, Protocol

from pydantic import BaseModel, Field

DEFAULT_NVIDIA_SMI: Final = "nvidia-smi"
DEFAULT_DIAGNOSTIC_TIMEOUT_SECONDS: Final = 10.0


class CommandRunner(Protocol):
    """执行外部命令的可注入 runner。"""

    def __call__(
        self,
        arguments: Sequence[str],
        *,
        timeout: float,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """执行 argv 并返回命令结果。"""

        ...


@dataclass(frozen=True, slots=True)
class TypeDiagnosticCommandResult:
    """诊断命令的结构化返回数据。"""

    name: str
    arguments: tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def succeeded(self) -> bool:
        return self.returncode == 0

    @property
    def output(self) -> str:
        """返回命令标准输出。"""

        return self.stdout

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "command": list(self.arguments),
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "output": self.stdout,
            "timed_out": self.timed_out,
            "succeeded": self.succeeded,
        }


class TypeGPUProcessInfo(BaseModel):
    """GPU 进程信息"""

    gpu_uuid: str = Field(description="GPU UUID")
    pid: int = Field(description="进程 PID")
    process_name: str = Field(description="进程名称")
    used_gpu_memory: int = Field(description="进程占用显存，单位 MB")


class TypeGPUInfo(BaseModel):
    """GPU 基本信息"""

    index: int = Field(description="GPU 索引")
    name: str = Field(description="GPU 名称")
    gpu_utilization: int = Field(description="GPU 利用率，单位 %")
    memory_utilization: int = Field(description="显存利用率，单位 %")
    memory_total: int = Field(description="显存总量，单位 MB")
    memory_used: int = Field(description="已使用显存，单位 MB")
    memory_free: int = Field(description="剩余显存，单位 MB")
    temperature: int = Field(description="GPU 温度，单位 °C")
    power_draw: float = Field(description="当前功耗，单位 W")
    power_limit: float = Field(description="功耗限制，单位 W")
    fan_speed: int | None = Field(default=None, description="风扇转速，单位 %")


class TypeGPUStatusResponse(BaseModel):
    """GPU 状态查询结果"""

    gpus: list[TypeGPUInfo] = Field(default_factory=list, description="GPU 信息列表")
    processes: list[TypeGPUProcessInfo] = Field(
        default_factory=list,
        description="GPU 进程列表",
    )


def _default_command_runner(
    arguments: Sequence[str],
    *,
    timeout: float,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(arguments),
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=None if env is None else dict(env),
    )


def resolve_diagnostic_command(
    command: str | Sequence[str] | None,
    *,
    environment: Mapping[str, str],
    environment_name: str,
    default: str,
) -> tuple[str, ...]:
    """解析显式命令或环境变量中的命令覆盖。"""

    configured: str | Sequence[str]
    if command is None:
        configured = environment.get(environment_name, default)
    else:
        configured = command

    if isinstance(configured, str):
        parts = tuple(shlex.split(configured))
    else:
        parts = tuple(str(part) for part in configured)
    if not parts or not all(part for part in parts):
        raise ValueError("diagnostic command must not be empty")
    return parts


def validate_diagnostic_timeout(timeout: float) -> float:
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError("timeout must be greater than zero")
    return float(timeout)


def validate_diagnostic_arguments(
    arguments: Sequence[str],
) -> tuple[str, ...]:
    selected = tuple(arguments)
    if not all(isinstance(argument, str) and argument for argument in selected):
        raise ValueError("diagnostic arguments must be non-empty strings")
    return selected


def run_diagnostic_command(
    name: str,
    arguments: Sequence[str],
    *,
    timeout: float,
    command_runner: CommandRunner | None = None,
) -> TypeDiagnosticCommandResult:
    """执行诊断命令，并把常见执行失败转换成结构化结果。"""

    argv = tuple(arguments)
    runner = command_runner or _default_command_runner
    try:
        completed = runner(argv, timeout=timeout, env=None)
    except FileNotFoundError:
        return TypeDiagnosticCommandResult(
            name=name,
            arguments=argv,
            returncode=127,
            stderr=f"command not found: {argv[0]}",
        )
    except PermissionError:
        return TypeDiagnosticCommandResult(
            name=name,
            arguments=argv,
            returncode=126,
            stderr=f"permission denied while running: {argv[0]}",
        )
    except subprocess.TimeoutExpired:
        return TypeDiagnosticCommandResult(
            name=name,
            arguments=argv,
            returncode=124,
            stderr=f"command timed out after {timeout:g} seconds",
            timed_out=True,
        )
    except OSError as exc:
        return TypeDiagnosticCommandResult(
            name=name,
            arguments=argv,
            returncode=125,
            stderr=f"unable to run {argv[0]}: {exc}",
        )

    return TypeDiagnosticCommandResult(
        name=name,
        arguments=argv,
        returncode=completed.returncode,
        stdout=completed.stdout or "",
        stderr=completed.stderr or "",
    )


class NvidiaGPUStatus:
    """执行 NVIDIA 诊断命令并解析 GPU 状态。"""

    def __init__(
        self,
        *,
        command_runner: CommandRunner | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.environment = dict(os.environ if environ is None else environ)
        self._command_runner = command_runner

    def get_command_result(
        self,
        *arguments: str,
        command: str | Sequence[str] | None = None,
        timeout: float = DEFAULT_DIAGNOSTIC_TIMEOUT_SECONDS,
    ) -> TypeDiagnosticCommandResult:
        """执行 nvidia-smi，返回原始标准输出和错误。"""

        selected_timeout = validate_diagnostic_timeout(timeout)
        selected = resolve_diagnostic_command(
            command,
            environment=self.environment,
            environment_name="GOST_THREAD_NVIDIA_SMI",
            default=DEFAULT_NVIDIA_SMI,
        )
        extra = validate_diagnostic_arguments(arguments)
        return run_diagnostic_command(
            "nvidia-smi",
            (*selected, *extra),
            timeout=selected_timeout,
            command_runner=self._command_runner,
        )

    def get_gpu_names(self) -> tuple[str, ...]:
        """Return NVIDIA GPU names without querying unrelated device details."""

        gpu_result = self.get_command_result(
            "--query-gpu=name",
            "--format=csv,noheader",
        )
        if not gpu_result.succeeded:
            raise RuntimeError(f"nvidia-smi 执行失败: {gpu_result.stderr}")

        return tuple(
            name
            for row in csv.reader(io.StringIO(gpu_result.stdout))
            if row and (name := row[0].strip())
        )

    def get_info(self) -> TypeGPUStatusResponse:
        """获取 NVIDIA GPU 信息及运行进程。"""

        gpu_result = self.get_command_result(
            "--query-gpu=index,name,utilization.gpu,utilization.memory,"
            "memory.total,memory.used,memory.free,temperature.gpu,"
            "power.draw,power.limit,fan.speed",
            "--format=csv,noheader,nounits",
        )
        if not gpu_result.succeeded:
            raise RuntimeError(f"nvidia-smi 执行失败: {gpu_result.stderr}")

        process_result = self.get_command_result(
            "--query-compute-apps=gpu_uuid,pid,process_name,used_gpu_memory",
            "--format=csv,noheader,nounits",
        )
        if not process_result.succeeded:
            raise RuntimeError(
                f"nvidia-smi 执行失败: {process_result.stderr}"
            )

        gpu_fields = [
            "index",
            "name",
            "gpu_utilization",
            "memory_utilization",
            "memory_total",
            "memory_used",
            "memory_free",
            "temperature",
            "power_draw",
            "power_limit",
            "fan_speed",
        ]

        gpu_list = [
            dict(zip(gpu_fields, (value.strip() for value in row)))
            for row in csv.reader(io.StringIO(gpu_result.stdout))
        ]

        process_fields = [
            "gpu_uuid",
            "pid",
            "process_name",
            "used_gpu_memory",
        ]

        process_list = [
            dict(zip(process_fields, (value.strip() for value in row)))
            for row in csv.reader(io.StringIO(process_result.stdout))
        ]

        result = {
            "gpus": gpu_list,
            "processes": process_list,
        }
        return TypeGPUStatusResponse.model_validate(result)


def get_nvidia_smi_result(
    *arguments: str,
    command: str | Sequence[str] | None = None,
    timeout: float = DEFAULT_DIAGNOSTIC_TIMEOUT_SECONDS,
    command_runner: CommandRunner | None = None,
    environ: Mapping[str, str] | None = None,
) -> TypeDiagnosticCommandResult:
    """执行一次 nvidia-smi 并返回结构化结果。"""

    return NvidiaGPUStatus(
        command_runner=command_runner,
        environ=environ,
    ).get_command_result(
        *arguments,
        command=command,
        timeout=timeout,
    )
