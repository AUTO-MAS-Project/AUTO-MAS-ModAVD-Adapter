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

"""ModAVD 实例驱动。设备操作由 Control 串行调度。"""

import asyncio
from pathlib import Path
from typing import Any, NoReturn

import psutil
from auto_mas_core.devices import DeviceInfo, DeviceStatus, InstanceSettings
from auto_mas_core.utils import get_logger
from PIL import Image

from . import settings, updater
from .adb import AvdHostAdb, ScriptAdb
from .applaunch import AppLaunchResult, LaunchReason, launch_result_from_start
from .cli import CLIError, ModAvdCli, instance_items, map_cli_error
from .constants import (
    DEFAULT_CPU,
    DEFAULT_CREATION_ENGINE,
    DEFAULT_FPS,
    DEFAULT_MEMORY_MB,
    KEEP_PACKAGES,
    RECOMMENDED_MEMORY_MB,
    AvdAdbInfo,
    CreationEngine,
    InstancePorts,
)
from .preview import capture_frame
from .watchdog import Watchdogs

logger = get_logger("ModAVD 驱动")

# The root-level check can report these for the Classic engine. Next gets its own
# components/marker verdict and the manager still checks the chosen engine on create.
_ROOT_ENGINE_CHECKS = {"components", "emulator", "acceleration"}
_NEXT_REQUIRED = {
    "platform-tools": "ADB 平台工具",
    "emulator": "新引擎",
    "system-image": "Android 17 Google Play 镜像",
    "kernelsu-next": "随包 KernelSU",
}


def _require_next_components(result: object, *, allows_classic_creation: bool) -> None:
    malformed = "ModAVD 未返回完整的 Android 17 组件状态，请更新或修复 ModAVD。"
    if not isinstance(result, dict):
        raise RuntimeError(malformed)
    rows = result.get("components")
    next_info = result.get("next")
    marker = next_info.get("marker") if isinstance(next_info, dict) else None
    if (
        not isinstance(rows, list)
        or not isinstance(marker, dict)
        or not isinstance(marker.get("ok"), bool)
    ):
        raise RuntimeError(malformed)
    entries: dict[str, dict[str, Any]] = {}
    for entry in rows:
        ident = entry.get("id") if isinstance(entry, dict) else None
        if (
            not isinstance(ident, str)
            or not ident
            or ident in entries
            or not isinstance(entry.get("installed"), bool)
            or not isinstance(entry.get("optional"), bool)
        ):
            raise RuntimeError(malformed)
        entries[ident] = entry
    missing = {
        ident: label
        for ident, label in _NEXT_REQUIRED.items()
        if not entries.get(ident, {}).get("installed")
    }
    for ident, row in entries.items():
        if ident not in _NEXT_REQUIRED and not row["optional"] and not row["installed"]:
            name = row.get("name")
            missing[ident] = name if isinstance(name, str) and name else ident
    actions = []
    if not marker["ok"]:
        detail = marker.get("problem")
        actions.append(
            detail if isinstance(detail, str) and detail else "新引擎自编标记未通过校验"
        )
    if not marker["ok"] or {"emulator", "kernelsu-next"} & missing.keys():
        actions.append("请更新或重新安装包含新引擎和 KernelSU 的 ModAVD 整包")
    if {"system-image", "platform-tools"} & missing.keys():
        actions.append(
            "请在 ModAVD 中补全 Android 17 组件（components fetch --engine next）"
        )
    if missing and not actions:
        actions.append("请在 ModAVD 中补全相应组件")
    if missing or actions:
        reason = (
            "缺少或未通过校验的组件：" + "、".join(missing.values()) + "。"
            if missing
            else ""
        )
        fallback = "，或改选经典 Android 14。" if allows_classic_creation else "。"
        raise RuntimeError(reason + "。".join(actions) + fallback)


def map_status(status: str | None, busy: str | None = "") -> DeviceStatus:
    """把 modavd 的状态字符串翻译成公共 ``DeviceStatus``（:mod:`.cli` 只交回原样的字符串）。"""

    busy_value = (busy or "").strip().lower()
    status_value = (status or "").strip().lower()
    # 新建的初始化（后台开机、装输入法和执行桥、关机）做完前一律是新建中，不管那几次开机从外面看像什么
    if status_value == "creating" or busy_value == "creating":
        return DeviceStatus.CREATING
    if busy_value == "stopping":
        return DeviceStatus.CLOSEING
    if busy_value:
        return DeviceStatus.STARTING
    if status_value == "starting":
        return DeviceStatus.STARTING
    if status_value == "create_failed":
        return DeviceStatus.CREATE_FAILED
    if status_value == "online":
        return DeviceStatus.ONLINE
    if status_value == "offline":
        return DeviceStatus.OFFLINE
    return DeviceStatus.STARTING


