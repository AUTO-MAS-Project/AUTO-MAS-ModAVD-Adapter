"""验证宿主加载的插件入口和随包资源。"""

from pathlib import Path

import mod_avd_adapter


def test_package_files():
    package = Path(mod_avd_adapter.__file__).resolve().parent
    required = {
        "__init__.py",
        "adb.py",
        "applaunch.py",
        "cli.py",
        "config.py",
        "constants.py",
        "control.py",
        "driver.py",
        "maafw_extras.py",
        "paths.py",
        "plugin.py",
        "preview.py",
        "process.py",
        "settings.py",
        "updater.py",
        "watchdog.py",
        "py.typed",
        "auto_mas_icon.png",
        "ui/manifest.json",
        "ui/maintenance.js",
        *(
            f"i18n/{locale}.json"
            for locale in ("zh_CN", "en", "ja", "zh-TW", "de-DE", "sv-SE")
        ),
    }
    missing = sorted(name for name in required if not (package / name).is_file())
    assert not missing, missing
