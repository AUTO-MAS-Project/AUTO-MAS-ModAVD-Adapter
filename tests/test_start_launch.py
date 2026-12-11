"""开机和拉应用走 ``modavd start <i> --launch <包名>``（ModAVD/ModAVD#503）。

假的 modavd 照 ModAVD 0.49 的 ``--json`` 契约回信封（``internal/emu/types.go`` 的 ``StartResult``、
``internal/emu/launchapp.go`` 的 ``AppLaunch``、``internal/cli/commands.go`` 的 ``exitStart``：打不开应用时
信封照样成功，退出码 3 / 6 / 7），不起任何进程、不碰真实安装和 adb。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from auto_mas_core.devices import EmulatorRuntimePolicy

import mod_avd_adapter.avd.cli as cli_module
import mod_avd_adapter.avd.manager as manager_module
from mod_avd_adapter.applaunch import AppLaunchResult
from mod_avd_adapter.avd.cli import ModAvdCli, ProcessOutput
from mod_avd_adapter.avd.manager import AvdManager, launch_result_from_start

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
        supports_launch: bool = True,
        launch_command: bool = False,
        app: dict | None = None,
        start_error: dict | None = None,
        launch_error: dict | None = None,
        closed_after_cleanup: bool = False,
    ) -> None:
        self.running = running
        self.supports_launch = supports_launch
        #: 有没有 ``modavd launch`` 命令（ModAVDManager#345 起）
        self.launch_command = launch_command
        self.app = app if app is not None else {"ok": True, "seconds": 1.5}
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

    @staticmethod
    def _entry(name: str, options: list[dict]) -> dict:
        return {
            "name": name,
            "usage": "",
            "summary": "",
            "details": "",
            "options": options,
        }

    def _help(self, rest: list[str]) -> ProcessOutput:
        start_options = [{"flag": "--timeout 秒", "help": ""}]
        if self.supports_launch:
            start_options.append({"flag": "--launch 包名[/Activity]", "help": ""})
        entries = [self._entry("start", start_options), self._entry("stop", [])]
        if self.launch_command:
            entries.append(self._entry("launch", []))
        if rest:
            entries = [entry for entry in entries if entry["name"] == rest[0]]
            if not entries:
                return self._error(
                    {"code": "usage", "message": f"没有 {rest[0]} 命令"}, 2
                )
        return self._ok({"usage": "modavd", "commands": entries})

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
        if name == "help":
            return self._help(rest)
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


def _manager(tmp_path: Path, fake: FakeModAvd, *, silence: bool = True) -> AvdManager:
    root = tmp_path / "ModAVD"
    exe = root / "sdk" / "emulator" / "emulator.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    cli = ModAvdCli(root, runner=fake.runner)

    async def no_raw(*_args):  # 新路上不该再经 modavd adb 拉应用
        raise AssertionError("新路上不该调 modavd adb")

    cli._raw_runner = no_raw
    return AvdManager(
        exe,
        300,
        False,
        cli=cli,
        runtime_policy=EmulatorRuntimePolicy(
            silence_enabled=lambda: silence,
            block_ads_enabled=lambda: False,
            resource_path=tmp_path,
        ),
    )


# ---- 开机带包 ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cold_open_launches_with_start(tmp_path):
    fake = FakeModAvd(running=False)
    manager = _manager(tmp_path, fake, silence=False)

    info = await manager.open("0", PKG)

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
    manager = _manager(tmp_path, fake, silence=False)

    info = await manager.open("0", PKG)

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
        # ModAVD 0.44–0.49 没有 state：按冷启动算
        ({"ok": True}, "launched"),
        ({"ok": True, "state": ""}, "launched"),
        ({"ok": True, "state": "something-new"}, "launched"),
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
    manager = _manager(tmp_path, fake)

    info = await manager.open("0", PKG)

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
    manager = _manager(tmp_path, fake)
    fake.running = False

    with pytest.raises(RuntimeError, match="开机超时"):
        await manager.open("0", PKG)
    assert "status" in fake.names()  # _stop_if_running 先看在不在跑


@pytest.mark.asyncio
async def test_adopt_failure_does_not_stop_running_instance(tmp_path):
    """接管已在运行的实例时 start 报错，不能把那台关掉。"""
    fake = FakeModAvd(running=True, start_error={"code": "internal", "message": "坏了"})
    manager = _manager(tmp_path, fake)

    with pytest.raises(RuntimeError, match="坏了"):
        await manager.open("0", PKG)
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
        ({"ok": True}, AppLaunchResult(True, "launched")),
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
    fake = FakeModAvd(running=True, launch_command=True, app=app)
    manager = _manager(tmp_path, fake)

    result = await manager.launch_app("0", PKG)

    assert result == expected
    names = fake.names()
    assert not _NEVER_IN_LAUNCH_APP & set(names)
    # 先查在不在跑，再结束其它游戏，最后 modavd launch <i> <包名>
    assert names.index("info") < names.index("shell") < names.index("launch")
    assert fake.calls[-1] == ["launch", "0", PKG]


@pytest.mark.asyncio
async def test_launch_app_offline_does_nothing(tmp_path):
    fake = FakeModAvd(running=False, launch_command=True)
    manager = _manager(tmp_path, fake)

    result = await manager.launch_app("0", PKG)

    assert result == AppLaunchResult(False, "boot-timeout", "实例没在运行")
    # 没在运行：不做后台清理、不发 launch、不开机
    assert not {"shell", "launch"} & set(fake.names())
    assert not _NEVER_IN_LAUNCH_APP & set(fake.names())


@pytest.mark.asyncio
async def test_launch_app_instance_closed_meanwhile(tmp_path):
    """竞态：info 说在跑，后台清理之后用户关了实例，launch 报 unsupported → boot-timeout，绝不开机。"""
    fake = FakeModAvd(running=True, launch_command=True, closed_after_cleanup=True)
    manager = _manager(tmp_path, fake)

    result = await manager.launch_app("0", PKG)

    assert result == AppLaunchResult(False, "boot-timeout", "ModAVD 实例 0 没有在运行")
    assert "launch" in fake.names()
    assert not _NEVER_IN_LAUNCH_APP & set(fake.names())
    assert not fake.running


@pytest.mark.asyncio
async def test_launch_app_busy_is_launch_timeout(tmp_path):
    fake = FakeModAvd(
        running=True,
        launch_command=True,
        launch_error={"code": "busy", "message": "正在关机", "advice": "等它关完"},
    )
    manager = _manager(tmp_path, fake)

    result = await manager.launch_app("0", PKG)

    assert result == AppLaunchResult(
        False, "launch-timeout", "正在关机（建议：等它关完）"
    )
    assert not _NEVER_IN_LAUNCH_APP & set(fake.names())


@pytest.mark.parametrize("supports_start_launch", [True, False])
@pytest.mark.asyncio
async def test_launch_app_without_launch_command_uses_adb(
    tmp_path, monkeypatch, supports_start_launch
):
    """命令行没有 launch 命令：走 modavd adb 老路，即使 start 有 --launch 也不用它。"""
    fake = FakeModAvd(
        running=True, supports_launch=supports_start_launch, launch_command=False
    )
    manager = _manager(tmp_path, fake)
    legacy: list[str] = []

    async def fake_ensure(run_adb, package_name, **kwargs):
        legacy.append(package_name)
        return AppLaunchResult(True, "resumed")

    monkeypatch.setattr(manager_module, "ensure_app_running", fake_ensure)

    result = await manager.launch_app("0", PKG)

    assert result == AppLaunchResult(True, "resumed")
    assert legacy == [PKG]
    assert "launch" not in fake.names()
    assert not _NEVER_IN_LAUNCH_APP & set(fake.names())


@pytest.mark.asyncio
async def test_help_launch_command_probe(tmp_path):
    fake = FakeModAvd(running=False, launch_command=True)
    cli = ModAvdCli(tmp_path, runner=fake.runner)
    assert await cli.launch_command_supported()
    fake.launch_command = False
    # exe 不在磁盘上，不缓存，再问一次
    assert not await cli.launch_command_supported()
    assert fake.calls[-1] == ["help"]

    async def broken(args, timeout, timeout_handler=None, breakaway=False, **_):
        return ProcessOutput(
            2, json.dumps({"ok": False, "error": {"code": "usage", "message": "?"}}), ""
        )

    assert not await ModAvdCli(tmp_path, runner=broken).launch_command_supported()


# ---- 旧命令行（没有 --launch） -----------------------------------------------------


@pytest.mark.asyncio
async def test_old_cli_without_launch_uses_legacy_path(tmp_path, monkeypatch):
    fake = FakeModAvd(running=False, supports_launch=False)
    manager = _manager(tmp_path, fake)
    legacy: list[str] = []

    async def fake_ensure(run_adb, package_name, **kwargs):
        legacy.append(package_name)
        return AppLaunchResult(True, "launched")

    monkeypatch.setattr(manager_module, "ensure_app_running", fake_ensure)

    info = await manager.open("0", PKG)

    assert info.app_launch == "launched"
    assert legacy == [PKG]
    (start,) = fake.starts()
    assert "--launch" not in start
    # 老路照旧：结束其它游戏、等 /sdcard/Android/data
    shells = [
        " ".join(call[call.index("--") + 1 :])
        for call in fake.calls
        if call[0] == "shell"
    ]
    assert "test -d /sdcard/Android/data" in shells


@pytest.mark.asyncio
async def test_help_start_probe(tmp_path):
    fake = FakeModAvd(running=False)
    cli = ModAvdCli(tmp_path, runner=fake.runner)
    assert await cli.start_supports_launch()
    fake.supports_launch = False
    # exe 不在磁盘上，不缓存，再问一次
    assert not await cli.start_supports_launch()
    assert fake.calls[-1] == ["help", "start"]


@pytest.mark.asyncio
async def test_help_start_failure_counts_as_unsupported(tmp_path):
    async def broken(args, timeout, timeout_handler=None, breakaway=False, **_):
        return ProcessOutput(
            2, json.dumps({"ok": False, "error": {"code": "usage", "message": "?"}}), ""
        )

    assert not await ModAvdCli(tmp_path, runner=broken).start_supports_launch()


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
