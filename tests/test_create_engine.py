"""Exercise the adapter's create entry point using only a mock ModAVD runner."""

import json
from unittest.mock import AsyncMock

import pytest

from mod_avd_adapter import cli as commands
from mod_avd_adapter.cli import ModAvdCli, ProcessOutput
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
        if command in (["check", "--memory", "6144"], ["check", "--memory", "5120"]):
            return _ok({"items": self.items, "engine_checks": self.engine_checks})
        if command == ["list"]:
            return _ok({"instances": []})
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
    cli = ModAvdCli(tmp_path, runner=manager)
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
    [("0.50.1", False), ("0.51.0", True), ("v0.53.0+build", True)],
)
async def test_classic_is_explicit_except_on_older_classic_only_release(driver, version, flag):
    adapter, manager = driver
    manager.version = version
    assert await adapter.create_instance(engine="classic") == "6"
    assert [command[0] for command in manager.commands] == [
        "version", "check", "list", "create"
    ]
    command = manager.commands[-1]
    if flag:
        assert command[command.index("--engine") + 1] == "classic"
    else:
        assert "--engine" not in command


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["0.50.1", "0.51.1"])
async def test_old_version_requests_upgrade_or_classic_without_creating(driver, version):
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
async def test_missing_next_requirement_aborts_before_list_or_create(driver, ident, advice):
    adapter, manager = driver
    next(row for row in manager.components["components"] if row["id"] == ident)["installed"] = False
    with pytest.raises(RuntimeError, match=advice):
        await adapter.create_instance()
    assert manager.commands == [["version"], ["components", "status", "--engine", "next"]]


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
    manager.components["next"]["marker"] = {"ok": False, "problem": "自编标记与引擎不符"}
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
    manager.items = [{"id": "disk", "blocking": True, "ok": False, "reason": "磁盘不足"}]
    with pytest.raises(RuntimeError, match="磁盘不足"):
        await adapter.create_instance()
    assert [command[0] for command in manager.commands] == ["version", "components", "check"]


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
        "version", "components", "check", "list", "create", "check"
    ]


@pytest.mark.asyncio
async def test_invalid_engine_never_calls_modavd(driver):
    adapter, manager = driver
    with pytest.raises(ValueError, match="引擎只能选"):
        await adapter.create_instance(engine="other")
    assert not manager.commands


@pytest.mark.asyncio
async def test_five_gb_requires_classic_without_changing_user_memory(driver):
    adapter, manager = driver
    with pytest.raises(ValueError, match="5 GB 仅适用于经典"):
        await adapter.create_instance(memory_mb=5120)
    assert not manager.commands
    assert await adapter.create_instance(memory_mb=5120, engine="classic") == "6"
    command = manager.commands[-1]
    assert command[command.index("--engine") + 1] == "classic"
    assert command[command.index("--memory") + 1] == "5120"


@pytest.mark.asyncio
async def test_next_honors_its_own_host_readiness(driver):
    adapter, manager = driver
    manager.engine_checks = [
        {"kind": "classic", "ready": True},
        {"kind": "next", "ready": False},
    ]
    with pytest.raises(RuntimeError, match="Android 17 运行环境检查未通过"):
        await adapter.create_instance()
    assert [command[0] for command in manager.commands] == ["version", "components", "check"]
