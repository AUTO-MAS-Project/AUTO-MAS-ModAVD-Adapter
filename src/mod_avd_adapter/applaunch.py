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

"""从 ModAVD 的 start --launch 和 launch 结果区分开机与应用启动。"""

from dataclasses import dataclass
from typing import Any, Literal

from auto_mas_core.utils import get_logger

logger = get_logger("ModAVD 应用启动")
type LaunchReason = Literal[
    "launched",
    "resumed",
    "already-running",
    "not-installed",
    "boot-timeout",
    "launch-timeout",
]


@dataclass(frozen=True)
class AppLaunchResult:
    ok: bool
    reason: LaunchReason
    detail: str = ""


#: ``start --launch`` 成功时 ``data.app.state`` 的取值，和原因码同名。
_LAUNCH_STATES: dict[str, LaunchReason] = {
    "launched": "launched",
    "resumed": "resumed",
    "already-running": "already-running",
}
#: ``data.app.code`` → 原因码。没在表里的（``canceled`` 和以后新加的）按 ``launch-timeout``：应用没到前台。
_LAUNCH_FAILURES: dict[str, LaunchReason] = {
    "app_not_installed": "not-installed",
    "timeout": "launch-timeout",
    "app_launch_failed": "launch-timeout",
}


def launch_result_from_start(
    data: dict[str, Any], package: str, *, command: str = "start --launch"
) -> AppLaunchResult:
    """两个命令共用 app 结果。应用未到前台时不能据此关闭模拟器。"""
    app = data.get("app")
    if not isinstance(app, dict):
        logger.warning(f"modavd {command} 没有返回 app，按 {package} 没有到前台处理")
        return AppLaunchResult(
            False, "launch-timeout", f"modavd {command} 没有返回 app"
        )
    if app.get("ok") is True:
        state = app.get("state")

        if state not in _LAUNCH_STATES:
            return AppLaunchResult(
                False,
                "launch-timeout",
                f"modavd {command} 返回未知的应用启动状态 {state!r}",
            )
        reason = _LAUNCH_STATES[state]
        seconds = app.get("seconds")
        took = (
            f"（{seconds:.1f} 秒）"
            if isinstance(seconds, (int, float)) and not isinstance(seconds, bool)
            else ""
        )

        logger.info(f"{app.get('component') or package} 已到前台{took}，状态 {reason}")
        return AppLaunchResult(True, reason)
    code = str(app.get("code") or "")
    message = str(app.get("message") or "")
    advice = str(app.get("advice") or "")
    detail = message + (f"（建议：{advice}）" if advice else "")
    reason = _LAUNCH_FAILURES.get(code, "launch-timeout")
    logger.warning(
        f"modavd {command} 没能打开 {package}（{code or '没有错误码'}）: {detail or '没有说明'}"
    )
    return AppLaunchResult(False, reason, detail or code)
