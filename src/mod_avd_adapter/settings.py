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

"""实例创建、真实设置读取与写入冲突检查。"""

from typing import Any

from auto_mas_core.devices import FieldValue, InstanceSettings, SettingsConflictError

from .cli import CLIError, ModAvdCli, map_cli_error
from .constants import (
    CPU_CHOICES,
    DATA_PARTITION_RANGE_GB,
    DEFAULT_CPU,
    DEFAULT_DATA_PARTITION_GB,
    DEFAULT_FPS,
    DEFAULT_MEMORY_MB,
    DEFAULT_RESOLUTION,
    DISPLAY_PRESETS,
    FPS_CHOICES,
    MEMORY_CHOICES_MB,
)


def validate_resolution(resolution: int | None) -> int:
    value = DEFAULT_RESOLUTION if resolution is None else resolution
    if value not in DISPLAY_PRESETS:
        raise ValueError("ModAVD 的分辨率只能选 1080 或 720")
    return value


def validate_options(
    memory_mb: int | None, cpu: int | None, data_partition_gb: int | None
) -> tuple[int, int, int]:
    """新建 / 修改实例的三项参数：内存、核数只收固定档位，不做静默吸附。"""
    memory = DEFAULT_MEMORY_MB if memory_mb is None else int(memory_mb)
    cores = DEFAULT_CPU if cpu is None else int(cpu)
    data_gb = (
        DEFAULT_DATA_PARTITION_GB
        if data_partition_gb is None
        else int(data_partition_gb)
    )
    if memory not in MEMORY_CHOICES_MB:
        raise ValueError(
            "ModAVD 的内存只能选 "
            + " / ".join(f"{value // 1024} GB" for value in MEMORY_CHOICES_MB)
        )
    if cores not in CPU_CHOICES:
        raise ValueError(
            "ModAVD 的 CPU 核数只能选 " + " / ".join(str(v) for v in CPU_CHOICES)
        )
    low, high = DATA_PARTITION_RANGE_GB
    if not low <= data_gb <= high:
        raise ValueError(f"数据盘上限只能在 {low}–{high} GB 之间")
    return memory, cores, data_gb


def validate_fps(fps: int | None) -> int:
    """刷新率只收固定档位，不给就是默认 60。"""
    value = DEFAULT_FPS if fps is None else int(fps)
    if value not in FPS_CHOICES:
        raise ValueError(
            "ModAVD 的帧率只能选 " + " / ".join(str(v) for v in FPS_CHOICES)
        )
    return value


_RANGES: dict[str, tuple[int, int]] = {
    "width": (160, 4096),
    "height": (160, 4096),
    "dpi": (80, 640),
    "cpu": (1, 64),
    "memoryMb": (512, 65536),
    "fps": (1, 240),
}


def _as_int(raw: Any) -> int | None:
    """排除布尔值，只接受整数及没有小数部分的浮点值。"""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    return None


def validate_changes(changes: dict[str, Any]) -> dict[str, int]:
    """校验并归一化一批改动。非法输入直接抛，带上人能读的原因。"""
    if not changes:
        raise ValueError("没有要修改的设置项")

    cleaned: dict[str, int] = {}
    for name, raw in changes.items():
        if name not in _RANGES:
            raise ValueError(f"未知的设置项: {name}")
        value = _as_int(raw)
        if value is None:
            raise ValueError(f"设置项 {name} 需要一个整数")
        low, high = _RANGES[name]
        if not low <= value <= high:
            raise ValueError(f"设置项 {name} 超出可接受范围 {low}~{high}: {value}")
        cleaned[name] = value

    # 成对修改宽高，保证得到用户指定的分辨率。
    if ("width" in cleaned) != ("height" in cleaned):
        raise ValueError("分辨率的宽和高必须同时提供")

    return cleaned


def _display_settings(
    current: dict, changes: dict[str, int]
) -> tuple[int | None, dict[str, int]]:
    """分辨率是宽、高、DPI 的整体档位；方向沿用实例，混合批量设置也按 AVD 的 DPI 写入。"""
    if not {"width", "height", "dpi"} & changes.keys():
        return None, {}
    width = changes.get("width", current.get("width"))
    height = changes.get("height", current.get("height"))
    preset = next(
        (
            key
            for key, (w, h, _) in DISPLAY_PRESETS.items()
            if (width, height) in ((w, h), (h, w))
        ),
        None,
    )
    if preset is None:
        raise ValueError("ModAVD 的分辨率只能选 1920×1080 或 1280×720")
    if (
        not {"width", "height"} & changes.keys()
        and changes.get("dpi") != DISPLAY_PRESETS[preset][2]
    ):
        raise ValueError("ModAVD 的 DPI 随分辨率档位切换，不能单独修改")

    width, height, dpi = DISPLAY_PRESETS[preset]
    if (current.get("height") or 0) > (current.get("width") or 0):
        width, height = height, width
    display = {"width": width, "height": height, "dpi": dpi}
    changed = any(current.get(key) != value for key, value in display.items())
    return (preset if changed else None), display


_FIELDS = {
    "width": "width",
    "height": "height",
    "dpi": "dpi",
    "cpu": "cpu",
    "memoryMb": "memory_mb",
    "fps": "fps",
}


def instance_settings(config: dict[str, Any] | None) -> InstanceSettings:
    fields = {}
    for name, key in _FIELDS.items():
        value = _as_int(config.get(key)) if config is not None else None
        fields[name] = FieldValue(value, "saved" if value is not None else "unreadable")
    return InstanceSettings(fields=fields)


async def write_settings(
    cli: ModAvdCli,
    idx: str,
    config: dict,
    changes: dict[str, int],
    expected: dict | None,
) -> dict[str, int]:
    """在控制器操作锁内，用同一份 info 校验外部改动和数据盘容量。"""
    values = dict(changes)
    data_gb = None
    if "dataPartitionGb" in values:
        raw = _as_int(values.pop("dataPartitionGb"))
        if raw is None:
            raise ValueError("设置项 dataPartitionGb 需要一个整数")
        _, _, data_gb = validate_options(None, None, raw)
    cleaned = validate_changes(values) if values else {}
    current = instance_settings(config).values()
    current_data = _as_int(config.get("data_partition_gb"))
    if expected:
        observed = {**current, "dataPartitionGb": current_data}
        conflicts = [
            key
            for key in [*cleaned, "dataPartitionGb"]
            if key in expected and observed.get(key) != expected[key]
        ]
        if conflicts:
            raise SettingsConflictError(conflicts)
    if data_gb is not None:
        if current_data is None:
            raise RuntimeError("无法读取当前数据盘容量")
        if data_gb <= current_data:
            raise ValueError(
                f"数据盘只能改大（当前 {current_data} GB，收到 {data_gb} GB）"
            )

    resolution, display = _display_settings(current, cleaned)
    if (
        resolution is None
        and data_gb is None
        and not {"memoryMb", "cpu", "fps"}.intersection(cleaned)
    ):
        return display
    try:
        result = await cli.set(
            idx,
            memory=cleaned.get("memoryMb"),
            cpu=cleaned.get("cpu"),
            fps=cleaned.get("fps"),
            resolution=resolution,
            data_gb=data_gb,
        )
    except CLIError as error:
        raise map_cli_error(error) from error
    applied = result.get("applied", {})
    mapped = {
        "memory_mb": "memoryMb",
        "cpu": "cpu",
        "fps": "fps",
        "data_partition_gb": "dataPartitionGb",
    }
    saved = {field: applied[key] for key, field in mapped.items() if key in applied}
    if data_gb is not None:
        saved.setdefault("dataPartitionGb", data_gb)
    return saved | display
