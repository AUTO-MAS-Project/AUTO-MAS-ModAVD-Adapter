"""厂商返回缺少编号的记录时，不能用余下记录推断设备删除。"""

import pytest
from auto_mas_core.devices import EmulatorRuntimePolicy
from mod_avd_adapter.avd.cli import ModAvdCli
from mod_avd_adapter.avd.manager import AvdManager


@pytest.mark.asyncio
async def test_invalid_index_aborts_full_enumeration(tmp_path, monkeypatch):
    cli = ModAvdCli(tmp_path)

    async def list_instances():
        return {"instances": [{"index": 0, "title": "kept"}, {"index": None}]}

    monkeypatch.setattr(cli, "list", list_instances)
    backend = AvdManager(
        tmp_path / "sdk/emulator/emulator.exe",
        10,
        False,
        cli=cli,
        runtime_policy=EmulatorRuntimePolicy(
            silence_enabled=lambda: False,
            block_ads_enabled=lambda: False,
            resource_path=tmp_path,
        ),
    )
    with pytest.raises(RuntimeError, match="无效或重复实例编号"):
        await backend.getInfo(None)
