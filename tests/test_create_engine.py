"""Exercise the adapter's create entry point using only a mock ModAVD runner."""

import json
from unittest.mock import AsyncMock

import pytest

from mod_avd_adapter import cli as commands
from mod_avd_adapter.cli import (
    CLASSIC_CREATION_REJECTED,
    CLIError,
    ModAvdCli,
    ProcessOutput,
)
from mod_avd_adapter.config import ModAvdGame
from mod_avd_adapter.constants import CPU_CHOICES, FPS_CHOICES, MEMORY_CHOICES_MB
from mod_avd_adapter.control import Control
from mod_avd_adapter.driver import ModAvdDriver


def _next_status():
    return {
        "next": {"marker": {"ok": True, "problem": ""}},
        "components": [
            {"id": "platform-tools", "installed": True, "optional": False},
            {"id": "emulator", "installed": True, "optional": False},
            {"id": "system-image", "installed": True, "optional": False},
            {"id": "kernelsu-next", "installed": True, "optional": True},
            {"id": "launcher", "installed": False, "optional": True},
        ],
        # This is separate Classic metadata, not evidence about Next.
        "kernelsu": {"installed": False},
    }


def _ok(data):
    return ProcessOutput(0, json.dumps({"ok": True, "data": data}), "")


class FakeManager:
    def __init__(self):
        self.version = "0.53.0"
        self.components = _next_status()
        self.items = []
        self.engine_checks = []
        self.precheck_error = None
        self.root_info = {}
        self.commands = []

    async def __call__(self, argv, *_args, **_kwargs):
        command = argv[argv.index("--json") + 1 :]
        self.commands.append(command)
        if command == ["version"]:
            assert "--root" not in argv
            return _ok({"version": self.version, "protocol": 2})
        assert "--root" in argv
        if command == ["components", "status", "--engine", "next"]:
            return _ok(self.components)
        if command[0] == "check":
            data = {"ready": True, "items": self.items, **self.root_info}
            if self.engine_checks is not None:
                data["engine_checks"] = self.engine_checks
            return _ok(data)
        if command == ["list"]:
            return _ok({"instances": [], **self.root_info})
        if command[0] == "create":
            if self.precheck_error is not None:
                return ProcessOutput(
                    1,
                    json.dumps({"ok": False, "error": self.precheck_error}),
                    "",
                )
            return _ok({"index": 6})
        pytest.fail(f"unexpected CLI call: {command[0]}")


@pytest.fixture
def driver(tmp_path, monkeypatch):
    manager = FakeManager()
    monkeypatch.setattr(commands, "_wait_start_turn", AsyncMock())
    exe = tmp_path / "fake-modavd.exe"
    exe.write_bytes(b"fixture only: runner is mocked")
    cli = ModAvdCli(tmp_path, exe=exe, runner=manager)
    return ModAvdDriver(cli), manager


