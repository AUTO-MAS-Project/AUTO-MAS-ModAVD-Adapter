"""当前 ModAVD CLI 的开机与应用启动契约。全部测试使用模拟命令返回值。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import mod_avd_adapter.cli as cli_module
from mod_avd_adapter.applaunch import AppLaunchResult, launch_result_from_start
from mod_avd_adapter.cli import ModAvdCli, ProcessOutput
from mod_avd_adapter.driver import ModAvdDriver

PKG = "com.hypergryph.arknights"
OTHER = "com.miHoYo.hkrpg"

#: ``start --launch`` 失败时 modavd 的退出码（errs.ExitCode）
_EXIT = {"app_not_installed": 3, "timeout": 6, "app_launch_failed": 7}


def _instance(index: int, *, running: bool) -> dict:
    console = 21000 + index * 2
    return {
        "index": index,
        "name": f"mas_{index}",
        "title": f"mas_{index}",
        "status": "online" if running else "offline",
        "running": running,
        "window": running,
        "busy": "",
        "pid": 0,
        "serial": f"emulator-{console}",
        "adb_address": f"127.0.0.1:{console + 1}",
        "ports": {"console": console, "adb": console + 1, "grpc": 8554 + index},
        "config": {"memory_mb": 8192, "resolution": 720, "width": 1280, "height": 720},
    }


class FakeModAvd:
    """按参数回 ``--json`` 信封的 modavd，记下每一次调用（``--json`` 之后的参数）。"""

    def __init__(
        self,
        *,
        running: bool,
        app: dict | None = None,
        start_error: dict | None = None,
        launch_error: dict | None = None,
        closed_after_cleanup: bool = False,
    ) -> None:
        self.running = running
        self.app = (
            app
            if app is not None
            else {"ok": True, "state": "launched", "seconds": 1.5}
        )
        self.start_error = start_error
        self.launch_error = launch_error
        #: 竞态：后台清理（force-stop）之后用户把实例关了
        self.closed_after_cleanup = closed_after_cleanup
        self.calls: list[list[str]] = []

    @staticmethod
    def _ok(data: object, code: int = 0) -> ProcessOutput:
        return ProcessOutput(code, json.dumps({"ok": True, "data": data}), "")

    @staticmethod
    def _error(error: dict, code: int) -> ProcessOutput:
        return ProcessOutput(code, json.dumps({"ok": False, "error": error}), "")

    def _launch(self, rest: list[str]) -> ProcessOutput:
        index, package = int(rest[0]), rest[1]
        if self.launch_error is not None:
            return self._error(self.launch_error, 5)
        if not self.running:
            return self._error(
                {"code": "unsupported", "message": f"ModAVD 实例 {index} 没有在运行"}, 4
            )
        app = {"package": package, **self.app}
        exit_code = 0 if app.get("ok") is True else _EXIT[app["code"]]
        return self._ok({"instance": index, "app": app}, exit_code)

    def _start(self, rest: list[str]) -> ProcessOutput:
        if self.start_error is not None:
            code = self.start_error["code"]
            return ProcessOutput(
                _EXIT.get(code, 1),
                json.dumps({"ok": False, "error": self.start_error}),
                "",
            )
        index = int(rest[0])
        was_running = self.running
        self.running = True
        data: dict = {
            "instance": _instance(index, running=True),
            "launched": not was_running,
            "boot_seconds": 0 if was_running else 25.0,
            "total_seconds": 3.0 if was_running else 40.0,
            "warnings": [],
            "setup_pending": False,
        }
        exit_code = 0
        if "--launch" in rest:
            package = rest[rest.index("--launch") + 1]
            data["app"] = {"package": package, **self.app}
            if self.app.get("ok") is not True:
                exit_code = _EXIT[self.app["code"]]
        return self._ok(data, exit_code)

    def _shell(self, rest: list[str]) -> ProcessOutput:
        command = " ".join(rest[rest.index("--") + 1 :])
        output = ""
        if command == "pm list packages -3":
            output = f"package:{PKG}\npackage:{OTHER}\npackage:com.example.ime"
        elif command == "settings get secure default_input_method":
            output = "com.example.ime/.Ime"
        elif command.startswith("am force-stop") and self.closed_after_cleanup:
            self.running = False
        return self._ok({"exit_code": 0, "output": output})

    async def runner(self, args, timeout, timeout_handler=None, breakaway=False, **_):
        command = list(args[args.index("--json") + 1 :])
        self.calls.append(command)
        name, rest = command[0], command[1:]
        if name == "launch":
            return self._launch(rest)
        if name in ("info", "status"):
            return self._ok(_instance(int(rest[0]), running=self.running))
        if name == "start":
            return self._start(rest)
        if name == "shell":
            return self._shell(rest)
        if name == "stop":
            self.running = False
            return self._ok({"index": int(rest[0])})
        raise AssertionError(f"测试没有准备 modavd {name}")

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]

    def starts(self) -> list[list[str]]:
        return [call for call in self.calls if call[0] == "start"]


@pytest.fixture(autouse=True)
def _no_start_stagger(monkeypatch):
    # 真的开机之间要错开 2 秒；假的 modavd 不用等
    monkeypatch.setattr(cli_module, "START_STAGGER_SECONDS", 0.0)
    monkeypatch.setattr(cli_module, "_next_start_at", 0.0)


def _driver(tmp_path: Path, fake: FakeModAvd) -> ModAvdDriver:
    return ModAvdDriver(ModAvdCli(tmp_path, runner=fake.runner))


# ---- 开机带包 ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cold_open_launches_with_start(tmp_path):
    fake = FakeModAvd(running=False)
    driver = _driver(tmp_path, fake)

    info = await driver.open("0", PKG, window=True, timeout=300)

    assert info.app_launch == "launched"
    (start,) = fake.starts()
    assert start[start.index("--launch") + 1] == PKG
    assert "--window" in start  # 静默模式关着：带窗口开机
    # 刚开机没有别的游戏要结束，也不再自己等 /sdcard、发 monkey
    assert "shell" not in fake.names()
    assert "stop" not in fake.names()


@pytest.mark.asyncio
async def test_running_instance_stops_other_games_then_launches(tmp_path):
    fake = FakeModAvd(running=True, app={"ok": True, "state": "resumed"})
    driver = _driver(tmp_path, fake)

    info = await driver.open("0", PKG, window=True, timeout=300)

    assert info.app_launch == "resumed"
    names = fake.names()
    start_at = names.index("start")
    shells = [call for call in fake.calls[:start_at] if call[0] == "shell"]
    # 先结束其它第三方游戏（留下要跑的和输入法），再 start --launch
    kill = [" ".join(call[call.index("--") + 1 :]) for call in shells][-1]
    assert kill == f"am force-stop {OTHER}"
    start = fake.calls[start_at]
    assert start[start.index("--launch") + 1] == PKG
    # 已在运行：不带 --window，照它现在的方式接管
    assert "--window" not in start
    assert "shell" not in names[start_at:]


@pytest.mark.parametrize(
    ("app", "reason"),
    [
        ({"ok": True, "state": "launched"}, "launched"),
        ({"ok": True, "state": "resumed"}, "resumed"),
        ({"ok": True, "state": "already-running"}, "already-running"),
    ],
)
def test_state_maps_to_reason(app, reason):
    result = launch_result_from_start({"app": {"package": PKG, **app}}, PKG)
    assert result == AppLaunchResult(True, reason)


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("app_not_installed", "not-installed"),
        ("timeout", "launch-timeout"),
        ("app_launch_failed", "launch-timeout"),
    ],
)
@pytest.mark.parametrize("running", [False, True])
@pytest.mark.asyncio
async def test_app_failure_is_not_a_boot_failure(tmp_path, code, reason, running):
    fake = FakeModAvd(
        running=running,
        app={
            "ok": False,
            "seconds": 30.0,
            "code": code,
            "message": "没打开",
            "advice": "看一眼",
        },
    )
    driver = _driver(tmp_path, fake)

    info = await driver.open("0", PKG, window=True, timeout=300)

    # 实例照常开着：open 不抛、不补 stop、不重试 start
    assert info.app_launch == reason
    assert "stop" not in fake.names()
    assert len(fake.starts()) == 1
    assert fake.running


@pytest.mark.asyncio
async def test_boot_failure_still_raises_and_stops(tmp_path):
    """开机本身失败（错误信封）照旧：抛错，按原来的规矩补 stop。"""
    fake = FakeModAvd(
        running=False, start_error={"code": "timeout", "message": "开机超时"}
    )
    driver = _driver(tmp_path, fake)
    fake.running = False

    with pytest.raises(RuntimeError, match="开机超时"):
        await driver.open("0", PKG, window=True, timeout=300)
    assert "status" in fake.names()  # _stop_if_running 先看在不在跑


@pytest.mark.asyncio
async def test_adopt_failure_does_not_stop_running_instance(tmp_path):
    """接管已在运行的实例时 start 报错，不能把那台关掉。"""
    fake = FakeModAvd(running=True, start_error={"code": "internal", "message": "坏了"})
    driver = _driver(tmp_path, fake)

    with pytest.raises(RuntimeError, match="坏了"):
        await driver.open("0", PKG, window=True, timeout=300)
    assert "stop" not in fake.names()
    assert "status" not in fake.names()


# ---- 只拉应用（control.launch_app） ------------------------------------------------


#: ``launch_app`` 任何情况下都不能起这些命令（会开机或关机）
_NEVER_IN_LAUNCH_APP = {"start", "stop", "status"}


@pytest.mark.parametrize(
    ("app", "expected"),
    [
        ({"ok": True, "state": "launched"}, AppLaunchResult(True, "launched")),
        ({"ok": True, "state": "resumed"}, AppLaunchResult(True, "resumed")),
        (
            {"ok": True, "state": "already-running"},
            AppLaunchResult(True, "already-running"),
        ),
        (
            {"ok": False, "code": "app_not_installed", "message": "没装"},
            AppLaunchResult(False, "not-installed", "没装"),
        ),
        (
            {"ok": False, "code": "timeout", "message": "没到前台"},
            AppLaunchResult(False, "launch-timeout", "没到前台"),
        ),
        (
            {
                "ok": False,
                "code": "app_launch_failed",
                "message": "没有桌面启动入口",
                "advice": "指定 Activity",
            },
            AppLaunchResult(
                False, "launch-timeout", "没有桌面启动入口（建议：指定 Activity）"
            ),
        ),
    ],
)
@pytest.mark.asyncio
async def test_launch_app_uses_launch_command(tmp_path, app, expected):
    fake = FakeModAvd(running=True, app=app)
    driver = _driver(tmp_path, fake)

    result = await driver.launch_app("0", PKG)

    assert result == expected
    names = fake.names()
    assert not _NEVER_IN_LAUNCH_APP & set(names)
    # 先查在不在跑，再结束其它游戏，最后 modavd launch <i> <包名>
    assert names.index("info") < names.index("shell") < names.index("launch")
    assert fake.calls[-1] == ["launch", "0", PKG]


@pytest.mark.asyncio
async def test_launch_app_offline_does_nothing(tmp_path):
    fake = FakeModAvd(running=False)
    driver = _driver(tmp_path, fake)

    result = await driver.launch_app("0", PKG)

    assert result == AppLaunchResult(False, "boot-timeout", "实例没在运行")
    # 没在运行：不做后台清理、不发 launch、不开机
    assert not {"shell", "launch"} & set(fake.names())
    assert not _NEVER_IN_LAUNCH_APP & set(fake.names())


@pytest.mark.asyncio
async def test_launch_app_instance_closed_meanwhile(tmp_path):
    """竞态：info 说在跑，后台清理之后用户关了实例，launch 报 unsupported → boot-timeout，绝不开机。"""
    fake = FakeModAvd(running=True, closed_after_cleanup=True)
    driver = _driver(tmp_path, fake)

    result = await driver.launch_app("0", PKG)

    assert result == AppLaunchResult(False, "boot-timeout", "ModAVD 实例 0 没有在运行")
    assert "launch" in fake.names()
    assert not _NEVER_IN_LAUNCH_APP & set(fake.names())
    assert not fake.running


@pytest.mark.asyncio
async def test_launch_app_busy_is_launch_timeout(tmp_path):
    fake = FakeModAvd(
        running=True,
        launch_error={"code": "busy", "message": "正在关机", "advice": "等它关完"},
    )
    driver = _driver(tmp_path, fake)

    result = await driver.launch_app("0", PKG)

    assert result == AppLaunchResult(
        False, "launch-timeout", "正在关机（建议：等它关完）"
    )
    assert not _NEVER_IN_LAUNCH_APP & set(fake.names())


@pytest.mark.asyncio
async def test_cli_start_without_launch_still_rejects_nonzero_ok(tmp_path):
    """不带 --launch 时成功信封配非 0 退出码照旧算出错（原来的规矩不变）。"""

    async def odd(args, timeout, timeout_handler=None, breakaway=False, **_):
        command = list(args[args.index("--json") + 1 :])
        if command[0] == "start":
            return ProcessOutput(6, json.dumps({"ok": True, "data": {}}), "")
        return ProcessOutput(
            0, json.dumps({"ok": True, "data": {"running": False}}), ""
        )

    with pytest.raises(cli_module.CLIError):
        await ModAvdCli(tmp_path, runner=odd).start(0)
