"""ModAvd 模拟器适配配置。"""

from pathlib import Path
from typing import TYPE_CHECKING, Annotated, cast

from auto_mas_core import (
    STANDARD_BLOCKED_DIRS,
    ConfigGroup,
    DualKeyCollection,
    TagItem,
    Trigger,
    UiVisibility,
    collection,
    path_policy,
    ui,
    ui_visibility,
    virtual_field,
)
from auto_mas_core.adapters.game import trigger_field
from auto_mas_core.devices import ManagedEmulatorDevice, ManagedEmulatorEntry
from pydantic import (
    Field,
    SerializationInfo,
    ValidationError,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    field_serializer,
    field_validator,
)

from .constants import (
    CPU_CHOICES,
    DATA_PARTITION_RANGE_GB,
    FPS_CHOICES,
    MEMORY_CHOICES_MB,
    DEFAULT_CPU,
    DEFAULT_CREATION_ENGINE,
    DEFAULT_DATA_PARTITION_GB,
    DEFAULT_FPS,
    DEFAULT_MEMORY_MB,
    DEFAULT_RESOLUTION,
    CpuCores,
    CreationEngine,
    Resolution,
)
from .paths import manager_key_exe, root_from_manager_exe

if TYPE_CHECKING:
    from .control import Control


class ModAvdDevice(ManagedEmulatorDevice):
    @ui_visibility("action.minimize")
    def _vis_minimize(self) -> UiVisibility:
        return UiVisibility.HIDE

    @ui_visibility("action.maximize")
    def _vis_maximize(self) -> UiVisibility:
        return UiVisibility.HIDE

    @ui_visibility("action.open_store")
    def _vis_open_store(self) -> UiVisibility:
        return UiVisibility.HIDE

    class Details(ConfigGroup):
        memoryMb: int | None = Field(default=None, description="内存 MB")
        cpu: int | None = Field(default=None, description="CPU 核数")
        fps: int | None = Field(default=None, description="帧率")
        dataPartitionGb: int | None = Field(default=None, description="数据分区 GB")
        initialized: bool = Field(default=False, description="已初始化")
        launcher: str = Field(default="", description="启动器")
        renderer: str = Field(default="", description="渲染器")
        softwareRenderer: bool = Field(default=False, description="软件渲染")
        consolePort: int | None = Field(default=None, description="控制台端口")
        adbPort: int | None = Field(default=None, description="ADB 端口")
        grpcPort: int | None = Field(default=None, description="gRPC 端口")

    details: Annotated[Details, ui(visibility=UiVisibility.DISABLE)] = Field(
        default_factory=Details
    )