@pytest.mark.asyncio
async def test_default_create_requests_next_after_preflight(driver):
    adapter, manager = driver
    # A missing Classic image and a failure in its acceleration probe do not
    # mean that Next is missing components. The final gate is ModAVD create.
    manager.items = [
        {"id": "components", "blocking": True, "ok": False},
        {"id": "emulator", "blocking": True, "ok": False},
        {"id": "acceleration", "blocking": True, "ok": False},
    ]
    manager.engine_checks = [
        {"kind": "classic", "ready": False},
        {"kind": "next", "ready": True},
    ]
    assert await adapter.create_instance("Example") == "6"
    assert manager.commands[:4] == [
        ["version"],
        ["components", "status", "--engine", "next"],
        ["check", "--memory", "6144"],
        ["list"],
    ]
    command = manager.commands[4]
    assert command[0] == "create"
    assert command[command.index("--engine") + 1] == "next"
    assert command[command.index("--title") + 1] == "Example"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version", "flag"),
    [
        ("0.50.1", False),
        ("0.51.0", True),
        ("v0.53.9+build", True),
        ("0.53.10", True),
        ("0.53.0-rc", True),
    ],
)
async def test_classic_is_explicit_except_on_older_classic_only_release(
    driver, version, flag
):
    adapter, manager = driver
    manager.version = version
    assert await adapter.create_instance(engine="classic") == "6"
    assert [command[0] for command in manager.commands] == [
        "version",
        "check",
        "version",
        "list",
        "create",
    ]
    command = manager.commands[-1]
    if flag:
        assert command[command.index("--engine") + 1] == "classic"
    else:
        assert "--engine" not in command


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["0.50.1", "0.51.1"])
async def test_old_version_requests_upgrade_or_classic_without_creating(
    driver, version
):
    adapter, manager = driver
    manager.version = version
    with pytest.raises(RuntimeError, match=r"0\.52\.0.+经典 Android 14"):
        await adapter.create_instance()
    assert manager.commands == [["version"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [None, "dev", "not-a-version"])
async def test_unknown_version_never_silently_uses_the_cli_default(driver, version):
    adapter, manager = driver
    manager.version = version
    with pytest.raises(RuntimeError, match="无法识别 ModAVD 的版本"):
        await adapter.create_instance(engine="classic")
    assert manager.commands == [["version"]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ident", "advice"),
    [
        ("system-image", "components fetch --engine next"),
        ("emulator", "重新安装"),
        ("kernelsu-next", "KernelSU"),
        ("platform-tools", "ADB"),
    ],
)
async def test_missing_next_requirement_aborts_before_list_or_create(
    driver, ident, advice
):
    adapter, manager = driver
    next(row for row in manager.components["components"] if row["id"] == ident)[
        "installed"
    ] = False
    with pytest.raises(RuntimeError, match=advice):
        await adapter.create_instance()
    assert manager.commands == [
        ["version"],
        ["components", "status", "--engine", "next"],
    ]


@pytest.mark.asyncio
async def test_missing_next_ksu_row_does_not_use_root_or_classic_ksu(driver):
    adapter, manager = driver
    manager.components["components"].pop(3)
    manager.components["kernelsu"] = {"installed": True}
    with pytest.raises(RuntimeError, match="随包 KernelSU"):
        await adapter.create_instance()
    assert len(manager.commands) == 2


@pytest.mark.asyncio
async def test_bad_next_marker_even_if_emulator_files_are_present(driver):
    adapter, manager = driver
    manager.components["next"]["marker"] = {
        "ok": False,
        "problem": "自编标记与引擎不符",
    }
    with pytest.raises(RuntimeError, match="自编标记与引擎不符"):
        await adapter.create_instance()
    assert len(manager.commands) == 2


@pytest.mark.asyncio
async def test_new_required_component_blocks_but_optional_launcher_does_not(driver):
    adapter, manager = driver
    manager.components["components"].append(
        {"id": "future", "name": "New component", "installed": False, "optional": False}
    )
    with pytest.raises(RuntimeError, match="New component"):
        await adapter.create_instance()
    assert len(manager.commands) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("components", [{}, {"components": []}, None])
async def test_unscoped_or_invalid_status_does_not_create(driver, components):
    adapter, manager = driver
    manager.components = components
    with pytest.raises(RuntimeError, match="未返回完整的 Android 17 组件状态"):
        await adapter.create_instance()
    assert len(manager.commands) == 2


@pytest.mark.asyncio
async def test_next_still_requires_common_host_checks(driver):
    adapter, manager = driver
    manager.items = [
        {"id": "disk", "blocking": True, "ok": False, "reason": "磁盘不足"}
    ]
    with pytest.raises(RuntimeError, match="磁盘不足"):
        await adapter.create_instance()
    assert [command[0] for command in manager.commands] == [
        "version",
        "components",
        "check",
    ]


@pytest.mark.asyncio
async def test_engine_specific_failure_is_preserved_without_retrying_create(driver):
    adapter, manager = driver
    manager.items = [
        {"id": "components", "blocking": True, "ok": False, "reason": "没有经典镜像"}
    ]
    manager.precheck_error = {
        "code": "precheck_failed",
        "message": "Next 硬件加速不可用",
        "advice": "检查 Windows 虚拟化",
    }
    with pytest.raises(RuntimeError, match="Next 硬件加速不可用"):
        await adapter.create_instance()
    assert [command[0] for command in manager.commands] == [
        "version",
        "components",
        "check",
        "list",
        "create",
        "check",
    ]


@pytest.mark.asyncio
async def test_invalid_engine_never_calls_modavd(driver):
    adapter, manager = driver
    with pytest.raises(ValueError, match="引擎只能选"):
        await adapter.create_instance(engine="other")
    assert not manager.commands


@pytest.mark.asyncio
async def test_next_custom_resources_are_forwarded_unchanged(driver):
    adapter, manager = driver
    manager.version = "0.54.0"
    assert await adapter.create_instance(memory_mb=1536, cpu=3, fps=90) == "6"
    assert ["check", "--memory", "1536"] in manager.commands
    command = manager.commands[-1]
    assert command[0] == "create"
    for flag, value in (
        ("--engine", "next"),
        ("--memory", "1536"),
        ("--cpu", "3"),
        ("--fps", "90"),
    ):
        assert command[command.index(flag) + 1] == value


@pytest.mark.asyncio
async def test_next_keeps_the_managers_custom_memory_error(driver):
    adapter, manager = driver
    manager.version = "0.54.0"
    text = "ModAVD 原文：这个根支持的内存范围是 1024 到 12000 MB"
    manager.precheck_error = {"code": "invalid_argument", "message": text}
    with pytest.raises(ValueError) as error:
        await adapter.create_instance(memory_mb=1536)
    assert str(error.value) == text
    assert [cmd[0] for cmd in manager.commands].count("create") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "release", ["0.54.0", "v0.54.0-beta.1+build", "0.54.0-rc", "1.0.0"]
)
async def test_new_manager_rejects_classic_before_reservation(driver, release):
    adapter, manager = driver
    manager.version = release
    with pytest.raises(ValueError) as error:
        await adapter.create_instance(engine="classic", memory_mb=5120)
    assert str(error.value) == CLASSIC_CREATION_REJECTED
    assert manager.commands == [["version"]]
    commands._wait_start_turn.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reports", "allowed"),
    [
        (None, True),  # pre-engine-check managers: field omitted entirely
        ([{"kind": "next", "ready": False}], True),
        ([{"kind": "classic", "ready": True}, {"kind": "next", "ready": False}], True),
        (
            [
                {"kind": "classic", "ready": False, "missing": ["system-image"]},
                {"kind": "next", "ready": True},
            ],
            False,
        ),
    ],
)
async def test_legacy_classic_honors_only_its_engine_report(driver, reports, allowed):
    adapter, manager = driver
    manager.version = "0.53.10"
    manager.engine_checks = reports
    if allowed:
        assert await adapter.create_instance(engine="classic") == "6"
        command = manager.commands[-1]
        assert command[0] == "create"
        assert command[command.index("--engine") + 1] == "classic"
    else:
        with pytest.raises(
            RuntimeError, match="Android 14 运行环境未就绪.*Android 14 镜像"
        ):
            await adapter.create_instance(engine="classic")
        assert [command[0] for command in manager.commands] == ["version", "check"]
        commands._wait_start_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_classic_still_honors_common_host_check(driver):
    adapter, manager = driver
    manager.engine_checks = [{"kind": "classic", "ready": True}]
    manager.items = [
        {"id": "disk", "blocking": True, "ok": False, "reason": "磁盘不足"}
    ]
    with pytest.raises(RuntimeError, match="磁盘不足"):
        await adapter.create_instance(engine="classic")
    assert [command[0] for command in manager.commands] == ["version", "check"]
    commands._wait_start_turn.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("release", "offers_classic"),
    [("0.53.10", True), ("0.53.0-rc", True), ("0.54.0-rc", False), ("0.54.0", False)],
)
async def test_missing_next_image_suggests_only_supported_engine(
    driver, release, offers_classic
):
    adapter, manager = driver
    manager.version = release
    next(
        row for row in manager.components["components"] if row["id"] == "system-image"
    )["installed"] = False
    with pytest.raises(RuntimeError, match="components fetch --engine next") as error:
        await adapter.create_instance()
    assert ("或改选经典 Android 14" in str(error.value)) is offers_classic
    assert manager.commands == [
        ["version"],
        ["components", "status", "--engine", "next"],
    ]
    commands._wait_start_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_classic_cli_cannot_bypass_version_gate(driver):
    adapter, manager = driver
    manager.version = "0.54.0"
    with pytest.raises(CLIError) as error:
        await adapter.cli.create(
            memory=5120, cpu=6, data_gb=64, fps=60, resolution=1080, engine="classic"
        )
    assert (error.value.code, error.value.message) == (
        "invalid_argument",
        CLASSIC_CREATION_REJECTED,
    )
    assert manager.commands == [["version"]]
    commands._wait_start_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_manager_swap_while_waiting_does_not_dispatch_classic(
    driver, monkeypatch
):
    adapter, manager = driver

    async def replaced():
        adapter.cli.exe.write_bytes(b"new manager identity in a mock only")
        manager.version = "0.54.0"

    monkeypatch.setattr(commands, "_wait_start_turn", AsyncMock(side_effect=replaced))
    with pytest.raises(CLIError) as error:
        await adapter.cli.create(
            memory=5120, cpu=6, data_gb=64, fps=60, resolution=1080, engine="classic"
        )
    assert error.value.message == CLASSIC_CREATION_REJECTED
    assert all(c[0] != "create" for c in manager.commands)


