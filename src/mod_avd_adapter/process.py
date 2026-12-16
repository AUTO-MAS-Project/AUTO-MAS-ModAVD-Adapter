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

"""ModAVD 子进程执行、进度流和取消收尾。"""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from auto_mas_core.devices.process import current_process_scope
from auto_mas_core.devices.process import runner as _utils_process_runner
from auto_mas_core.utils import get_logger

logger = get_logger("ModAVD 进程")
STOP_PROCESS_TIMEOUT_SECONDS = 90
#: 边读边回调 stderr 时单行的上限（进度行很短；超长的行丢掉，不影响结果）。
_STREAM_LINE_LIMIT = 1024 * 1024


@dataclass(frozen=True)
class ProcessOutput:
    """子进程的独立输出。``stdout`` 是 JSON，``stderr`` 只包含日志。"""

    returncode: int
    stdout: str
    stderr: str


class CLIError(RuntimeError):
    """``modavd --json`` 的错误信封。"""

    def __init__(
        self,
        code: str,
        message: str,
        advice: str = "",
        returncode: int | None = None,
        details: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.advice = advice
        self.returncode = returncode
        #: 错误信封里的 ``details``（可选，值都是字符串，比如 busy 的 ``reason``）
        self.details: dict[str, str] = dict(details or {})


ProcessTimeoutHandler = Callable[
    [asyncio.subprocess.Process], Coroutine[Any, Any, None]
]
#: 按位置收 ``(参数, 时限, 超时收尾, 脱离任务组)``；要边读 stderr 或换环境时另带关键字
#: ``env`` / ``on_stderr_line``（只在用到时传，别的调用点照旧四个位置参数）。
Runner = Callable[..., Awaitable[ProcessOutput]]
#: ``modavd adb`` 透传用：收 ``(参数, 时限, 是否把 stderr 并进 stdout)``，返回
#: ``(退出码, stdout 原始字节, stderr 原始字节)``；起不来、超时抛 :class:`CLIError`。
RawRunner = Callable[[Sequence[str], float, bool], Awaitable[tuple[int, bytes, bytes]]]


async def _collect(
    process: asyncio.subprocess.Process,
    on_stderr_line: Callable[[str], None] | None,
) -> tuple[bytes, bytes]:
    """读完 stdout 和 stderr；给了 ``on_stderr_line`` 时 stderr 按行边读边回调。"""
    if on_stderr_line is None:
        return await process.communicate()
    assert process.stdout is not None and process.stderr is not None
    stderr_stream = process.stderr

    async def read_stderr() -> bytes:
        chunks: list[bytes] = []
        while True:
            try:
                line = await stderr_stream.readline()
            except ValueError:
                # 超长的一行：丢掉这一段，接着读
                continue
            if not line:
                return b"".join(chunks)
            chunks.append(line)
            text = _utils_process_runner.decode_bytes(line).strip()
            if not text:
                continue
            try:
                on_stderr_line(text)
            except Exception as error:  # noqa: BLE001 - 回调出错不影响命令本身
                logger.warning(f"处理 modavd 输出失败: {error}")

    stdout, stderr = await asyncio.gather(process.stdout.read(), read_stderr())
    await process.wait()
    return stdout, stderr


async def run_process(
    args: Sequence[str],
    timeout: float,
    timeout_handler: ProcessTimeoutHandler | None = None,
    breakaway: bool = False,
    *,
    env: Mapping[str, str] | None = None,
    on_stderr_line: Callable[[str], None] | None = None,
) -> ProcessOutput:
    """启动一次 modavd；命令超时回收 CLI，任务停止仍由任务进程组统一清理。

    参数按 :data:`Runner` 的位置约定收：``ModAvdCli._call`` 按位置传四个参数。``env`` 是子进程的
    整份环境（``None`` 继承 MAS 的）；``on_stderr_line`` 给了就按行边读边回调 stderr（``update``
    的进度），否则一次读完。参数列表不进日志和错误（``update`` 的 ``--cdk-dpapi`` 在里面）。"""

    extra: dict[str, Any] = {}
    if env is not None:
        extra["env"] = dict(env)
    if on_stderr_line is not None:
        extra["limit"] = _STREAM_LINE_LIMIT
    try:
        process = await _utils_process_runner.create_subprocess(
            *args,
            breakaway=breakaway,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **extra,
        )
    except (OSError, ValueError) as exc:
        raise CLIError("internal", f"启动 modavd 失败: {exc}") from exc

    try:
        stdout, stderr = await asyncio.wait_for(
            _collect(process, on_stderr_line), timeout
        )
    except (asyncio.CancelledError, TimeoutError) as exc:

        async def cleanup() -> None:
            try:
                scope = current_process_scope.get()
                if timeout_handler is not None and not (
                    scope is not None and scope.closed
                ):
                    async with asyncio.timeout(STOP_PROCESS_TIMEOUT_SECONDS):
                        await timeout_handler(process)
            except TimeoutError:
                logger.warning("modavd 实例收尾超时，转入 CLI 强制清理")
            except Exception as error:  # noqa: BLE001 - CLI 仍须回收
                logger.warning(f"modavd 收尾失败: {error}")
            finally:
                await _utils_process_runner.stop_process(process)

        closing = asyncio.create_task(cleanup())
        closing.add_done_callback(
            lambda task: None if task.cancelled() else task.exception()
        )
        try:
            await _utils_process_runner.wait_for_process_cleanup(
                closing, timeout=STOP_PROCESS_TIMEOUT_SECONDS + 10
            )
        except Exception as error:
            if isinstance(exc, asyncio.CancelledError):
                raise exc from error
            raise CLIError(
                "timeout", f"modavd 命令超过 {timeout:.0f} 秒未结束"
            ) from error
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise CLIError("timeout", f"modavd 命令超过 {timeout:.0f} 秒未结束") from exc

    return ProcessOutput(
        process.returncode or 0,
        _utils_process_runner.decode_bytes(stdout),
        _utils_process_runner.decode_bytes(stderr),
    )


async def run_raw_process(
    args: Sequence[str], timeout: float, merge_stderr: bool
) -> tuple[int, bytes, bytes]:
    """跑一次不带 ``--json`` 的 modavd（``adb`` 透传）：stdout 原样按字节交回，退出码是 adb 的。

    超时或被取消时连同它起的 adb 一起结束（modavd 退出不会带走子进程）。"""
    try:
        process = await _utils_process_runner.create_subprocess(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT
            if merge_stderr
            else asyncio.subprocess.PIPE,
        )
    except (OSError, ValueError) as exc:
        raise CLIError("internal", f"启动 modavd 失败: {exc}") from exc
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except (asyncio.CancelledError, TimeoutError) as exc:
        with suppress(Exception):
            await _utils_process_runner.stop_process(process, kill_tree=True)
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise CLIError("timeout", f"modavd adb 超过 {timeout:.0f} 秒未结束") from exc
    return process.returncode or 0, stdout or b"", stderr or b""
