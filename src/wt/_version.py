"""wtm のバージョン定義。

リリース時はここの MAJOR / MINOR だけを書き換える。
PATCH はリポジトリ上では 0 のままにしておく。GitHub Actions のリリースビルドで
packaging/next_version.py が「既存タグの最大値 + 1」を自動で書き込む（ビルドごとに増える）。
pyproject.toml（hatchling）と PyInstaller の両方がこのファイルを参照する。
"""

MAJOR = 0
MINOR = 1
PATCH = 0  # リポジトリでは 0。CI のビルド時に自動設定される（手で変更しないこと）

__version__ = f"{MAJOR}.{MINOR}.{PATCH}"
