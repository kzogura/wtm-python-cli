# -*- mode: python ; coding: utf-8 -*-
"""wtm を単一実行ファイルにビルドする PyInstaller 設定。

使い方（リポジトリのルートで実行）:
    uv run --group build pyinstaller wtm.spec
成果物: dist/wtm（Windows は dist/wtm.exe）
"""

import runpy
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH)
SRC = ROOT / "src"

# バージョンは src/wt/_version.py から読む（MAJOR.MINOR.0）
_v = runpy.run_path(str(SRC / "wt" / "_version.py"))
VERSION = _v["__version__"]
VERSION_TUPLE = (_v["MAJOR"], _v["MINOR"], _v["PATCH"], 0)


def _windows_version_info():
    """Windows の exe の「プロパティ > 詳細」に表示するバージョン情報。"""
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo, StringFileInfo, StringStruct, StringTable,
        VarFileInfo, VarStruct, VSVersionInfo,
    )
    return VSVersionInfo(
        ffi=FixedFileInfo(filevers=VERSION_TUPLE, prodvers=VERSION_TUPLE),
        kids=[
            StringFileInfo([StringTable("041104B0", [
                StringStruct("FileDescription", "wtm - Git worktree / AI エージェント管理 CLI"),
                StringStruct("FileVersion", VERSION),
                StringStruct("InternalName", "wtm"),
                StringStruct("OriginalFilename", "wtm.exe"),
                StringStruct("ProductName", "wtm"),
                StringStruct("ProductVersion", VERSION),
            ])]),
            VarFileInfo([VarStruct("Translation", [0x0411, 1200])]),
        ],
    )


a = Analysis(
    [str(ROOT / "packaging" / "pyinstaller_entry.py")],
    pathex=[str(SRC)],
    binaries=[],
    datas=[],
    # rich は Unicode 幅テーブル等を動的 import するため明示的に含める
    hiddenimports=collect_submodules("wt") + collect_submodules("rich"),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="wtm",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=True,
    version=_windows_version_info() if sys.platform == "win32" else None,
)
