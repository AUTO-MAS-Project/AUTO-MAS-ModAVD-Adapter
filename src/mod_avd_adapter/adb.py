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

"""脚本专用 ADB 环境与宿主私有 ADB 通道。"""

from __future__ import annotations

from auto_mas_core.devices.process import runner as _utils_process_runner
from auto_mas_core.utils import get_logger

from . import updater
from .cli import CLIError, ModAvdCli, map_cli_error
from .constants import ADB_NO_LOCAL_SCAN_ENV

logger = get_logger("ModAVD ADB")


class ScriptAdb:
    """脚本使用独立 server，不能让脚本的 ADB 回到系统端口 5037。"""

    def __init__(self, cli: ModAvdCli):
        self.cli = cli
        self.port: int | None = None

    async def environment(self) -> dict[str, str]:
        if updater.update_in_progress(self.cli.root):
            raise RuntimeError("ModAVD 正在更新，更新完再用")
        try:
            # 先由 modavd 脱离任务进程组启动 server，避免脚本的输出管道被继承。
            data = await self.cli.servers()
        except CLIError as error:
            if error.code == "port_conflict" or self.port is None:
                raise map_cli_error(error) from error
            logger.warning(
                f"查询脚本 ADB 失败，沿用本安装上次确认的端口：{error.message}"
            )
        else:
            port = (
                data.get("script_adb_server_port") if isinstance(data, dict) else None
            )
            if type(port) is not int or not 0 < port <= 65535:
                raise RuntimeError("modavd servers 未返回有效的脚本 ADB 端口")
            self.port = port
        return {"ANDROID_ADB_SERVER_PORT": str(self.port), **ADB_NO_LOCAL_SCAN_ENV}


class AvdHostAdb:
    """宿主命令返回退出码与文本，截图保留 PNG 字节。"""

    def __init__(self, cli: ModAvdCli, native_index: str) -> None:
        self._cli = cli
        self.native_index = str(native_index)

    def _updating(self) -> bool:
        """MAS 自己的换上正在跑：每次调用都看，这期间不起 modavd。"""
        return updater.update_in_progress(self._cli.root)

    async def __call__(self, *args: str, timeout: float = 20.0) -> tuple[int, str]:
        if self._updating():
            return -1, "ModAVD 正在更新，更新完再用"
        try:
            code, output, _ = await self._cli.adb(
                self.native_index, *args, timeout=timeout, merge_stderr=True
            )
        except CLIError as error:
            return -1, error.message
        return code, _utils_process_runner.decode_bytes(output).strip()

    async def screencap_png(self, timeout: float = 30.0) -> bytes:
        """``exec-out screencap -p`` 的 PNG 字节；失败抛 ``RuntimeError``。"""
        if self._updating():
            raise RuntimeError("ModAVD 正在更新，更新完再用")
        try:
            code, data, error = await self._cli.adb(
                self.native_index, "exec-out", "screencap", "-p", timeout=timeout
            )
        except CLIError as exc:
            raise RuntimeError(
                f"ModAVD 实例 {self.native_index} 截图失败: {exc.message}"
            ) from exc
        if code != 0 or not data.startswith(b"\x89PNG"):
            detail = _utils_process_runner.decode_bytes(error).strip()
            raise RuntimeError(
                f"ModAVD 实例 {self.native_index} 截图失败（返回码 {code}）: {detail[-200:]}"
            )
        return data