class ModAvdGame(ManagedEmulatorEntry):
    class Info(ManagedEmulatorEntry.Info):
        path: Annotated[
            Path | None,
            path_policy(kind="folder", blocked_dirs=STANDARD_BLOCKED_DIRS),
            ui(span=24),
        ] = Field(
            default=None,
            description="ModAVD 安装目录，组件未安装时可暂缺",
        )

        @field_validator("path", mode="before")
        @classmethod
        def _installation_root(cls, value: object) -> object:
            """旧配置和程序内部仍传管理器路径，选择器只处理根目录。"""
            if isinstance(value, (str, Path)) and Path(value).match(
                str(manager_key_exe("")), case_sensitive=False
            ):
                return root_from_manager_exe(value)
            return value

        @field_validator("path")
        @classmethod
        def _manager_key(cls, root: Path | None) -> Path | None:
            return manager_key_exe(root) if root is not None else None

        @field_serializer("path", when_used="json-unless-none")
        def _serialize_path(self, value: Path, info: SerializationInfo) -> str:
            context = info.context
            audience = (
                context.get("audience")
                if isinstance(context, dict)
                else getattr(context, "audience", None)
            )
            if audience == "api":
                return str(root_from_manager_exe(value))
            return str(value)

    @ui_visibility("info.stable_mode")
    def _vis_stable_mode(self) -> UiVisibility:
        return UiVisibility.HIDE

    @ui_visibility("info.config_guard")
    def _vis_config_guard(self) -> UiVisibility:
        return UiVisibility.HIDE

    @ui_visibility("info.force_kill_before_launch")
    def _vis_force_before_launch(self) -> UiVisibility:
        return UiVisibility.HIDE

    class Action(ManagedEmulatorEntry.Action):
        check_components: Trigger = Field(
            default=None, description="检查组件与运行环境"
        )
        check_update: Trigger = Field(default=None, description="检查 ModAVD 更新")
        update: Trigger = Field(default=None, description="更新 ModAVD")

    class Creation(ManagedEmulatorEntry.Creation):
        # Keep a saved Classic value for old managers and for an explicit
        # migration prompt, rather than silently coercing it on load.
        engine: Annotated[CreationEngine, ui(span=12)] = Field(
            default=DEFAULT_CREATION_ENGINE, description="新建实例的 Android 版本"
        )
        memory_mb: Annotated[int, ui(span=12)] = Field(
            default=DEFAULT_MEMORY_MB, strict=True, description="分配给实例的内存（MB）"
        )
        cpu: Annotated[int, ui(span=12)] = Field(
            default=DEFAULT_CPU, strict=True, description="分配给实例的 CPU 核心数"
        )
        fps: Annotated[int, ui(span=12)] = Field(
            default=DEFAULT_FPS, strict=True, description="每秒显示的画面帧数"
        )
        resolution: Annotated[Resolution, ui(span=12)] = Field(
            default=DEFAULT_RESOLUTION, description="实例的显示分辨率"
        )
        data_partition_gb: Annotated[int, ui(span=24)] = Field(
            default=DEFAULT_DATA_PARTITION_GB,
            ge=DATA_PARTITION_RANGE_GB[0],
            le=DATA_PARTITION_RANGE_GB[1],
            description="数据分区按实际使用量增长，达到上限后停止扩容",
        )

        @field_validator(
            "memory_mb", "cpu", "fps", "resolution", "data_partition_gb", mode="wrap"
        )
        @classmethod
        def _load_creation_option(
            cls,
            value: object,
            handler: ValidatorFunctionWrapHandler,
            info: ValidationInfo,
        ) -> int:
            try:
                return handler(value)
            except ValidationError:
                # 旧弹窗会保存空值或不支持的档位。仅加载旧草稿时回退，编辑时仍拒绝非法值。
                entry = (info.context or {}).get("entry")
                if entry is None or entry.activation_state != "initializing":
                    raise
                return cls.model_fields[info.field_name].default

    info: Info = Field(default_factory=Info)  # pyright: ignore[reportIncompatibleVariableOverride]
    action: Annotated[Action, ui(visibility=lambda entry: entry._vis_actions())] = (  # pyright: ignore[reportIncompatibleVariableOverride]
        Field(default_factory=Action)
    )
    creation: Creation = Field(default_factory=Creation)  # pyright: ignore[reportIncompatibleVariableOverride]

    @ui_visibility("creation.engine")
    def _vis_creation_engine(self) -> UiVisibility:
        control = cast("Control | None", self._game_control)
        # New managers do not offer an engine choice. Retain a visible,
        # one-option recovery field only while a saved Classic value remains.
        if self.creation.engine == "classic" or (
            control is not None and control.allows_classic_creation
        ):
            return UiVisibility.SHOW
        return UiVisibility.HIDE

    @virtual_field("ui.hints")
    def _get_ui_hints(self):
        hints = super()._get_ui_hints()
        control = cast("Control | None", self._game_control)
        classic_available = control is not None and control.allows_classic_creation
        next_hints = control.next_creation_hints if control is not None else None
        classic = classic_available and self.creation.engine == "classic"
        for item in hints.get("creation", []):
            field = item["field"]
            choices = ()
            if field == "engine":
                choices = ("next", "classic") if classic_available else ("next",)
            elif classic:
                choices = {
                    "memory_mb": MEMORY_CHOICES_MB,
                    "cpu": CPU_CHOICES,
                    "fps": FPS_CHOICES,
                }.get(field, ())
            elif next_hints is not None:
                if field == "fps":
                    choices = next_hints.fps_choices
                elif bounds := {
                    "memory_mb": next_hints.memory_bounds,
                    "cpu": next_hints.cpu_bounds,
                }.get(field):
                    item["min"], item["max"] = bounds
            if choices:
                item["component"] = "select"
                item["options"] = [{"value": value} for value in choices]
        return hints

    @trigger_field("action.create_instance", finish_on_cancel=True)
    async def on_create_instance(self):
        control = cast("Control", self._control)
        await control.create_instance(
            self.creation.name or None,
            options=self.creation.model_dump(exclude={"name"}),
        )

    @virtual_field("ui.tag")
    def compute_tag(self) -> TagItem | None:
        update = self._get_maintenance().get("update")
        if isinstance(update, dict) and update.get("updateAvailable") is True:
            return TagItem(
                text="plugins.mod_avd_adapter.panel.updateAvailable", color="green"
            )
        return None

    @trigger_field("action.check_components")
    async def on_check_components(self):
        await self._control.maintenance("components")

    @trigger_field("action.check_update")
    async def on_check_update(self):
        await self._control.maintenance("check_update")

    @trigger_field("action.update", finish_on_cancel=True)
    async def on_update(self):
        await self._control.maintenance("update")

    devices: DualKeyCollection[ModAvdDevice] = collection(  # pyright: ignore[reportIncompatibleVariableOverride]
        ModAvdDevice, collection_type=DualKeyCollection
    )


@ModAvdGame.connect(phase="runtime", group="info")
async def rebuild_on_configuration_change(sender, event):
    """仅安装目录决定驱动身份，超时和关闭策略在操作时读取。"""
    if event.field == "path" and event.value != event.old_value:
        from auto_mas_core.host.core import GameManager

        await GameManager.rebuild_control(sender)


GAME_TYPE_KEY = "avd"
