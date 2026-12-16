"""安装前重新确认实例状态，更新进度以当前操作为准。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mod_avd_adapter import updater
from mod_avd_adapter.cli import ModAvdCli
from mod_avd_adapter.config import ModAvdGame
from mod_avd_adapter.control import Control
from mod_avd_adapter.driver import ModAvdDriver

_EMPTY = {"instances": []}


@pytest.fixture
def cli(tmp_path, monkeypatch):
    monkeypatch.setattr(
        updater, "update_settings", lambda: updater.UpdateSettings("github", "test", "")
    )
    monkeypatch.setattr(updater, "proxy_environment", lambda _: {})
    monkeypatch.setattr(updater, "Config", SimpleNamespace(proxy=None))
    cli = ModAvdCli(tmp_path)

    async def update(action, **kwargs):
        if action == "status":
            return {"updatable": True, "current_version": "v1.0"}
        if action == "prepare":
            return {"prepared_version": "v1.1"}
        if action == "install":
            assert updater.update_in_progress(tmp_path)
            return {"updated": True}
        if action == "check":
            return {
                "checked": True,
                "updatable": True,
                "latest_version": "v1.1",
                "current_version": "v1.0",
                "notices": ["新提示"],
            }
        raise AssertionError(action)

    monkeypatch.setattr(cli, "update", AsyncMock(side_effect=update))
    monkeypatch.setattr(cli, "list", AsyncMock(return_value=_EMPTY))
    return cli


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "before,after,expected",
    [
        ({}, _EMPTY, ["status"]),
        (_EMPTY, {"instances": [{"index": 0}]}, ["status", "prepare"]),
        (
            _EMPTY,
            {"instances": [{"index": 0, "running": True, "status": "online"}]},
            ["status", "prepare"],
        ),
        (
            _EMPTY,
            {"instances": [{"index": 0, "running": False, "status": "offline"}]},
            ["status", "prepare", "install"],
        ),
    ],
)
async def test_update_requires_confirmed_shutdown(cli, before, after, expected):
    cli.list.side_effect = [before, after]
    send = AsyncMock()
    operation = updater.Updater(cli).update(send)
    if "install" in expected:
        await operation
        assert send.await_args.args[0].status == "success"
    else:
        with pytest.raises(RuntimeError):
            await operation
        assert send.await_args.args[0].status == "failed"
    assert [call.args[0] for call in cli.update.await_args_list] == expected
    assert not updater.update_in_progress(cli.root)


@pytest.mark.asyncio
async def test_failed_update_does_not_mask_new_check(cli):
    game = ModAvdGame()
    control = Control(config=game)
    game._game_control = control
    control._driver = ModAvdDriver(cli)
    cli.list.return_value = {}
    with pytest.raises(RuntimeError, match="缺少 instances"):
        await control.maintenance("update")
    assert control.maintenance_snapshot["progress"]["status"] == "failed"
    snapshot = await control.maintenance("check_update")
    assert snapshot["update"]["updateAvailable"]
    assert snapshot["update"]["progress"]["message"] == "新提示"
    assert "progress" not in snapshot


@pytest.mark.asyncio
async def test_cancelled_install_releases_snapshot_and_control(cli):
    game = ModAvdGame()
    control = Control(config=game)
    game._game_control = control
    control._driver = ModAvdDriver(cli)
    update = cli.update.side_effect
    installing = asyncio.Event()

    async def blocked_install(action, **kwargs):
        if action == "install":
            installing.set()
            await asyncio.Future()
        return await update(action, **kwargs)

    cli.update.side_effect = blocked_install
    task = asyncio.create_task(control.maintenance("update"))
    try:
        await asyncio.wait_for(installing.wait(), timeout=2)
        assert control.busy and updater.update_in_progress(cli.root)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    assert not control.busy and not updater.update_in_progress(cli.root)
    assert control.maintenance_snapshot["progress"]["stage"] == "cancelled"


@pytest.mark.asyncio
async def test_recovery_precedes_refresh_and_keeps_backup_retry(cli, monkeypatch):
    game = ModAvdGame.model_validate({"info": {"path": cli.root}})
    control = Control(config=game)
    monkeypatch.setattr(updater, "resolve_cli", AsyncMock(return_value=cli))
    events = []

    async def update(action, **kwargs):
        events.append(action)
        return {"phase": "swapping"} if action == "status" else {"recovered": "ok"}

    cli.update.side_effect = update

    async def refresh():
        events.append("refresh")
        raise RuntimeError("list failed")

    async def sweep():
        events.append("retry")

    monkeypatch.setattr(control, "refresh", refresh)
    monkeypatch.setattr(control, "sweep_backups", sweep)
    await control.restore_resources()
    assert events == ["status", "recover", "refresh", "retry"]
