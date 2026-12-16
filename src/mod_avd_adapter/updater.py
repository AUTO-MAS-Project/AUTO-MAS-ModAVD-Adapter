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

"""ModAVD 维护触发器使用的版本检查、更新和中断恢复。"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from auto_mas_core import Config
from auto_mas_core.host.utils_common_proxy_env import proxy_environment
from auto_mas_core.utils import get_logger

from .cli import CLIError, ModAvdCli, UpdateProgressEvent, instance_items, resolve_cli
from .paths import root_key

logger = get_logger("ModAVD 更新")

#: 进度消息最密多久发一条（阶段变了照样等这么久，最后的结果不等）。
_PUBLISH_INTERVAL_SECONDS = 0.5
#: modavd 的 ``update.Status.phase``：换上做到一半（上次被打断）。
_PHASE_SWAPPING = "swapping"
_NUMBERS = re.compile(r"\d+")
#: 传了 Mirror 酱 CDK 的密文、modavd 却报 ``invalid_argument``（密文在这台机器上解不开）时，用空 CDK 再跑
#: 一次（更新源照旧，没有 CDK 时 modavd 从 GitHub 下），结果的提示里加上这一句。
CDK_UNREADABLE_NOTICE = "Mirror 酱 CDK 读不出，这次改从 GitHub 下载"
#: 启动时收拾上次没做完的换上（:func:`startup`）总共最多等这么久。
STARTUP_TIMEOUT_SECONDS = 30.0


@dataclass
class UpdateProgress:
    """推给界面的进度：``stage`` 是当前在做的事，``status`` 是 running / success / failed / idle。"""

    stage: str = "idle"
    status: str = "idle"
    message: str = ""
    percent: float | None = None
    downloadedBytes: int | None = None
    totalBytes: int | None = None
    speedBytesPerSec: float | None = None


@dataclass(frozen=True)
class UpdateSettings:
    """宿主当前的更新设置；CDK 密文不进对象表示和日志。

    ``source`` 是 ``github`` / ``mirrorchyan``；``cdk_dpapi`` 是 Mirror 酱 CDK 的 DPAPI 密文的 base64
    （MAS 配置里存的 ``DPAPI:<base64>`` 去掉前缀），空串表示不用 CDK。"""

    source: str
    automas_version: str
    cdk_dpapi: str = field(repr=False)


@dataclass(frozen=True)
class _Checked:
    """最近一次查更新的结果（``modavd update check`` 或 prepare / install 里顺带查的）。"""

    source: str
    latest_version: str = ""
    required_automas: str = ""
    check_error: str = ""


# 替换文件期间仍可能收到设备只读查询，复用最后一份已验证的停机快照。
_instance_snapshots: dict[str, list[dict[str, Any]]] = {}
type Publish = Callable[[UpdateProgress], Awaitable[None]]


def update_in_progress(root: str | Path) -> bool:
    return root_key(root) in _instance_snapshots


def instances_snapshot(root: str | Path) -> list[dict[str, Any]]:
    """换上期间用的实例列表：换上前最后一次 ``modavd list`` 的 ``instances``，没有就空。"""
    return list(_instance_snapshots.get(root_key(root), []))


# ---- 小工具 ----------------------------------------------------------------


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _numbers(text: str) -> list[int]:
    return [int(part) for part in _NUMBERS.findall(text)[:4]]


def _version_less(a: str, b: str) -> bool:
    """按数字段比较两个版本（``v0.9.0`` < ``v0.10.0``，``v5.8.0`` < ``5.10``），预发布标记不管。"""
    x, y = _numbers(a), _numbers(b)
    width = max(len(x), len(y))
    return x + [0] * (width - len(x)) < y + [0] * (width - len(y))


def _display(version: str) -> str:
    """给人看的版本写法：去掉开头的 ``v``。"""
    return re.sub(r"^v(?=\d)", "", version)


def _as_status(data: object) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise CLIError("internal", "modavd update 返回的数据不是对象")
    return data


def _error_text(error: CLIError) -> str:
    """modavd 的错误说明（message 原样，再带上建议）。"""
    return f"{error.message}（建议：{error.advice}）" if error.advice else error.message


def update_settings() -> UpdateSettings:
    if Config.setting.Update.Source == "GitHub":
        return UpdateSettings("github", Config.VERSION, "")
    settings = Config.setting.effective.Update.model_dump(
        mode="json", context={"audience": "persist"}
    )
    return UpdateSettings(
        "mirrorchyan",
        Config.VERSION,
        settings["MirrorChyanCDK"].removeprefix("DPAPI:").strip(),
    )


def _caller_options(settings: UpdateSettings) -> dict[str, str]:
    return {
        "automas_version": settings.automas_version,
        "source": settings.source,
        "cdk_dpapi": settings.cdk_dpapi,
    }


def _notices(data: Mapping[str, Any]) -> list[str]:
    """modavd 结果里的 ``notices``（比如 Mirror 酱出错改走 GitHub 的原因）。"""
    raw = data.get("notices")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str) and item.strip()]


async def _caller_update(
    cli: ModAvdCli,
    action: str,
    settings: UpdateSettings,
    *,
    env: Mapping[str, str] | None,
    on_progress: Callable[[UpdateProgressEvent], None] | None = None,
    with_cdk: bool = True,
) -> tuple[dict[str, Any], list[str]]:
    """带上 MAS 的更新源和 CDK 跑 ``modavd update <action>``，返回 ``(状态, 提示)``。

    提示是 modavd 结果里的 ``notices``；传了 CDK 而 modavd 报 ``invalid_argument``（解不开）时用空 CDK
    重试一次，提示前面加上 :data:`CDK_UNREADABLE_NOTICE`；别的错误、或重试又失败都原样抛。
    ``with_cdk=False`` 时这一步传空 CDK（更新源照旧）：已经准备好的版本换上时不用再要下载链接，
    带着 CDK 会让 Mirror 酱多计一次。"""
    options = _caller_options(settings)
    if not with_cdk:
        options["cdk_dpapi"] = ""
    try:
        data = _as_status(
            await cli.update(action, **options, env=env, on_progress=on_progress)
        )
        return data, _notices(data)
    except CLIError as error:
        if error.code != "invalid_argument" or not options["cdk_dpapi"]:
            raise
        logger.warning(
            f"{cli.root} 的 modavd 解不开 MAS 设置里的 Mirror 酱 CDK（update {action}），"
            "这次用空 CDK 重试"
        )
    data = _as_status(
        await cli.update(
            action, **{**options, "cdk_dpapi": ""}, env=env, on_progress=on_progress
        )
    )
    return data, [CDK_UNREADABLE_NOTICE, *_notices(data)]


def _with_notice(message: str, notices: list[str]) -> str:
    """把提示（去重、保持顺序）接在消息后面。"""
    notice = "；".join(dict.fromkeys(item.strip() for item in notices if item.strip()))
    return f"{message}；{notice}" if message and notice else (message or notice)


async def _stopped_instances(cli: ModAvdCli) -> list[dict[str, Any]]:
    """仅在每一台实例都能确认已停止时允许替换文件。"""
    items = instance_items(await cli.list())
    for item in items:
        if (
            item.get("running") is not False
            or item.get("busy")
            or item.get("status") not in {"offline", "create_failed"}
        ):
            raise ValueError(
                f"ModAVD 实例 {item['index']} 正在运行或状态未知，请先确认已关闭"
            )
    return items


class _Reporter:
    """CLI 输出回调只记录最新进度，发送等待不阻塞子进程输出。"""

    def __init__(self, publish: Publish):
        self.publish = publish
        self.progress = UpdateProgress()
        self._dirty = asyncio.Event()
        self._download: tuple[float, int] | None = None
        self._speed: float | None = None

    def set(self, stage: str, message: str, **fields: Any) -> None:
        self.progress = UpdateProgress(
            stage=stage, status="running", message=message, **fields
        )
        self._dirty.set()

    def __call__(self, event: UpdateProgressEvent) -> None:
        known = event.total_bytes > 0
        if event.stage == "downloading" and known:
            now = time.monotonic()
            if self._download is not None and now > self._download[0]:
                delta = event.done_bytes - self._download[1]
                if delta >= 0:
                    self._speed = delta / (now - self._download[0])
            self._download = (now, event.done_bytes)
        self.set(
            event.stage or "running",
            event.message,
            percent=event.percent if event.percent >= 0 else None,
            downloadedBytes=event.done_bytes if known else None,
            totalBytes=event.total_bytes if known else None,
            speedBytesPerSec=self._speed if event.stage == "downloading" else None,
        )

    async def run(self) -> None:
        while True:
            await self._dirty.wait()
            self._dirty.clear()
            await self.send(self.progress)
            await asyncio.sleep(_PUBLISH_INTERVAL_SECONDS)

    async def send(self, progress: UpdateProgress) -> None:
        try:
            await self.publish(progress)
        except Exception as error:  # noqa: BLE001 - 进度推送失败不改变更新结果
            logger.warning(f"推送 ModAVD 更新进度失败: {error}")


class Updater:
    """单个安装的更新状态。调用方持有控制器的操作锁，触发器负责等待与取消收尾。"""

    def __init__(self, cli: ModAvdCli) -> None:
        self.cli = cli
        self.checked: _Checked | None = None

    def _remember_check(self, data: dict, source: str) -> None:
        if data.get("checked") is True:
            self.checked = _Checked(
                source,
                latest_version=_text(data.get("latest_version")),
                required_automas=_text(data.get("required_automas")),
            )
        elif _text(data.get("check_error")):
            self.checked = _Checked(source, check_error=_text(data["check_error"]))

    async def status(self, *, check: bool = False) -> dict[str, Any]:
        settings = update_settings()
        if self.checked and self.checked.source != settings.source:
            self.checked = None
        data = None
        notices = []
        if check:
            self.checked = None
            try:
                data, notices = await _caller_update(
                    self.cli, "check", settings, env=proxy_environment(Config.proxy)
                )
                self._remember_check(data, settings.source)
            except CLIError as error:
                self.checked = _Checked(settings.source, check_error=_error_text(error))
        if data is None:
            try:
                data = _as_status(await self.cli.update("status"))
            except CLIError as error:
                data = {"not_updatable_reason": _error_text(error)}
        checked = self.checked
        updatable = data.get("updatable") is True
        current = _text(data.get("current_version"))
        latest = checked.latest_version if checked else ""
        available = bool(updatable and latest) and (
            not current or _version_less(current, latest)
        )
        required = checked.required_automas if checked else ""
        too_old = bool(
            available
            and required
            and settings.automas_version
            and _version_less(settings.automas_version, required)
        )

        result = {
            "currentVersion": current,
            "notUpdatableReason": ""
            if updatable
            else _text(data.get("not_updatable_reason")),
            "checkError": checked.check_error if checked else "",
            "latestVersion": latest,
            "updateAvailable": available,
            "requiredAutoMas": required if too_old else "",
            "preparedVersion": _text(data.get("prepared_version")) if updatable else "",
        }
        if notices:
            result["progress"] = asdict(
                UpdateProgress(message=_with_notice("", notices))
            )
        return result

    async def update(self, publish: Publish) -> None:
        reporter = _Reporter(publish)
        async with asyncio.TaskGroup() as tasks:
            sending = tasks.create_task(reporter.run())
            try:
                result = await self._install(reporter)
            except asyncio.CancelledError:
                sending.cancel()
                await reporter.send(
                    UpdateProgress(
                        stage="cancelled", status="failed", message="更新已取消"
                    )
                )
                raise
            except Exception as error:  # noqa: BLE001 - 将更新失败同时交给维护面板与触发器
                message = (
                    _error_text(error) if isinstance(error, CLIError) else str(error)
                )
                logger.warning(f"更新 ModAVD 失败：{message}")
                result = UpdateProgress(
                    stage="failed", status="failed", message=message
                )
            finally:
                sending.cancel()
        await reporter.send(result)
        if result.status == "failed":
            raise RuntimeError(result.message)

    async def _install(self, reporter: _Reporter) -> UpdateProgress:
        cli = self.cli
        settings = update_settings()
        env = proxy_environment(Config.proxy)
        reporter.set("checking", "正在查最新版本")
        status = _as_status(await cli.update("status"))
        if status.get("updatable") is not True:
            raise ValueError(status.get("not_updatable_reason") or "这个根目录不能更新")
        await _stopped_instances(cli)
        try:
            data, notices = await _caller_update(
                cli, "prepare", settings, env=env, on_progress=reporter
            )
        except CLIError:
            # 本次下载失败时仍可接着安装已校验过的本地包。
            data = _as_status(await cli.update("status"))
            if not data.get("prepared_version"):
                raise
            notices = []
        self._remember_check(data, settings.source)
        prepared = _text(data.get("prepared_version"))
        if prepared:
            try:
                items = await _stopped_instances(cli)
            except ValueError as error:
                raise ValueError(
                    f"{_display(prepared)} 已下载并核对好，{error}，关闭后可直接安装"
                ) from error
            key = root_key(cli.root)
            _instance_snapshots[key] = items
            try:
                reporter.set("installing", "正在换上新版")
                # 已经下载完成，安装时不用 CDK，避免重复计次。
                data, extra = await _caller_update(
                    cli,
                    "install",
                    settings,
                    env=env,
                    on_progress=reporter,
                    with_cdk=False,
                )
                notices.extend(extra)
            finally:
                _instance_snapshots.pop(key, None)
            self._remember_check(data, settings.source)
        updated = data.get("updated") is True
        message = _text(data.get("message")) or (
            "已更新" if updated else "已经是最新版本"
        )
        return UpdateProgress(
            stage="installed" if updated else "idle",
            status="success" if updated else "idle",
            message=_with_notice(message, notices),
        )


async def recover(root: Path) -> None:
    """先恢复上次中断的文件替换，再读取实例，恢复不依赖设备列表。"""
    try:
        async with asyncio.timeout(STARTUP_TIMEOUT_SECONDS):
            cli = await resolve_cli(root)
            if cli is None or update_in_progress(root):
                return
            data = _as_status(await cli.update("status"))
            if data.get("phase") == _PHASE_SWAPPING:
                data = _as_status(await cli.update("recover"))
                logger.info(
                    f"ModAVD 更新恢复：{data.get('recovered') or data.get('message')}"
                )
    except Exception as error:  # noqa: BLE001 - 更新恢复失败不能阻断启动
        logger.warning(f"ModAVD 更新恢复失败，保留恢复材料：{error}")
