"""从用户在 AUTO-MAS 里选的路径认出 ModAVD 安装根目录。"""

import pytest

from mod_avd_adapter.config import ModAvdGame
from mod_avd_adapter.control import resolve_installation
from mod_avd_adapter.paths import manager_key_exe, root_from_selected_path

#: 根下可能被用户选中的路径，都应当落回同一个根。
SELECTED_UNDER_ROOT = [
    ("sdk", "emulator", "engine-next", "emulator.exe"),
    ("sdk", "emulator", "engine-next", "bin", "emulator.exe"),
    ("sdk", "emulator", "window", "fishtank.exe"),
    ("ModAVD.exe",),
]


def test_classic_manager_key_is_kept_as_selected(tmp_path):
    key = manager_key_exe(tmp_path / "ModAVD")
    assert resolve_installation(str(key)) == str(key)


def test_classic_manager_key_case_is_kept(tmp_path):
    mixed = tmp_path / "ModAVD" / "SDK" / "Emulator" / "Emulator.EXE"
    assert resolve_installation(str(mixed)) == str(mixed)


@pytest.mark.parametrize("parts", SELECTED_UNDER_ROOT)
def test_selected_program_resolves_to_installation_root(tmp_path, parts):
    root = tmp_path / "ModAVD"
    selected = root.joinpath(*parts)
    assert root_from_selected_path(selected) == root
    assert resolve_installation(str(selected)) == str(manager_key_exe(root))


def test_installation_directory_is_the_root(tmp_path):
    root = tmp_path / "ModAVD"
    root.mkdir()
    assert root_from_selected_path(root) == root
    assert resolve_installation(str(root)) == str(manager_key_exe(root))


def test_directory_below_an_sdk_named_folder_is_still_a_root(tmp_path):
    root = tmp_path / "sdk" / "ModAVD"
    root.mkdir(parents=True)
    assert root_from_selected_path(root) == root
    assert resolve_installation(str(root)) == str(manager_key_exe(root))


def test_directory_not_created_yet_below_sdk_is_still_the_root(tmp_path):
    # 配置允许先填一个还没建的安装目录；不能往上找到 sdk 把根认成它的上一级。
    root = tmp_path / "Games" / "sdk" / "NewModAVD"
    assert not root.exists()
    assert root_from_selected_path(root) == root
    assert resolve_installation(str(root)) == str(manager_key_exe(root))
    game = ModAvdGame.model_validate({"info": {"path": str(root)}})
    assert game.info.path == manager_key_exe(root)


def test_sdk_search_ignores_case(tmp_path):
    root = tmp_path / "ModAVD"
    selected = root / "SDK" / "Emulator" / "Engine-Next" / "Emulator.EXE"
    assert root_from_selected_path(selected) == root
    assert resolve_installation(str(selected)) == str(manager_key_exe(root))


@pytest.mark.parametrize(
    "parts",
    [
        ("sdk", "emulator", "emulator.exe"),
        *SELECTED_UNDER_ROOT,
    ],
)
def test_config_validator_accepts_any_path_inside_installation(tmp_path, parts):
    root = tmp_path / "ModAVD"
    root.mkdir()
    game = ModAvdGame.model_validate({"info": {"path": str(root.joinpath(*parts))}})
    assert game.info.path == manager_key_exe(root)


def test_config_validator_keeps_the_root(tmp_path):
    root = tmp_path / "ModAVD"
    root.mkdir()
    game = ModAvdGame.model_validate({"info": {"path": str(root)}})
    assert game.info.path == manager_key_exe(root)