def _int_field(data: object, key: str) -> int | None:
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _ports_from_cli(item: dict[str, Any], idx: str) -> InstancePorts:
    """端口与序列号取自 CLI 实例记录，不从固定端口段推算。"""
    ports = item.get("ports")
    values = [_int_field(ports, key) for key in ("console", "adb", "grpc")]
    console, adb, grpc = values
    if console is None or adb is None or grpc is None:
        raise RuntimeError(f"modavd 没有给出 ModAVD 实例 {idx} 的端口")
    serial = item.get("serial")
    if not isinstance(serial, str) or not serial:
        raise RuntimeError(f"modavd 没有给出 ModAVD 实例 {idx} 的序列号")
    return InstancePorts(console, adb, grpc, serial)


def instance_details(item: dict[str, Any]) -> dict[str, Any]:
    idx = str(item["index"])
    config = item.get("config")
    ports = _ports_from_cli(item, idx)
    return {
        "memoryMb": _int_field(config, "memory_mb"),
        "cpu": _int_field(config, "cpu"),
        "fps": _int_field(config, "fps"),
        "dataPartitionGb": _int_field(config, "data_partition_gb"),
        "initialized": item.get("initialized") is True,
        "launcher": str(item.get("launcher") or ""),
        "renderer": str(item.get("renderer") or ""),
        "softwareRenderer": item.get("software_renderer") is True,
        "consolePort": ports.console,
        "adbPort": ports.adb,
        "grpcPort": ports.grpc,
    }


