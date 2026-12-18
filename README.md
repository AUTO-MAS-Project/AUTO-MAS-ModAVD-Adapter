<!-- auto-mas:i18n
{
  "display_name_i18n": {
    "de_DE": "ModAVD-Adapter",
    "sv_SE": "ModAVD-adapter",
    "zh_TW": "ModAVD 模擬器適配",
    "zh_CN": "ModAVD 模拟器适配",
    "en": "ModAVD Adapter",
    "ja": "ModAVD エミュレーター"
  },
  "description_i18n": {
    "de_DE": "Verwaltet ModAVD-Geräte und -Komponenten.",
    "sv_SE": "Hantera ModAVD-enheter och -komponenter.",
    "zh_TW": "ModAVD 模擬器生命週期、設定及元件管理",
    "zh_CN": "ModAVD 模拟器生命周期、设置及组件管理",
    "en": "ModAVD device and component management",
    "ja": "ModAVD デバイス管理"
  },
  "tags_i18n": {
    "de_DE": ["Emulator"],
    "sv_SE": ["Emulator"],
    "zh_TW": ["模擬器"],
    "zh_CN": [
      "模拟器"
    ],
    "en": [
      "emulator"
    ],
    "ja": [
      "エミュレーター"
    ]
  }
}
-->

# ModAVD 模拟器适配

选择 ModAVD 安装后，由其官方 CLI 管理实例、设置、组件检查与更新。
需要支持协议 2、`start --launch`、`launch`、`--resolution`、`--timeout` 和指定更新源的 ModAVD。旧版命令行不再适配。

## 新建实例

新建默认选 **Android 17（新引擎）**。ModAVD 0.53.x 及以前仍可选 **Android 14（经典）**；
从 ModAVD 0.54 起只新建 Android 17。旧设置选过 Android 14 的，请在插件的新建设置中明确改成 Android 17。
插件不会自动改这个设置，也不改变已有实例的引擎或日常操作。

Android 17 需要 ModAVD 0.52.0 或更新版本。创建前会检查 Android 17 Google Play 镜像、ADB 平台工具、
新引擎的自编标记及随整包的 KernelSU。若提示缺少镜像，可到 ModAVD 补全 Android 17 组件；
若随包文件缺失或校验失败，请更新或重新安装 ModAVD 整包。适配不会替用户自动下载，也不会改用另一引擎。
新引擎的内存、CPU 和帧率由管理器校验，插件不把数值改成固定档位；管理器报告了范围或可用帧率时，
新建设置会照实显示。旧版经典实例的新建档位不变。

切换到仅能新建 Android 17 的 ModAVD 版本前，请先确认适配插件已更新；旧插件不显式指定引擎。

## 安装与发布

发行包为 `auto-mas-mod-avd-adapter`，插件 ID 为 `mod_avd_adapter`。
适用于 Python 3.12，宿主 SDK 版本须与 [pyproject.toml](pyproject.toml) 中的 `auto-mas-core` 依赖一致。
通过插件市场安装时由宿主提供 core，独立安装时需要提供兼容的 SDK wheel。

在 [PyPI 项目设置](https://pypi.org/manage/project/auto-mas-mod-avd-adapter/settings/publishing/) 核对可信发布者。
项目名填 `auto-mas-mod-avd-adapter`，仓库所有者填 `AUTO-MAS-Project`，仓库名填 `auto-mas-plugin-game-modavd`，工作流文件名填 `publish.yml`，环境名填 `pypi`。

默认分支和 PR 按插件声明匹配主仓的 `sdk/v*` 标签，验证构建和安装。手动运行 `publish.yml` 进行双平台严格验收，不上传。发布时，在默认分支的提交上打与 `pyproject.toml` 版本一致的 `v` 标签并推送；GitHub Actions 通过 Trusted Publishing 上传分发包。
