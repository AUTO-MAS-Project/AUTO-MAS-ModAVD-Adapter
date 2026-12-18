#   AUTO-MAS: A Multi-Script, Multi-Config Management and Automation Software
#   Copyright © 2025-2026 AUTO-MAS Team

#   This file is part of AUTO-MAS.

#   AUTO-MAS is free software: you can redistribute it and/or modify
#   it under the terms of the GNU Affero General Public License as
#   published by the Free Software Foundation, either version 3 of
#   the License, or (at your option) any later version.

#   AUTO-MAS is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty
#   of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
#   GNU Affero General Public License for more details.

#   You should have received a copy of the GNU Affero General Public License
#   along with AUTO-MAS. If not, see <https://www.gnu.org/licenses/>.

#   Contact: DLmaster_361@163.com

"""ModAVD 命令、结构化响应与实例操作。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import psutil
from auto_mas_core.devices.process import (
    current_process_scope,
    detached_process_context,
)
from auto_mas_core.utils import get_logger

from .constants import CreationEngine
from .process import (
    STOP_PROCESS_TIMEOUT_SECONDS,
    CLIError,
    ProcessOutput,
    ProcessTimeoutHandler,
    RawRunner,
    Runner,
    run_process,
    run_raw_process,
)

logger = get_logger("ModAVD CLI")

CLI_PROTOCOL = 2
CREATE_ENGINE_FLAG_SINCE = (0, 51, 0)
NEXT_COMPONENTS_SINCE = (0, 52, 0)
NEXT_ONLY_SINCE = (0, 54, 0)
CLASSIC_CREATION_REJECTED = (
    "新建实例只支持 Android 17，请在插件的新建设置里改成 Android 17。"
    "已有的 Android 14 实例照常能用。"
)
_BUILD_VERSION = re.compile(
    r"v?([0-9]+)\.([0-9]+)\.([0-9]+)(-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
)
CLI_EXE_RELATIVE_PATH = Path("tools") / "modavd.exe"
DEFAULT_START_TIMEOUT_SECONDS = 300
CREATE_TIMEOUT_SECONDS = 1200
CREATE_PROCESS_MARGIN_SECONDS = 240
INSTALL_PROCESS_TIMEOUT_SECONDS = 900
COMMAND_TIMEOUT_SECONDS = 60
BRIDGE_ROUND_BOOT_SECONDS = 300
BRIDGE_ROUND_STOP_SECONDS = 28
BRIDGE_ROUND_RESTART_SECONDS = 30

# 各安装共用客体脚本临时目录，并发开机时错开初始化。
START_STAGGER_SECONDS = 2.0
#: start 报这些错时实例可能被开了一半（modavd 自己的开机超时不关机），要补一次 stop；
#: ``busy``（别的 modavd 正在开）、``precheck_failed``、``port_conflict`` 这类没开机的不能动。
_STOP_AFTER_START_ERRORS = frozenset(
    {"timeout", "launch_failed", "canceled", "internal"}
)
#: ``start --launch`` 在开机、开机后设置都做完以后再打开应用：查装没装、找启动入口、``am start`` 各最多
#: 20–30 秒，等前台最多 30 秒。进程时限在开机的预算上再加这么多秒。
START_LAUNCH_MARGIN_SECONDS = 120

#: 取消 / 超时收尾时每隔这么多秒看一次装桥是否结束、CLI 是否退出。
_CANCEL_POLL_SECONDS = 2.0


#: ``update status`` / ``recover`` 只看本地、改几次名；``check`` 要联网问一次。
UPDATE_QUICK_TIMEOUT_SECONDS = 300
#: ``update prepare`` / ``install`` 要下载整包，慢网下要很久；modavd 自己有连接和停顿超时，这里只兜底。
UPDATE_LONG_TIMEOUT_SECONDS = 6 * 3600
#: ``modavd adb`` 在跑 adb 之前先确保私有 server 在跑（最多 20 秒）、必要时替模拟器重新登记，
#: 进程时限在 adb 命令本身的时限上再加这么多秒。
ADB_PASSTHROUGH_MARGIN_SECONDS = 25.0
_next_start_at = 0.0


async def _wait_start_turn() -> None:
    """排到下一个开机名额。读和写之间没有 await，不用锁，也不绑事件循环。"""
    global _next_start_at
    now = time.monotonic()
    turn = max(now, _next_start_at)
    _next_start_at = turn + START_STAGGER_SECONDS
    if turn > now:
        await asyncio.sleep(turn - now)


def start_process_timeout(max_wait: float) -> float:
    """一轮开机加三轮装桥的总预算，桥安装时不能靠 status 判断 start 是否结束。"""
    boot = float(max_wait)
    return (
        boot
        + 60
        + 3
        * (
            BRIDGE_ROUND_BOOT_SECONDS
            + BRIDGE_ROUND_STOP_SECONDS
            + BRIDGE_ROUND_RESTART_SECONDS
            + boot
            + 60
        )
    )


class ModAvdUnavailable(RuntimeError):
    """根目录有 modavd.exe，但它不可用。"""


@dataclass(frozen=True)
class UpdateProgressEvent:
    """``modavd --json update`` 在 stderr 上的一条进度日志（带 ``progress`` 的那种）。

    ``percent`` 为 -1 表示不知道；``stage`` 是 checking / downloading / extracting / verifying /
    installing，以后可能多出别的值。"""

    stage: str
    message: str
    percent: float
    done_bytes: int
    total_bytes: int


def _as_text(value: object) -> str:
    return value if isinstance(value, str) else str(value or "")


def _parse_envelope(output: ProcessOutput, *, allow_nonzero_ok: bool = False) -> Any:
    """解析一行 JSON 信封；错误信封即使退出码不为零也保留其 code/message。"""

    if output.stderr.strip():
        # 日志已经和 stdout 分开收取；不把它拼进返回值，避免污染 JSON。
        logger.debug(f"modavd: {output.stderr.strip()}")

    stderr_lines = [line.strip() for line in output.stderr.splitlines() if line.strip()]
    stderr_tail = stderr_lines[-1][-300:] if stderr_lines else ""
    try:
        envelope = json.loads(output.stdout.lstrip("\ufeff").strip())
    except ValueError as exc:
        detail = f"；stderr: {stderr_tail}" if stderr_tail else ""
        raise CLIError(
            "internal",
            f"modavd 返回的 JSON 无法解析（退出码 {output.returncode}）{detail}",
            returncode=output.returncode,
        ) from exc

    if not isinstance(envelope, dict):
        raise CLIError(
            "internal",
            f"modavd 返回的 JSON 不是对象{('；stderr: ' + stderr_tail) if stderr_tail else ''}",
            returncode=output.returncode,
        )

    if envelope.get("ok") is True:
        if output.returncode != 0 and not allow_nonzero_ok:
            raise CLIError(
                "internal",
                f"modavd 成功信封却返回退出码 {output.returncode}",
                returncode=output.returncode,
            )
        return envelope.get("data")

    error = envelope.get("error")
    details: dict[str, str] = {}
    if isinstance(error, dict):
        code = _as_text(error.get("code")) or "internal"
        message = _as_text(error.get("message")) or code
        advice = _as_text(error.get("advice"))
        raw_details = error.get("details")
        if isinstance(raw_details, dict):
            details = {str(key): _as_text(value) for key, value in raw_details.items()}
    else:
        code = "internal"
        message = f"modavd 命令失败（退出码 {output.returncode}）"
        advice = ""
    raise CLIError(code, message, advice, output.returncode, details)


def parse_update_progress(line: str) -> UpdateProgressEvent | None:
    """``update`` 的一行 stderr 日志里的进度；不是 JSON、没有 ``progress`` 的行返回 ``None``。

    认不得的键不管，缺的数字按 -1 / 0 算（契约：日志行以后还可能多出键）。"""
    try:
        record = json.loads(line)
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    progress = record.get("progress")
    if not isinstance(progress, dict):
        return None

    def number(value: object, default: float) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        return float(value)

    return UpdateProgressEvent(
        stage=_as_text(progress.get("stage")),
        message=_as_text(record.get("msg")),
        percent=number(progress.get("percent"), -1),
        done_bytes=int(number(progress.get("done_bytes"), 0)),
        total_bytes=int(number(progress.get("total_bytes"), 0)),
    )


def _forward_progress(
    callback: Callable[[UpdateProgressEvent], None], line: str
) -> None:
    event = parse_update_progress(line)
    if event is not None:
        callback(event)


@dataclass(frozen=True)
class _ManagerVersion:
    release: tuple[int, int, int]
    prerelease: bool

    @property
    def allows_classic_creation(self) -> bool:
        return self.release < NEXT_ONLY_SINCE


def _manager_version(data: object) -> _ManagerVersion | None:
    version = data.get("version") if isinstance(data, dict) else None
    parsed = _BUILD_VERSION.fullmatch(version) if isinstance(version, str) else None
    if parsed is None:
        return None
    return _ManagerVersion(
        (int(parsed[1]), int(parsed[2]), int(parsed[3])), bool(parsed[4])
    )


@dataclass(frozen=True)
class NextCreationHints:
    memory_bounds: tuple[int, int] | None = None
    cpu_bounds: tuple[int, int] | None = None
    fps_choices: tuple[int, ...] = ()

    @classmethod
    def from_root_info(cls, data: object) -> NextCreationHints:
        # RootInfo.engines intentionally omitted Classic even in older builds;
        # use it solely as the source of the new engine's resource hints.
        rows = data.get("engines") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return cls()
        caps = next(
            (
                row
                for row in rows
                if isinstance(row, dict) and row.get("kind") == "next"
            ),
            None,
        )
        if caps is None:
            return cls()

        def bounds(stem: str) -> tuple[int, int] | None:
            low, high = caps.get(f"min_{stem}"), caps.get(f"max_{stem}")
            if type(low) is int and type(high) is int and 0 < low <= high:
                return low, high
            return None

        fps = caps.get("fps_choices")
        valid_fps = isinstance(fps, list) and all(type(v) is int and v > 0 for v in fps)
        return cls(
            bounds("memory_mb"),
            bounds("cpu"),
            tuple(dict.fromkeys(fps)) if valid_fps else (),
        )


type _ExeIdentity = tuple[str, int, int]
_VERSION_CACHE: dict[str, tuple[int, int, str | None, _ManagerVersion | None]] = {}


def _exe_cache_key(exe: Path) -> tuple[str, int, int]:
    stat = exe.stat()
    return os.path.normcase(str(exe.resolve())), stat.st_size, stat.st_mtime_ns


async def resolve_cli(root: str | Path) -> ModAvdCli | None:
    """exe 不在返回 ``None``；在就做版本检查，检测失败抛 :class:`ModAvdUnavailable`。"""
    cli = ModAvdCli(root)
    if not cli.executable_available:
        return None
    try:
        key, size, mtime_ns = _exe_cache_key(cli.exe)
    except OSError as exc:
        raise ModAvdUnavailable(f"modavd 不可用：读取 {cli.exe} 失败：{exc}") from exc
    cached = _VERSION_CACHE.get(key)
    if cached is not None and cached[:2] == (size, mtime_ns):
        if cached[2] is None:
            cli._reported_version = (key, size, mtime_ns), cached[3]
            return cli
        raise ModAvdUnavailable(cached[2])
    try:
        version = await cli.version()
    except CLIError as exc:
        # 起进程失败、超时、临时 JSON 损坏都不缓存；下一次查询应有机会恢复。
        raise ModAvdUnavailable(f"modavd 不可用：{exc.message}") from exc
    if not isinstance(version, dict):
        raise ModAvdUnavailable("modavd 不可用：version --json 没有返回对象")

    protocol = version.get("protocol")
    if protocol != CLI_PROTOCOL:
        message = f"ModAVD 协议 {protocol} 不受支持，需要协议 {CLI_PROTOCOL}，请更新 ModAVD 或适配插件"
        _VERSION_CACHE[key] = (size, mtime_ns, message, None)
        raise ModAvdUnavailable(message)
    _VERSION_CACHE[key] = (size, mtime_ns, None, _manager_version(version))
    return cli


class AdbPortConflict(RuntimeError):
    """ModAVD 使用的 ADB 端口被其他程序占用。"""


def map_cli_error(error: CLIError) -> ValueError | RuntimeError:
    message = error.message + (f"（建议：{error.advice}）" if error.advice else "")
    if error.code == "invalid_argument":
        return ValueError(message)
    if error.code == "port_conflict":
        return AdbPortConflict(message)
    return RuntimeError(message)


def instance_items(data: object) -> list[dict[str, Any]]:
    """仅完整可信的列表可用于判断实例消失、创建归属和更新前停机状态。"""
    if not isinstance(data, dict) or not isinstance(data.get("instances"), list):
        raise CLIError("internal", "modavd list 缺少 instances")
    items = data["instances"]
    seen: set[str] = set()
    for item in items:
        index = str(item.get("index")) if isinstance(item, dict) else ""
        if not index.isascii() or not index.isdecimal() or index in seen:
            raise CLIError("internal", "modavd list 包含无效或重复实例编号")
        seen.add(index)
    return items


def _settings_args(
    *,
    title: str | None = None,
    memory: int | str | None = None,
    cpu: int | None = None,
    data_gb: int | None = None,
    fps: int | None = None,
    resolution: int | None = None,
) -> list[str]:
    options = (
        ("--title", title),
        ("--memory", memory),
        ("--cpu", cpu),
        ("--data-gb", data_gb),
        ("--fps", fps),
        ("--resolution", resolution),
    )
    return [
        part
        for flag, value in options
        if value is not None
        for part in (flag, str(value))
    ]


class ModAvdCli:
    """单个发布根目录的 modavd CLI 客户端。"""

    def __init__(
        self,
        root: str | Path,
        *,
        exe: str | Path | None = None,
        runner: Runner | None = None,
        raw_runner: RawRunner | None = None,
    ) -> None:
        self.root = Path(root)
        self.exe = Path(exe) if exe is not None else self.root / CLI_EXE_RELATIVE_PATH
        self._runner = runner or run_process
        self._raw_runner = raw_runner or run_raw_process
        self._reported_version: tuple[_ExeIdentity | None, _ManagerVersion | None] = (
            None,
            None,
        )
        self._reported_next_hints: tuple[_ExeIdentity | None, NextCreationHints] = (
            None,
            NextCreationHints(),
        )

    def _exe_identity(self) -> _ExeIdentity | None:
        try:
            return _exe_cache_key(self.exe)
        except OSError:
            return None

    @property
    def allows_classic_creation(self) -> bool:
        identity, version = self._reported_version
        return (
            identity is not None
            and identity == self._exe_identity()
            and version is not None
            and version.allows_classic_creation
        )

    @property
    def next_creation_hints(self) -> NextCreationHints:
        identity, hints = self._reported_next_hints
        if identity is not None and identity == self._exe_identity():
            return hints
        return NextCreationHints()

    def _record_next_hints(self, identity: _ExeIdentity | None, result: object) -> None:
        if identity is not None and identity == self._exe_identity():
            self._reported_next_hints = (
                identity,
                NextCreationHints.from_root_info(result),
            )

    @property
    def executable_available(self) -> bool:
        return self.exe.is_file()

    async def _bridge_running(
        self, process: asyncio.subprocess.Process, index: str | None
    ) -> bool:
        if index is not None:
            with suppress(CLIError):
                status = await self.status(index)
                if isinstance(status, dict) and status.get("busy") == "bridging":
                    return True
        with suppress(psutil.Error, OSError):
            return any(
                "modavd-bridge.ps1" in " ".join(child.cmdline()).lower()
                for child in psutil.Process(process.pid).children(recursive=True)
            )
        return False

    async def _stop_after_cancel(
        self,
        process: asyncio.subprocess.Process,
        *,
        index: str | None = None,
        existing: set[str] | None = None,
        title: str | None = None,
    ) -> None:
        """等装桥结束后关闭本次启动的实例。新建时无法确认唯一目标就不发 stop。"""

        seen: set[str] = set()
        # CLI 退出后再检查一次，模拟器进程可以脱离 CLI 存活。
        while True:
            finished = process.returncode is not None
            try:
                current = index
                if existing is not None:
                    candidates = {
                        str(item["index"])
                        for item in instance_items(await self.list())
                        if str(item["index"]) not in existing
                        and item.get("status") in {"creating", "create_failed"}
                        and (not title or item.get("title") == title)
                    }
                    # 跨轮次出现不同候选时，不能把后创建的实例当成本次目标。
                    seen.update(candidates)
                    if len(seen) > 1:
                        return
                    current = next(iter(candidates), None)
                if current is not None and (
                    finished or not await self._bridge_running(process, current)
                ):
                    await self.stop(current, cancel_create=existing is not None)
            except CLIError as exc:
                logger.warning(f"modavd 取消收尾失败: {exc.message}")
            if finished:
                return
            await asyncio.sleep(_CANCEL_POLL_SECONDS)

    async def _stop_if_running(self, index: str | int, label: str) -> None:
        try:
            data = await self.status(index)
            if isinstance(data, dict) and data.get("running"):
                await self.stop(index)
        except CLIError as exc:
            logger.warning(f"modavd {label} 退出后补 stop 失败: {exc.message}")

    def _args(
        self,
        command: str,
        *command_args: str,
        include_root: bool = True,
    ) -> list[str]:
        args = [str(self.exe)]
        if include_root:
            args.extend(("--root", str(self.root)))
        args.extend(("--json", command, *command_args))
        return args

    async def _call(
        self,
        command: str,
        *command_args: str,
        include_root: bool = True,
        timeout: float = COMMAND_TIMEOUT_SECONDS,
        allow_nonzero_ok: bool = False,
        timeout_handler: ProcessTimeoutHandler | None = None,
        breakaway: bool = False,
        env: Mapping[str, str] | None = None,
        on_stderr_line: Callable[[str], None] | None = None,
    ) -> Any:
        extra: dict[str, Any] = {}
        if env is not None:
            extra["env"] = env
        if on_stderr_line is not None:
            extra["on_stderr_line"] = on_stderr_line
        try:
            output = await self._runner(
                self._args(command, *command_args, include_root=include_root),
                timeout,
                timeout_handler,
                breakaway,
                **extra,
            )
        except CLIError:
            raise
        except TimeoutError as exc:
            raise CLIError(
                "timeout", f"modavd 命令超过 {timeout:.0f} 秒未结束"
            ) from exc
        except (OSError, ValueError) as exc:
            raise CLIError("internal", f"运行 modavd 失败: {exc}") from exc
        return _parse_envelope(output, allow_nonzero_ok=allow_nonzero_ok)

    async def version(self) -> Any:
        identity = self._exe_identity()
        data = await self._call("version", include_root=False)
        if identity is not None and identity == self._exe_identity():
            self._reported_version = identity, _manager_version(data)
        return data

    async def create_engine_flag(self, engine: CreationEngine) -> CreationEngine | None:
        """A fresh binary version controls creation, never a cached UI hint."""
        if engine not in ("next", "classic"):
            raise CLIError(
                "invalid_argument",
                "引擎只能选 next（Android 17）或 classic（Android 14）",
            )
        version = _manager_version(await self.version())
        if version is None:
            raise CLIError(
                "unsupported", "无法识别 ModAVD 的版本，无法选择引擎。请更新 ModAVD。"
            )
        if engine == "classic":
            if not version.allows_classic_creation:
                raise CLIError("invalid_argument", CLASSIC_CREATION_REJECTED)
            # Known old stable releases only knew Classic and did not expose a flag.
            if version.release < CREATE_ENGINE_FLAG_SINCE and not version.prerelease:
                return None
        elif version.release < NEXT_COMPONENTS_SINCE:
            raise CLIError(
                "unsupported",
                "创建 Android 17 需要 ModAVD 0.52.0 或更新版本。请更新 ModAVD，或改选经典 Android 14。",
            )
        return engine

    async def next_components(self) -> Any:
        return await self._call("components", "status", "--engine", "next")

    async def check(self, *, memory: int | str | None = None) -> Any:
        args: list[str] = []
        if memory is not None:
            args.extend(("--memory", str(memory)))
        identity = self._exe_identity()
        result = await self._call("check", *args)
        self._record_next_hints(identity, result)
        return result

    async def list(self) -> Any:
        identity = self._exe_identity()
        result = await self._call("list")
        if identity is not None and self._reported_version[0] != identity:
            # Refresh the passive UI hint when an installed binary was replaced.
            # A failed hint refresh must not change existing instance operations.
            with suppress(CLIError):
                await self.version()
        self._record_next_hints(identity, result)
        return result

    async def info(self, index: str | int) -> Any:
        return await self._call("info", str(index))

    async def status(self, index: str | int) -> Any:
        return await self._call("status", str(index))

    async def create(
        self,
        *,
        title: str | None = None,
        memory: int,
        cpu: int,
        data_gb: int,
        fps: int,
        resolution: int,
        engine: CreationEngine,
    ) -> Any:
        # Direct callers must not be able to send Classic to a new manager
        # or omit the flag except on a positively identified old CLI.
        identity = self._exe_identity()
        if engine == "classic":
            flag = await self.create_engine_flag(engine)
        elif engine == "next":
            flag = engine
        else:
            raise CLIError("invalid_argument", "新建引擎无效")
        args = _settings_args(
            title=title,
            memory=memory,
            cpu=cpu,
            data_gb=data_gb,
            fps=fps,
            resolution=resolution,
        )
        await _wait_start_turn()
        existing = {str(item["index"]) for item in instance_items(await self.list())}
        if engine == "classic" and identity != self._exe_identity():
            flag = await self.create_engine_flag(engine)
        if flag is not None:
            args.extend(("--engine", flag))
        return await self._call(
            "create",
            *args,
            "--timeout",
            str(CREATE_TIMEOUT_SECONDS),
            timeout=CREATE_TIMEOUT_SECONDS + CREATE_PROCESS_MARGIN_SECONDS,
            timeout_handler=partial(
                self._stop_after_cancel, existing=existing, title=title
            ),
            breakaway=True,
        )

    async def set(
        self,
        index: str | int,
        *,
        title: str | None = None,
        memory: int | str | None = None,
        cpu: int | None = None,
        data_gb: int | None = None,
        fps: int | None = None,
        resolution: int | None = None,
    ) -> Any:
        args = _settings_args(
            title=title,
            memory=memory,
            cpu=cpu,
            data_gb=data_gb,
            fps=fps,
            resolution=resolution,
        )
        return await self._call("set", str(index), *args)

    async def delete(self, index: str | int) -> Any:
        return await self._call(
            "delete", str(index), "--yes", timeout=COMMAND_TIMEOUT_SECONDS
        )

    async def start(
        self,
        index: str | int,
        *,
        window: bool = False,
        timeout: float | None = None,
        launch: str | None = None,
        adopt: bool = False,
    ) -> Any:
        """接管已运行的实例时，失败或取消不得关闭它。应用失败也不视为开机失败。"""
        boot_timeout = int(timeout or DEFAULT_START_TIMEOUT_SECONDS)
        args = [str(index)]
        if window:
            args.append("--window")
        args.extend(("--timeout", str(boot_timeout)))
        process_timeout = start_process_timeout(boot_timeout)
        if launch:
            args.extend(("--launch", launch))
            process_timeout += START_LAUNCH_MARGIN_SECONDS

        await _wait_start_turn()
        try:
            if (scope := current_process_scope.get()) is not None:
                # 任务已在停止：和放进进程组时一样不再开机
                scope.ensure_can_start()
            # 和 servers() 一样不放进调用方任务的进程组：modavd 起的模拟器会跟着留在任务的 Job 里，
            # 手动停止任务时连同任务进程一起被强制结束，等于强杀模拟器。外层被取消时直接 await 的
            # task 会一并被取消，run_process 的取消收尾（请求 stop、回收 CLI）跑完后才把取消抛回来
            return await asyncio.create_task(
                self._call(
                    "start",
                    *args,
                    timeout=process_timeout,
                    allow_nonzero_ok=bool(launch),
                    timeout_handler=None
                    if adopt
                    else partial(self._stop_after_cancel, index=str(index)),
                ),
                context=detached_process_context(),
            )
        except CLIError as error:
            if error.code in _STOP_AFTER_START_ERRORS and not adopt:
                await self._stop_if_running(index, "start")
            raise
        except asyncio.CancelledError:
            if not adopt:
                await self._stop_if_running(index, "start")
            raise

    async def launch(self, index: str | int, target: str) -> Any:
        """``modavd launch <i> <包名[/Activity]>``：在已经开着的实例里打开应用、等它到前台，**绝不开机**。

        实例没在运行是错误信封 ``unsupported``，正在开机 / 关机可能是 ``busy``。打不开应用时信封照样成功，
        ``data.app`` 说明原因，退出码是那个错误的（3 / 6 / 7，同 ``start --launch``），所以成功信封配非 0
        退出码照常返回 ``data``。不开机，出什么错都不补 stop。"""
        return await self._call(
            "launch",
            str(index),
            target,
            timeout=START_LAUNCH_MARGIN_SECONDS + COMMAND_TIMEOUT_SECONDS,
            allow_nonzero_ok=True,
        )

    async def stop(
        self, index: str | int, *, force: bool = False, cancel_create: bool = False
    ) -> Any:
        args = [str(index)]
        if force:
            args.append("--force")
        if cancel_create:
            args.append("--cancel-create")
        return await self._call("stop", *args, timeout=STOP_PROCESS_TIMEOUT_SECONDS)

    async def shell(
        self,
        index: str | int,
        *command: str,
        timeout: float = 5,
    ) -> Any:
        args = [str(index), "--timeout", str(int(timeout)), "--", *command]
        return await self._call("shell", *args, timeout=float(timeout) + 10)

    async def servers(self) -> Any:
        """``modavd servers``：确保私有和脚本用的两个 adb server 在跑，报两个端口和在不在听。

        不放进调用方任务的进程组（:func:`~app.utils.common.process.scope.detached_process_context`）：
        任务的 Job 不许子进程脱离，modavd 想脱离着起的 adb server 就会留在 Job 里，手动停止任务时
        跟着被结束，而这两个 server 是各实例、各脚本共用的。"""
        return await asyncio.create_task(
            self._call("servers"), context=detached_process_context()
        )

    async def adb(
        self,
        index: str | int,
        *args: str,
        timeout: float = 20.0,
        merge_stderr: bool = False,
    ) -> tuple[int, bytes, bytes]:
        """``modavd --root <根> --quiet adb <i> -- <参数…>``：在私有 server 上对这台实例跑 adb。

        不带 ``--json``：stdout 是 adb 的原始字节（截图就是 PNG），退出码是 adb 的；modavd 自己的错误
        和日志只写 stderr（``--quiet`` 只留警告）。``timeout`` 管 adb 命令本身，modavd 先起私有 server、
        补登记的等待另加 :data:`ADB_PASSTHROUGH_MARGIN_SECONDS`。返回 ``(退出码, stdout, stderr)``，
        ``merge_stderr`` 时 stderr 并进 stdout、第三项为空；起不来、超时抛 :class:`CLIError`。"""
        command = [
            str(self.exe),
            "--root",
            str(self.root),
            "--quiet",
            "adb",
            str(index),
            "--",
            *args,
        ]
        return await self._raw_runner(
            command, float(timeout) + ADB_PASSTHROUGH_MARGIN_SECONDS, merge_stderr
        )

    async def window(self, index: str | int, *, visible: bool) -> Any:
        """显示或隐藏一个已带窗口开机的实例。"""

        return await self._call("window", str(index), "show" if visible else "hide")

    async def install(self, index: str | int, apk: str | Path) -> Any:
        """在在线实例里安装 APK；游戏包可能很大，进程时限固定至少 900 秒。"""

        return await self._call(
            "install",
            str(index),
            str(apk),
            timeout=INSTALL_PROCESS_TIMEOUT_SECONDS,
        )

    async def update(
        self,
        action: str = "status",
        *,
        automas_version: str | None = None,
        source: str | None = None,
        cdk_dpapi: str | None = None,
        env: Mapping[str, str] | None = None,
        on_progress: Callable[[UpdateProgressEvent], None] | None = None,
    ) -> Any:
        """检查、准备和安装使用宿主指定的更新源，恢复只读取本机状态。"""
        args = [action]
        if automas_version and action in {"check", "prepare", "install"}:
            args.extend(("--automas-version", automas_version))
        if action != "recover" and (source is not None or cdk_dpapi is not None):
            args.extend(("--source", source or "github"))
            args.extend(("--cdk-dpapi", cdk_dpapi or ""))
        on_line = (
            None if on_progress is None else partial(_forward_progress, on_progress)
        )
        quick = action in {"status", "check", "recover"}
        return await self._call(
            "update",
            *args,
            timeout=UPDATE_QUICK_TIMEOUT_SECONDS
            if quick
            else UPDATE_LONG_TIMEOUT_SECONDS,
            env=env,
            on_stderr_line=on_line,
        )