class ModAvdDriver:
    def __init__(self, cli: ModAvdCli):
        self.cli = cli
        self.root = cli.root
        self.watchdogs = Watchdogs(cli)
        self.updater = updater.Updater(cli)
        self.script_adb = ScriptAdb(cli)

    async def _raise_precheck(
        self, error: CLIError, memory: int | None, *, next_engine: bool = False
    ) -> NoReturn:
        if error.code == "precheck_failed":
            try:
                result = await self.cli.check(memory=memory)
            except CLIError:
                raise map_cli_error(error) from error
            self._check_items(result, next_engine=next_engine)
        raise map_cli_error(error) from error

    @staticmethod
    def _check_items(result: dict, *, next_engine: bool = False) -> None:
        for item in result.get("items", []):
            if next_engine and item.get("id") in _ROOT_ENGINE_CHECKS:
                continue
            if item.get("blocking") and item.get("ok") is False:
                reason = (
                    item.get("reason") or item.get("title") or "ModAVD 开机前检查未通过"
                )
                advice = item.get("advice")
                raise RuntimeError(f"{reason}。{advice}" if advice else reason)

    async def _instance_info(self, idx: str) -> dict[str, Any]:
        if updater.update_in_progress(self.root):
            raise RuntimeError("ModAVD 正在更新，更新完再用")
        try:
            item = await self.cli.info(idx)
        except CLIError as error:
            raise map_cli_error(error) from error
        if not isinstance(item, dict) or str(item.get("index")) != idx:
            raise RuntimeError(f"modavd info 未返回实例 {idx}")
        return item

    async def list_instances(self) -> list[dict[str, Any]]:
        if updater.update_in_progress(self.root):
            return updater.instances_snapshot(self.root)
        return instance_items(await self.cli.list())

    def device_info(self, item: dict[str, Any]) -> DeviceInfo:
        index = str(item["index"])
        status = map_status(item.get("status"), item.get("busy"))
        if index in self.watchdogs.frozen:
            status = DeviceStatus.ERROR
        pid = _int_field(item, "pid") or None
        started_at = None
        if pid is not None:
            try:
                started_at = psutil.Process(pid).create_time()
            except (psutil.Error, OSError):
                pid = None
        return DeviceInfo(
            str(item.get("title") or item.get("name") or index),
            status,
            item.get("adb_address") or "Unknown",
            process_id=pid,
            process_started_at=started_at,
            headless=not item["window"] if item.get("running") else None,
            creation_error=str(item.get("creation_error") or "")
            if status == DeviceStatus.CREATE_FAILED
            else "",
        )

    async def get_device(self, idx: str) -> DeviceInfo:
        if updater.update_in_progress(self.root):
            for item in updater.instances_snapshot(self.root):
                if str(item["index"]) == idx:
                    return self.device_info(item)
            raise RuntimeError(f"ModAVD 实例 {idx} 不存在")
        return self.device_info(await self._instance_info(idx))

    async def preview_frame(self, idx: str) -> Image.Image:
        """只在当前安装仍提供该实例时打开共享帧；竖屏实例还原为桌面朝向。"""
        item = await self._instance_info(idx)
        if not item.get("running"):
            raise RuntimeError("ModAVD 实例未运行")
        port = _ports_from_cli(item, idx).console
        config = item.get("config")
        portrait = isinstance(config, dict) and config.get("orientation") == "portrait"
        return await asyncio.to_thread(
            capture_frame, self.root, port, portrait=portrait
        )

    async def adb_info(self, idx: str) -> AvdAdbInfo:
        """给脚本配 adb 用的数据（:class:`~.constants.AvdAdbInfo`）：问一次 ``modavd list``，取根目录的
        ``adb_exe``、``adb_server_port`` 和这台实例的端口。MAS 正在换上新版时不起 modavd，直接报错。"""
        if updater.update_in_progress(self.root):
            raise RuntimeError("ModAVD 正在更新，更新完再用")
        try:
            data = await self.cli.list()
        except CLIError as error:
            raise map_cli_error(error) from error
        if not isinstance(data, dict):
            raise CLIError("internal", "modavd list 返回的数据不是对象")
        adb_exe = data.get("adb_exe")
        server_port = _int_field(data, "adb_server_port")
        if not isinstance(adb_exe, str) or not adb_exe or not server_port:
            raise RuntimeError("modavd list 没有给出 adb_exe / adb_server_port")

        item = next(
            (raw for raw in instance_items(data) if str(raw["index"]) == idx), None
        )
        if item is None:
            raise RuntimeError(f"ModAVD 实例 {idx} 不存在")
        return AvdAdbInfo(adb_exe, server_port, _ports_from_cli(item, idx))

    async def host_adb(self, idx: str) -> AvdHostAdb:
        """宿主进程对这台实例发 adb 命令的通道（``modavd adb``，见 :class:`AvdHostAdb`）。

        不先问实例在不在（省一个进程）：不在时每条命令由 modavd 报错。MAS 正在换上新版时报错。"""
        if updater.update_in_progress(self.root):
            raise RuntimeError("ModAVD 正在更新，更新完再用")
        return AvdHostAdb(self.cli, str(idx))

    async def set_visible(self, idx: str, visible: bool) -> None:
        # 无头实例无法补出窗口，任务设置可见性的失败不能中断托管。
        if updater.update_in_progress(self.root):
            return
        try:
            await self.cli.window(idx, visible=visible)
        except CLIError as error:
            logger.warning(f"实例 {idx} 显示窗口失败，忽略本轮设置: {error.message}")

    async def open(
        self, idx: str, package_name: str = "", *, window: bool, timeout: int
    ) -> DeviceInfo:
        """冷启动可指定窗口模式，接管已运行实例保留原模式。"""
        current = await self._instance_info(idx)
        running = current.get("running") is True
        if (
            map_status(current.get("status"), current.get("busy"))
            == DeviceStatus.CREATING
        ):
            raise RuntimeError(f"ModAVD 实例 {idx} 正在新建，等新建完成再开机")
        memory_mb = _int_field(current.get("config"), "memory_mb")
        recommended = RECOMMENDED_MEMORY_MB.get(package_name)
        if recommended and memory_mb is not None and memory_mb < recommended:
            logger.warning(
                f"ModAVD 实例 {idx} 内存 {memory_mb} MB，低于 {package_name} 的推荐值 {recommended} MB"
            )
        if running and package_name:
            await self.stop_background_games(idx, keep=package_name)
        self.watchdogs.frozen.discard(idx)
        try:
            data = await self.cli.start(
                idx,
                window=window and not running,
                timeout=timeout,
                launch=package_name or None,
                adopt=running,
            )
        except CLIError as error:
            await self._raise_precheck(error, memory_mb)
        if not isinstance(data, dict):
            raise CLIError("internal", "modavd start 返回的数据不是对象")
        result = launch_result_from_start(data, package_name) if package_name else None
        warnings = data.get("warnings")
        if isinstance(warnings, list):
            for warning in warnings:
                logger.warning(f"实例 {idx} modavd start: {warning}")
        for name in ("log_file", "logcat_file"):
            if data.get(name):
                logger.debug(f"实例 {idx} modavd {name}: {data[name]}")
        if data.get("setup_pending"):
            logger.warning(f"实例 {idx} modavd start: 一次性设置仍待完成")
        if isinstance(warnings, list) and any(
            any(word in str(warning) for word in ("写客体脚本", "推送"))
            for warning in warnings
        ):
            logger.warning(f"实例 {idx} 开机脚本步骤失败，重新调用 modavd start 补做")
            # 复用首次启动的应用结果，不重复拉起应用。
            data = await self.cli.start(idx, timeout=timeout, adopt=True)
        info = self.device_info(data["instance"])
        if result is not None:
            info.app_launch = result.reason
        if info.process_id is not None:
            await self.watchdogs.start(idx, info.process_id)
        logger.info(f"ModAVD 实例 {idx} 已{'接管' if running else '启动'}")
        return info

    async def launch_app(self, idx: str, package_name: str) -> AppLaunchResult:
        """只在运行中的实例拉起应用，不重开模拟器。"""
        current = await self._instance_info(idx)
        if current.get("running") is not True:
            logger.warning(f"ModAVD 实例 {idx} 没在运行，跳过启动 {package_name}")
            return AppLaunchResult(False, "boot-timeout", "实例没在运行")
        await self.stop_background_games(idx, keep=package_name)
        try:
            data = await self.cli.launch(idx, package_name)
        except CLIError as error:
            detail = error.message + (
                f"（建议：{error.advice}）" if error.advice else ""
            )
            # unsupported：实例没在运行（查完以后被关了）；busy（正在开机 / 关机）和别的错：应用没到前台
            reason: LaunchReason = (
                "boot-timeout" if error.code == "unsupported" else "launch-timeout"
            )
            logger.warning(
                f"modavd launch 没能打开 {package_name}（{error.code}）: {detail}"
            )
            return AppLaunchResult(False, reason, detail)
        if not isinstance(data, dict):
            return AppLaunchResult(
                False, "launch-timeout", "modavd launch 返回的数据不是对象"
            )
        return launch_result_from_start(data, package_name, command="launch")

    async def _shell(
        self, idx: str, command: str, timeout: float = 30.0
    ) -> tuple[int, str]:
        """在客体里跑一条 shell 命令（``modavd shell``），返回 ``(退出码, 合并输出)``。**不抛异常**：
        命令行报错时退出码为 -1、输出是它的说明。"""
        try:
            result = await self.cli.shell(idx, command, timeout=timeout)
        except CLIError as error:
            return -1, error.message
        if not isinstance(result, dict):
            return -1, "modavd shell 返回的数据不是对象"
        code = _int_field(result, "exit_code")
        return (-1 if code is None else code), str(result.get("output") or "").strip()

    async def stop_background_games(self, idx: str, keep: str) -> list[str]:
        """清理其他第三方应用，保留目标游戏、桌面与输入法。"""
        code, output = await self._shell(idx, "pm list packages -3")
        if code != 0:
            logger.warning(f"实例 {idx} 列第三方应用失败，跳过后台清理: {output}")
            return []
        packages = [
            line.split(":", 1)[1].strip()
            for line in output.splitlines()
            if line.startswith("package:")
        ]
        _, ime = await self._shell(idx, "settings get secure default_input_method")
        ime_package = ime.strip().split("/", 1)[0]
        targets = [
            package
            for package in packages
            if package != keep
            and package not in KEEP_PACKAGES
            and package != ime_package
        ]
        if not targets:
            return []
        await self._shell(
            idx, " ; ".join(f"am force-stop {package}" for package in targets)
        )
        logger.info(f"实例 {idx} 已结束后台应用: {targets}")
        return targets

    async def close(self, idx: str, *, force: bool) -> None:
        if updater.update_in_progress(self.root):
            return
        await self.watchdogs.stop(idx)
        try:
            # 当前 CLI 默认拒绝关闭正在初始化的新实例。
            await self.cli.stop(idx, force=force)
        except CLIError as error:
            raise map_cli_error(error) from error
        logger.info(f"ModAVD 实例 {idx} 已关闭")

    async def read_settings(self, idx: str) -> InstanceSettings:
        if updater.update_in_progress(self.root):
            return settings.instance_settings(None)
        return settings.instance_settings((await self._instance_info(idx))["config"])

    async def write_settings(
        self, idx: str, changes: dict, expected: dict | None = None
    ) -> dict[str, int]:
        item = await self._instance_info(idx)
        return await settings.write_settings(
            self.cli, idx, item["config"], changes, expected
        )

    async def create_instance(
        self,
        name: str | None = None,
        *,
        memory_mb: int | None = None,
        cpu: int | None = None,
        data_partition_gb: int | None = None,
        fps: int | None = None,
        resolution: int | None = None,
        engine: CreationEngine = DEFAULT_CREATION_ENGINE,
    ) -> str:
        """由 CLI 选择空闲编号，预检通过后创建单个实例。"""
        if updater.update_in_progress(self.root):
            raise RuntimeError("ModAVD 正在更新，更新完再新建实例")
        next_engine = engine == "next"
        try:
            # Before validating local settings or reserving any create slot:
            # a saved Classic option on a new manager needs an explicit change.
            await self.cli.create_engine_flag(engine)
        except CLIError as error:
            raise map_cli_error(error) from error
        if next_engine:
            # The manager owns the allowed Next memory/CPU ranges and frame
            # rates. Forward exact user values; do not clamp or apply a preset.
            _, _, data_gb = settings.validate_options(None, None, data_partition_gb)
            memory = DEFAULT_MEMORY_MB if memory_mb is None else memory_mb
            cores = DEFAULT_CPU if cpu is None else cpu
            refresh = DEFAULT_FPS if fps is None else fps
        else:
            memory, cores, data_gb = settings.validate_options(
                memory_mb, cpu, data_partition_gb
            )
            refresh = settings.validate_fps(fps)
        preset = settings.validate_resolution(resolution)
        try:
            if next_engine:
                _require_next_components(
                    await self.cli.next_components(),
                    allows_classic_creation=self.cli.allows_classic_creation,
                )
            check_result = await self.cli.check(memory=memory)
        except CLIError as error:
            raise map_cli_error(error) from error
        self._check_items(check_result, next_engine=next_engine)
        # A root may be ready because the other engine is installed. Only an
        # explicit negative report for the chosen engine blocks creation;
        # older managers without engine_checks keep their root-level check.
        if any(
            report.get("kind") == engine and report.get("ready") is False
            for report in check_result.get("engine_checks", [])
        ):
            if next_engine:
                raise RuntimeError(
                    "Android 17 运行环境检查未通过。请在 ModAVD 中检查新引擎运行环境。"
                )
            raise RuntimeError(
                "Android 14 运行环境未就绪。请在 ModAVD 中检查经典引擎和 Android 14 镜像。"
            )
        try:
            data = await self.cli.create(
                title=name,
                memory=memory,
                cpu=cores,
                data_gb=data_gb,
                fps=refresh,
                resolution=preset,
                engine=engine,
            )
        except CLIError as error:
            await self._raise_precheck(error, memory, next_engine=next_engine)
        if not isinstance(data, dict) or not str(data.get("index")).isdecimal():
            raise RuntimeError("modavd create 没有返回实例编号")
        return str(data["index"])

    async def delete_instance(self, idx: str) -> None:
        if updater.update_in_progress(self.root):
            raise RuntimeError("ModAVD 正在更新，更新完再删除实例")
        try:
            await self.cli.delete(idx)
        except CLIError as error:
            raise map_cli_error(error) from error
        await self.watchdogs.stop(idx)

    async def install_apk(self, idx: str, apk: Path) -> str:
        """在开着的实例里装一个 ``.apk``（``modavd install``，同包名覆盖安装、保留数据）。

        只收单个 ``.apk``：``.xapk`` / 拆分包不支持。返回安装结果行。"""
        if updater.update_in_progress(self.root):
            raise RuntimeError("ModAVD 正在更新，更新完再安装 APK")
        try:
            data = await self.cli.install(str(idx), apk)
        except CLIError as error:
            raise map_cli_error(error) from error
        if not isinstance(data, dict):
            raise CLIError("internal", "modavd install 返回的数据不是对象")
        output = str(data.get("output") or "Success")
        logger.info(f"已由 modavd install 给实例 {idx} 安装 {apk.name}")
        return output