def _entry(adapter, engine):
    game = ModAvdGame.model_validate(
        {"creation": {"engine": engine, "memory_mb": 5120}}
    )
    control = Control(config=game)
    control._driver = adapter
    game._game_control = control
    return game, control


def _ui(game):
    document = game.model_dump(mode="json", context={"audience": "api"})
    return {item["field"]: item for item in document["ui"]["hints"]["creation"]}


@pytest.mark.asyncio
async def test_real_sdk_creation_hints_follow_selected_manager(driver):
    adapter, manager = driver
    manager.version = "0.53.9"
    game, _ = _entry(adapter, "next")
    await adapter.cli.version()
    assert [item["value"] for item in _ui(game)["engine"]["options"]] == [
        "next",
        "classic",
    ]
    adapter.cli.exe.write_bytes(b"now represents replaced manager with new size")
    # Stale file identity must not show Classic while a replacement is checked.
    assert "engine" not in _ui(game)
    manager.version = "0.54.0"
    manager.root_info = {
        "engines": [
            {
                "kind": "next",
                "min_memory_mb": 512,
                "max_memory_mb": 24576,
                "min_cpu": 1,
                "max_cpu": 12,
                "fps_choices": [24, 30, 60, 90],
            }
        ]
    }
    # The existing list call refreshes identity and obtains the read-only hints.
    await adapter.cli.list()
    hints = _ui(game)
    assert "engine" not in hints
    assert hints["memory_mb"]["component"] == "number"
    assert (hints["memory_mb"]["min"], hints["memory_mb"]["max"]) == (512, 24576)
    assert (hints["cpu"]["min"], hints["cpu"]["max"]) == (1, 12)
    assert [item["value"] for item in hints["fps"]["options"]] == [24, 30, 60, 90]


