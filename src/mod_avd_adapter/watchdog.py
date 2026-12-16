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

"""按安装监控实例。控制器释放时只结束观察，不关闭实例。"""

import asyncio

import psutil
from auto_mas_core.devices.process import detached_process_context
from auto_mas_core.utils import get_logger

from .cli import CLIError, ModAvdCli
from .constants import (
    WATCHDOG_INTERVAL_SECONDS,
    WATCHDOG_PROBE_TIMEOUT_SECONDS,
    WATCHDOG_STRIKES,
)

logger = get_logger("ModAVD 冻结监控")

#: 判冻结后 ``modavd stop --force`` 失败时隔这么多秒重试，最多重试这么多次。
WATCHDOG_KILL_RETRY_SECONDS = 5.0
WATCHDOG_KILL_RETRIES = 3


def process_cpu_seconds(process: psutil.Process) -> float | None:
    """模拟器进程累计的 CPU 时间（冻结看门狗的判据之一）；进程没了、读不到返回 ``None``。"""
    try:
        times = process.cpu_times()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None
    return float(times.user + times.system)


class Watchdogs:
    def __init__(self, cli: ModAvdCli):
        self.cli = cli
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self.frozen: set[str] = set()

    async def start(self, index: str, pid: int) -> None:
        await self.stop(index)
        try:
            process = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return
        # 常驻观察由控制器收尾，不能占用会阻止插件停用的业务任务组。
        task = asyncio.create_task(
            self._watch(index, process),
            name=f"avd-watchdog-{index}",
            context=detached_process_context(),
        )
        self._tasks[index] = task
        task.add_done_callback(lambda finished: self._finished(index, finished))

    def _finished(self, index: str, task: asyncio.Task[None]) -> None:
        if self._tasks.get(index) is task:
            del self._tasks[index]
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.warning(f"ModAVD 实例 {index} 冻结监控退出：{error}")

    async def stop(self, index: str) -> None:
        self.frozen.discard(index)
        task = self._tasks.pop(index, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def _watch(self, index: str, process: psutil.Process) -> None:
        misses = 0
        previous = process_cpu_seconds(process)
        while True:
            await asyncio.sleep(WATCHDOG_INTERVAL_SECONDS)
            if not process.is_running():
                return
            responsive = await self._probe(index)
            cpu = process_cpu_seconds(process)
            idle = cpu is not None and previous is not None and cpu <= previous
            previous = cpu
            if responsive or not idle:
                misses = 0
                continue
            misses += 1
            logger.warning(
                f"ModAVD 实例 {index} ADB 无响应且 CPU 未活动，第 {misses}/{WATCHDOG_STRIKES} 次"
            )
            if misses >= WATCHDOG_STRIKES:
                await self._stop_frozen(index, process)
                return

    async def _probe(self, index: str) -> bool:
        try:
            result = await self.cli.shell(
                index, "echo", "ok", timeout=WATCHDOG_PROBE_TIMEOUT_SECONDS
            )
        except CLIError:
            return False
        return (
            isinstance(result, dict)
            and result.get("exit_code") == 0
            and str(result.get("output") or "").strip().endswith("ok")
        )

    async def _stop_frozen(self, index: str, process: psutil.Process) -> None:
        for attempt in range(WATCHDOG_KILL_RETRIES + 1):
            if attempt:
                await asyncio.sleep(WATCHDOG_KILL_RETRY_SECONDS)
            if not process.is_running():
                return
            self.frozen.add(index)
            try:
                await self.cli.stop(index, force=True)
                return
            except CLIError as error:
                logger.warning(
                    f"ModAVD 实例 {index} 冻结，强制关闭失败：{error.message}"
                )
        logger.error(f"ModAVD 实例 {index} 冻结，重试后仍未能关闭")
