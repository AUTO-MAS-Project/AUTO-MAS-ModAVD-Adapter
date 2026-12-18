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

"""同一安装目录的身份与配置键。"""

from __future__ import annotations

import os
from pathlib import Path

from .constants import SDK_DIR


def root_key(root: str | Path) -> str:
    """根目录的规范化键，按它去重、按它查各张按根目录记的表（开机中、正在换上、更新状态与锁……）。

    按真实路径算（解开目录链接 / 符号链接）：管理器的根目录取自 ``Path(主程序).resolve()``，配置里登记的
    却可能是链接或别的写法，两边必须算出同一个键。路径不在时 ``realpath`` 照样给出规范化的结果。
    """
    try:
        return os.path.normcase(os.path.realpath(str(root)))
    except (OSError, ValueError):
        return os.path.normcase(os.path.abspath(str(root)))


def manager_key_exe(root: str | Path) -> Path:
    """这条安装的「主管理器程序」路径：``<根>\\sdk\\emulator\\emulator.exe``。

    它是 ``DeviceRef.manager_path`` 与实例锁的键，靠它反推根目录（:func:`root_from_manager_exe`），
    所以始终落在根目录下；只当键用，这个文件在不在都不影响（模拟器由 modavd 起）。
    """
    return Path(root) / SDK_DIR / "emulator" / "emulator.exe"


def root_from_manager_exe(manager_exe: str | Path) -> Path:
    """``<根>\\sdk\\emulator\\emulator.exe`` → ``<根>``。"""
    return Path(manager_exe).resolve().parents[2]


def is_manager_key(path: str | Path) -> bool:
    """是不是管理器键的形状：``<任意>\\sdk\\emulator\\emulator.exe``（大小写不敏感）。"""
    selected = Path(path)
    return (
        selected.name.casefold() == "emulator.exe"
        and selected.parent.name.casefold() == "emulator"
        and selected.parent.parent.name.casefold() == SDK_DIR.casefold()
    )


def root_from_selected_path(selected: str | Path) -> Path:
    """用户在 AUTO-MAS 里选的路径 → ModAVD 安装根目录。

    - 经典管理器键 ``<根>\\sdk\\emulator\\emulator.exe``：照旧往上三级；
    - ``<根>\\ModAVD.exe``：它所在的目录；
    - ``<根>\\sdk\\`` 下的其他文件（新引擎的 ``engine-next\\emulator.exe``、
      ``window\\fishtank.exe``……）：往上找名为 ``sdk`` 的那一级（大小写不敏感），
      它的上一级就是根；
    - 其他（目录）：本身就是根，哪怕它还不存在（配置允许先填一个以后才装的目录）。

    只有明确是程序（后缀 ``.exe``，或者已存在的文件）时才往上找 ``sdk``，免得
    ``D:\\Games\\sdk\\NewModAVD`` 这种还没建的目录被认成 ``D:\\Games``。除经典键沿用
    :func:`root_from_manager_exe` 外，结果都不 ``resolve``，和直接选目录时一致。
    """
    path = Path(selected)
    if is_manager_key(path):
        return root_from_manager_exe(path)
    if not (path.suffix.casefold() == ".exe" or path.is_file()):
        return path
    if path.name.casefold() == "modavd.exe":
        return path.parent
    for parent in path.parents:
        if parent.name.casefold() == SDK_DIR.casefold():
            return parent.parent
    return path
