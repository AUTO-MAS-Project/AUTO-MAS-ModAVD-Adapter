"""安装目录与新建实例的动态配置。"""

from pathlib import Path

import pytest
from auto_mas_core import config_manager
from pydantic import ValidationError

from mod_avd_adapter.config import ModAvdGame
from mod_avd_adapter.constants import (
    CPU_CHOICES,
    DATA_PARTITION_RANGE_GB,
    DISPLAY_PRESETS,
    FPS_CHOICES,
    MEMORY_CHOICES_MB,
)
from mod_avd_adapter.paths import manager_key_exe
from mod_avd_adapter.settings import (
    validate_fps,
    validate_options,
    validate_resolution,
)


def test_installation_root_round_trip(tmp_path):
    root = tmp_path / "ModAVD"
    root.mkdir()
    key = manager_key_exe(root)
    for path in (root, key):
        game = ModAvdGame.model_validate({"info": {"path": str(path)}})
        assert game.info.path == key
        saved = game.model_dump(mode="json", context={"audience": "persist"})
        assert Path(saved["info"]["path"]) == key
        document = game.model_dump(mode="json", context={"audience": "api"})
        assert Path(document["info"]["path"]) == root
        hints = {item["field"]: item for item in document["ui"]["hints"]["info"]}
        assert hints["path"]["path_kind"] == "folder"
        assert (
            not {"stable_mode", "config_guard", "force_kill_before_launch"}
            & hints.keys()
        )
        assert ModAvdGame.model_validate({"info": document["info"]}).info.path == key


def test_creation_form_matches_instance_options():
    document = ModAvdGame().model_dump(mode="json", context={"audience": "api"})
    hints = {item["field"]: item for item in document["ui"]["hints"]["creation"]}
    for field, choices in {
        "engine": ("next", "classic"),
        "memory_mb": MEMORY_CHOICES_MB,
        "cpu": CPU_CHOICES,
        "fps": FPS_CHOICES,
        "resolution": DISPLAY_PRESETS,
    }.items():
        assert hints[field]["component"] == "select"
        assert [item["value"] for item in hints[field]["options"]] == list(choices)
    disk = hints["data_partition_gb"]
    assert (disk["min"], disk["max"]) == DATA_PARTITION_RANGE_GB
    memory, cores, partition = validate_options(None, None, None)
    assert document["creation"] == {
        "name": "",
        "engine": "next",
        "memory_mb": memory,
        "cpu": cores,
        "data_partition_gb": partition,
        "fps": validate_fps(None),
        "resolution": validate_resolution(None),
    }


def test_classic_engine_is_a_valid_creation_setting():
    creation = ModAvdGame.Creation.model_validate({"engine": "classic"})
    assert creation.model_dump()["engine"] == "classic"
    with pytest.raises(ValidationError):
        ModAvdGame.Creation.model_validate({"engine": "other"})


@pytest.mark.asyncio
async def test_restore_old_creation_draft_only_replaces_unsupported_values(tmp_path):
    path = tmp_path / "game.yaml"
    path.write_text(
        "creation: {memory_mb: 8192, cpu: 2, fps: null, resolution: 720, data_partition_gb: 8}",
        encoding="utf-8",
    )
    game = ModAvdGame()
    config_manager.register_root(game, path)
    try:
        await game.activate()
        defaults = ModAvdGame.Creation()
        assert game.creation.memory_mb == defaults.memory_mb
        assert game.creation.data_partition_gb == defaults.data_partition_gb
        assert game.creation.fps == defaults.fps
        assert (game.creation.cpu, game.creation.resolution) == (2, 720)
        with pytest.raises(ValidationError):
            ModAvdGame.Creation.model_validate({"memory_mb": 8192})
    finally:
        await config_manager.flush()
        config_manager.unregister_root(game)


@pytest.mark.asyncio
async def test_maintenance_progress_is_targeted_and_tag_is_virtual(monkeypatch):
    from itertools import count
    from unittest.mock import AsyncMock, Mock

    from mod_avd_adapter import updater
    from mod_avd_adapter.cli import ModAvdCli
    from mod_avd_adapter.control import Control
    from mod_avd_adapter.driver import ModAvdDriver

    game = ModAvdGame()
    control = Control(config=game)
    game._game_control = control
    send = AsyncMock()
    control.bind_progress(count(1), send)
    notify = Mock()
    monkeypatch.setattr(config_manager, "runtime_committed", notify)
    assert game.compute_tag() is None
    progress = updater.UpdateProgress(stage="downloading", status="running", percent=42)
    await control._publish_progress(progress)
    assert send.await_args.args[0]["percent"] == 42
    assert send.await_args.args[0]["seq"] == control.maintenance_snapshot["seq"]
    notify.assert_not_called()
    driver = ModAvdDriver(ModAvdCli(Path(".")))
    monkeypatch.setattr(control, "driver", AsyncMock(return_value=driver))
    monkeypatch.setattr(
        driver.updater, "status", AsyncMock(return_value={"updateAvailable": True})
    )
    await control.maintenance("check_update")
    assert "progress" not in control.maintenance_snapshot
    assert not control.busy
    snapshot = game.model_dump(mode="json", context={"audience": "api"})["ui"]
    assert snapshot["tag"]["color"] == "green"
    assert snapshot["maintenance"]["seq"] > send.await_args.args[0]["seq"]
    assert "ui" not in game.model_dump(mode="json", context={"audience": "persist"})
