"""ModAvd 实例控制、资源占用与配置恢复。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import asdict
from itertools import count
from pathlib import Path
from typing import Any, BinaryIO
from uuid import UUID

from auto_mas_core import Config, LockTicket, config_manager
from auto_mas_core.adapters.game import (
    TRIGGER_TICKET,
    DeviceStatus,
    DeviceSubscribeError,
)
from auto_mas_core.devices import (
    DeviceInfo,
    DeviceRef,
    EmulatorExpect,
    InstanceSettings,
    ManagedEmulatorControl,
)
from auto_mas_core.utils import file_lock, get_logger
from PIL import Image

from . import updater
from .adb import AvdHostAdb
from .cli import NextCreationHints, resolve_cli
from .config import GAME_TYPE_KEY, ModAvdDevice, ModAvdGame
from .constants import AvdAdbInfo
from .driver import ModAvdDriver, instance_details
from .maafw_extras import avd_extras_supported, build_maafw_avd_config
from .paths import (
    is_manager_key,
    manager_key_exe,
    root_from_manager_exe,
    root_from_selected_path,
)

logger = get_logger("ModAvd 模拟器适配")


class Control(ManagedEmulatorControl[ModAvdGame, ModAvdDevice]):
    device_type = ModAvdDevice

    def __init__(self, config: ModAvdGame | None = None) -> None:
        super().__init__(config=config)
        self._driver: ModAvdDriver | None = None
        self._operation = asyncio.Lock()
        self._resources: dict[UUID, BinaryIO] = {}
        self._maintenance: dict[str, Any] = {}
        self._progress_seq: Iterator[int] = count(1)
        self._emit_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None

    @property
    def busy(self) -> bool:
        return self._operation.locked()

    async def driver(self) -> ModAvdDriver:
        if self._driver is None:
            root = self.installation_root(None)
            cli = await resolve_cli(root)
            if cli is None:
                raise RuntimeError(f"找不到 ModAVD 命令行：{root}")
            if self._driver is None:
                self._driver = ModAvdDriver(cli)
        return self._driver

    async def _refresh(self) -> None:
        driver = await self.driver()
        if updater.update_in_progress(driver.root):
            return
        # 先解析整批 list，再改配置。某一项异常时不能由剩余项推断设备被删除。
        devices = {
            str(item["index"]): (driver.device_info(item), instance_details(item))
            for item in await driver.list_instances()
        }
        async with config_manager.transaction():
            collection = self.config.devices
            for device in list(collection.values()):
                if device.info.index not in devices:
                    collection.remove(device.uid)
            await collection.commit()

            for index, (info, details) in devices.items():
                device = collection.get(index)
                if device is None:
                    collection.add(
                        self.device_type,
                        payload={
                            "info": {
                                "index": index,
                                "name": info.title,
                                "status": info.status,
                                "adb_address": info.adb_address,
                            },
                            "details": details,
                        },
                    )
                    await collection.commit()
                    continue
                device.info.name = info.title
                device.info.status = info.status
                device.info.adb_address = info.adb_address
                for field, value in details.items():
                    setattr(device.details, field, value)
                await device.commit()

    async def refresh(self) -> None:
        async with self.operation_scope(self._operation):
            await self._refresh()

    def _acquire_resource(self, uid: UUID) -> None:
        device = self.config.devices[uid]
        path = self.config.info.path
        if path is None:
            raise ValueError("尚未配置模拟器管理程序")
        identity = f"{GAME_TYPE_KEY}:{os.path.normcase(str(path.resolve()))}:{device.info.index}"
        key = hashlib.sha256(identity.encode()).hexdigest()
        directory = Path(tempfile.gettempdir()) / "AUTO-MAS" / "device-locks"
        directory.mkdir(parents=True, exist_ok=True)
        handle = (directory / key).open("a+b")
        try:
            file_lock.acquire(handle)
        except OSError as error:
            handle.close()
            raise DeviceSubscribeError(
                "设备已被其他托管或 MAS 进程占用", usage="其他设备任务"
            ) from error
        self._resources[uid] = handle

    async def _backup(self, uid: UUID) -> dict:
        settings = await self.read_settings(uid)
        return {
            key: value for key, value in settings.values().items() if value is not None
        }

    async def _retry_restore(self, uid: UUID) -> None:
        device = self.config.devices[uid]
        if device.session.backup:
            await self._write_settings(uid, device.session.backup)
            device.session.backup = {}
            await device.commit()
            await config_manager.flush()

    async def _on_device_subscribed(
        self, device_uid: UUID, expect: object | None
    ) -> None:
        if expect is not None and not isinstance(expect, EmulatorExpect):
            raise TypeError("模拟器期望须为 EmulatorExpect")
        self._acquire_resource(device_uid)
        async with self.operation_scope(self._operation):
            device = self.config.devices[device_uid]
            try:
                await self._retry_restore(device_uid)
            except Exception as error:  # noqa: BLE001 - 恢复失败须保留备份，下一次退订仍可重试
                logger.warning(f"上次配置仍未恢复，保留备份并继续本轮任务：{error}")
            if expect is not None:
                if not device.session.backup:
                    device.session.backup = await self._backup(device_uid)
                    await device.commit()
                    await config_manager.flush()
                await self.apply_expect(device_uid, expect)

    async def _on_device_unsubscribed(self, device_uid: UUID) -> None:
        if device_uid not in self._resources:
            return
        try:
            async with self.operation_scope(self._operation):
                await self._retry_restore(device_uid)
        finally:
            handle = self._resources.pop(device_uid, None)
            if handle is not None:
                try:
                    file_lock.release(handle)
                finally:
                    handle.close()

    async def apply_expect(self, uid: UUID, expect: EmulatorExpect) -> None:
        changes = {
            key: value
            for key, value in asdict(expect).items()
            if key in {"width", "height", "dpi"} and value is not None
        }
        await self._write_settings(uid, changes)

    async def open(
        self, device_uid: UUID, package: str | None = None, *, ticket: LockTicket
    ) -> None:
        self.check_subscription(device_uid, ticket)
        async with self.operation_scope(self._operation):
            driver = await self.driver()
            await driver.open(
                self.config.devices[device_uid].info.index,
                package or "",
                window=ticket is TRIGGER_TICKET
                or not Config.setting.Function.IfSilence,
                timeout=self.config.info.max_wait_time,
            )
            await self._refresh()

    async def close(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        self.check_subscription(device_uid, ticket)
        async with self.operation_scope(self._operation):
            driver = await self.driver()
            await driver.close(
                self.config.devices[device_uid].info.index,
                force=self.config.info.force_kill_on_close,
            )
            await self._refresh()

    async def _visible(self, uid: UUID, ticket: LockTicket, visible: bool) -> None:
        self.check_subscription(uid, ticket)
        async with self.operation_scope(self._operation):
            driver = await self.driver()
            await driver.set_visible(self.config.devices[uid].info.index, visible)
            await self._refresh()

    async def show(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        await self._visible(device_uid, ticket, True)

    async def hide(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        await self._visible(device_uid, ticket, False)

    async def minimize(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        self.check_subscription(device_uid, ticket)
        raise NotImplementedError("ModAVD 不提供窗口最小化")

    async def maximize(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        self.check_subscription(device_uid, ticket)
        raise NotImplementedError("ModAVD 不提供窗口最大化")

    async def launch_app(
        self, device_uid: UUID, package: str, *, ticket: LockTicket
    ) -> None:
        self.check_subscription(device_uid, ticket)
        async with self.operation_scope(self._operation):
            driver = await self.driver()
            result = await driver.launch_app(
                self.config.devices[device_uid].info.index, package
            )
            if not result.ok:
                raise RuntimeError(f"应用启动失败：{result.reason}: {result.detail}")

    async def open_store(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        self.check_subscription(device_uid, ticket)
        raise RuntimeError("应用商店启动失败：no-store")

    @property
    def allows_classic_creation(self) -> bool:
        return self._driver is not None and self._driver.cli.allows_classic_creation

    @property
    def next_creation_hints(self) -> NextCreationHints:
        if self._driver is not None:
            return self._driver.cli.next_creation_hints
        return NextCreationHints()

    async def create_instance(
        self, name: str | None = None, *, options: dict[str, int | str] | None = None
    ) -> UUID:
        # The saved engine must not silently become Next merely because an
        # alternate caller omitted the UI's options payload.
        chosen = dict(options or {})
        chosen.setdefault("engine", self.config.creation.engine)
        async with self.operation_scope(self._operation):
            driver = await self.driver()
            index = await driver.create_instance(name, **chosen)
            await self._refresh()
            return self.config.devices[index].uid

    async def delete_instance(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        self.check_subscription(device_uid, ticket)
        async with self.operation_scope(self._operation):
            device = self.config.devices[device_uid]
            driver = await self.driver()
            await driver.delete_instance(device.info.index)
            self.config.devices.remove(device_uid)
            await self.config.devices.commit()

    async def install_app(
        self, device_uid: UUID, path: Path, *, ticket: LockTicket
    ) -> None:
        self.check_subscription(device_uid, ticket)
        async with self.operation_scope(self._operation):
            driver = await self.driver()
            await driver.install_apk(self.config.devices[device_uid].info.index, path)

    async def overview_statuses(self) -> dict[str, DeviceStatus]:
        driver = await self.driver()
        return {
            str(item["index"]): driver.device_info(item).status
            for item in await driver.list_instances()
        }

    def supports_preview(self, uid: UUID) -> bool:
        return (self.installation_root(uid) / "extras" / "modavd_extras.dll").is_file()

    async def preview_frame(self, uid: UUID) -> Image.Image:
        driver = await self.driver()
        return await driver.preview_frame(self.config.devices[uid].info.index)

    async def device_info(self, uid: UUID) -> DeviceInfo:
        driver = await self.driver()
        return await driver.get_device(self.config.devices[uid].info.index)

    def resolve_device(self, uid: UUID) -> DeviceRef:
        return DeviceRef(
            GAME_TYPE_KEY,
            str(self.config.info.path),
            self.config.devices[uid].info.index,
        )

    def get_adb_path(self) -> Path | None:

        # 脚本通过专用 server 使用自己的 ADB，避免抢占系统的 5037 端口。
        return None

    async def read_settings(self, uid: UUID) -> InstanceSettings:
        driver = await self.driver()
        return await driver.read_settings(self.config.devices[uid].info.index)

    async def _write_settings(
        self,
        uid: UUID,
        changes: dict[str, int],
        expected: dict[str, int | None] | None = None,
    ) -> dict[str, int]:
        driver = await self.driver()
        return await driver.write_settings(
            self.config.devices[uid].info.index, changes, expected
        )

    async def write_settings(
        self,
        uid: UUID,
        changes: dict[str, int],
        expected: dict[str, int | None] | None,
        *,
        ticket: LockTicket,
    ) -> dict[str, int]:
        self.check_subscription(uid, ticket)
        async with self.operation_scope(self._operation):
            return await self._write_settings(uid, changes, expected)

    async def apply_stable_mode(self, uid: UUID, *, ticket: LockTicket) -> list[str]:
        """ModAVD 未定义稳定设置；保留受控入口，不修改任何设置。"""
        self.check_subscription(uid, ticket)
        return []

    async def sweep_backups(self) -> None:
        for device in list(self.config.devices.values()):
            if device.session.backup:
                try:
                    self._acquire_resource(device.uid)
                except DeviceSubscribeError:
                    continue
                try:
                    await self._on_device_unsubscribed(device.uid)
                except Exception as error:  # noqa: BLE001 - 单个实例恢复失败不影响其他实例
                    logger.warning(f"启动恢复失败，留待下次尝试：{error}")

    async def restore_resources(self) -> None:
        await updater.recover(self.installation_root(None))
        try:
            await self.refresh()
        except Exception as error:  # noqa: BLE001 - 设备列表暂不可用仍需恢复已有备份
            logger.warning(f"启动时读取实例失败，保留已登记设备并尝试恢复备份：{error}")
        await self.sweep_backups()

    async def close_resources(self) -> None:
        if self._driver is not None:
            await self._driver.watchdogs.close()

    @property
    def maintenance_snapshot(self):
        return dict(self._maintenance)

    def bind_progress(
        self,
        sequence: Iterator[int],
        emit: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        # 同次启用中控制器可能因安装路径变更而重建，旧消息不能覆盖新快照。
        self._progress_seq = sequence
        self._emit_progress = emit
        self._maintenance["seq"] = next(sequence)

    async def _publish_progress(self, progress: updater.UpdateProgress) -> None:
        seq = next(self._progress_seq)
        data = asdict(progress)
        self._maintenance.update(progress=data, seq=seq)
        if self._emit_progress is not None:
            # 原始错误仅随检查结果回读，不广播 CLI 错误明细。
            if progress.status == "failed":
                data = {**data, "message": ""}
            await self._emit_progress({**data, "seq": seq})

    async def maintenance(self, action: str) -> dict:
        async with self.operation_scope(self._operation):
            driver = await self.driver()
            try:
                if action == "components":
                    self._maintenance["components"] = await driver.cli.check()
                elif action in {"status", "check_update"}:
                    if action == "check_update":
                        self._maintenance.pop("progress", None)
                    self._maintenance["update"] = await driver.updater.status(
                        check=action == "check_update"
                    )
                elif action == "update":
                    self._maintenance.pop("progress", None)
                    try:
                        await driver.updater.update(self._publish_progress)
                    finally:
                        self._maintenance["update"] = await driver.updater.status()
                else:
                    raise ValueError("未知 ModAVD 维护操作")
            finally:
                self._maintenance["seq"] = next(self._progress_seq)
            return self.maintenance_snapshot

    async def adb_info(self, uid: UUID) -> AvdAdbInfo:
        driver = await self.driver()
        return await driver.adb_info(self.config.devices[uid].info.index)

    async def host_adb(self, uid: UUID) -> AvdHostAdb:
        driver = await self.driver()
        return await driver.host_adb(self.config.devices[uid].info.index)

    async def maafw_adb_extra(self, uid: UUID) -> dict[str, object]:
        info = await self.adb_info(uid)
        return build_maafw_avd_config(
            Path(info.adb_exe),
            info.adb_server_port,
            info.ports.console,
            modavd_root=self.installation_root(uid),
        )

    def supports_maafw_adb_extra_version(self, version: str | None) -> bool | None:
        return avd_extras_supported(version)

    def installation_root(self, uid: UUID | None) -> Path:
        path = self.config.info.path
        if path is None:
            raise ValueError("尚未配置 ModAVD 安装位置")
        return root_from_manager_exe(path)

    async def process_env(self, uid: UUID) -> dict[str, str] | None:
        driver = await self.driver()
        return dict(os.environ) | await driver.script_adb.environment()


def resolve_installation(raw: str) -> str:
    path = Path(raw)
    if is_manager_key(path):
        return str(path)
    return str(manager_key_exe(root_from_selected_path(path)))


async def search() -> list[ModAvdGame]:
    """ModAVD 安装根目录由用户选择，系统卸载列表不包含其 CLI。"""
    return []
