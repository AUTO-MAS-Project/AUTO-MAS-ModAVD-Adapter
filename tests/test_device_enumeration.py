"""厂商返回缺少编号的记录时，不能用余下记录推断设备删除。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mod_avd_adapter import cli as commands
from mod_avd_adapter.cli import ModAvdCli
from mod_avd_adapter.driver import ModAvdDriver


@pytest.mark.asyncio
async def test_invalid_index_aborts_full_enumeration(tmp_path, monkeypatch):
    cli = ModAvdCli(tmp_path)

    async def list_instances():
        return {"instances": [{"index": 0, "title": "kept"}, {"index": None}]}

    monkeypatch.setattr(cli, "list", list_instances)
    with pytest.raises(RuntimeError, match="无效或重复实例编号"):
        await ModAvdDriver(cli).list_instances()


@pytest.mark.asyncio
async def test_create_needs_valid_initial_list(tmp_path, monkeypatch):
    cli = ModAvdCli(tmp_path)
    monkeypatch.setattr(cli, "list", AsyncMock(return_value={}))
    invoke = AsyncMock()
    monkeypatch.setattr(cli, "_call", invoke)
    with pytest.raises(RuntimeError, match="缺少 instances"):
        await cli.create(
            memory=6144, cpu=6, data_gb=64, fps=60, resolution=1080, engine="classic"
        )
    invoke.assert_not_called()


@pytest.mark.asyncio
async def test_timeout_never_stops_ambiguous_instances(tmp_path, monkeypatch):
    cli = ModAvdCli(tmp_path)
    monkeypatch.setattr(commands, "_wait_start_turn", AsyncMock())
    monkeypatch.setattr(
        cli,
        "list",
        AsyncMock(
            side_effect=[
                {"instances": []},
                {
                    "instances": [
                        {"index": 7, "status": "creating"},
                        {"index": 8, "status": "creating"},
                    ]
                },
            ]
        ),
    )
    stop = AsyncMock()
    monkeypatch.setattr(cli, "stop", stop)

    async def timeout(command, *args, timeout_handler, **kwargs):
        assert command == "create" and "--timeout" in args and "--resolution" in args
        await timeout_handler(SimpleNamespace(returncode=1))
        raise TimeoutError

    monkeypatch.setattr(cli, "_call", timeout)
    with pytest.raises(TimeoutError):
        await cli.create(
            memory=6144, cpu=6, data_gb=64, fps=60, resolution=1080, engine="classic"
        )
    stop.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_create_never_switches_to_another_instance(tmp_path, monkeypatch):
    cli = ModAvdCli(tmp_path)
    process = SimpleNamespace(returncode=None)
    monkeypatch.setattr(commands, "_CANCEL_POLL_SECONDS", 0)
    monkeypatch.setattr(cli, "_bridge_running", AsyncMock(return_value=False))
    monkeypatch.setattr(
        cli,
        "list",
        AsyncMock(
            side_effect=[
                {"instances": [{"index": i, "status": "creating"}]} for i in (7, 8)
            ]
        ),
    )

    async def stop(index, **kwargs):
        process.returncode = 1

    monkeypatch.setattr(cli, "stop", AsyncMock(side_effect=stop))
    await cli._stop_after_cancel(process, existing=set())
    cli.stop.assert_awaited_once_with("7", cancel_create=True)
