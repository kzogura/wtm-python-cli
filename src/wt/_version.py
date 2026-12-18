"""wtm のバージョン定義。

リリース時はここの MAJOR / MINOR だけを書き換える。
PATCH は 0 固定（バージョンは "MAJOR.MINOR.0" 形式になる）。
pyproject.toml（hatchling）と PyInstaller の両方がこのファイルを参照する。
"""

MAJOR = 0
MINOR = 1
PATCH = 0  # 固定。変更しないこと

__version__ = f"{MAJOR}.{MINOR}.{PATCH}"