@pytest.mark.asyncio
async def test_legacy_classic_creation_keeps_its_resource_dropdowns(driver):
    adapter, manager = driver
    manager.version = "0.53.0-rc"
    game, _ = _entry(adapter, "classic")
    await adapter.cli.version()
    hints = _ui(game)
    assert [item["value"] for item in hints["engine"]["options"]] == ["next", "classic"]
    for field, choices in (
        ("memory_mb", MEMORY_CHOICES_MB),
        ("cpu", CPU_CHOICES),
        ("fps", FPS_CHOICES),
    ):
        assert hints[field]["component"] == "select"
        assert [item["value"] for item in hints[field]["options"]] == list(choices)


@pytest.mark.asyncio
async def test_saved_classic_is_not_rewritten_by_view_or_trigger(driver):
    adapter, manager = driver
    manager.version = "0.54.0"
    game, control = _entry(adapter, "classic")
    await adapter.cli.version()
    assert [choice["value"] for choice in _ui(game)["engine"]["options"]] == ["next"]
    for create in (game.on_create_instance, control.create_instance):
        with pytest.raises(ValueError) as error:
            await create()
        assert str(error.value) == CLASSIC_CREATION_REJECTED
        saved = game.model_dump(mode="json", context={"audience": "persist"})
        assert (saved["creation"]["engine"], saved["creation"]["memory_mb"]) == (
            "classic",
            5120,
        )
    assert manager.commands == [["version"], ["version"], ["version"]]
    commands._wait_start_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_next_honors_its_own_host_readiness(driver):
    adapter, manager = driver
    manager.engine_checks = [
        {"kind": "classic", "ready": True},
        {"kind": "next", "ready": False},
    ]
    with pytest.raises(RuntimeError, match="Android 17 运行环境检查未通过"):
        await adapter.create_instance()
    assert [command[0] for command in manager.commands] == [
        "version",
        "components",
        "check",
    ]
