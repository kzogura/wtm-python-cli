"""リリース用のバージョン（vX.Y.Z）を決めるスクリプト（GitHub Actions から使う）。

- MAJOR / MINOR は src/wt/_version.py から読む
- PATCH は既存タグ vMAJOR.MINOR.* の最大値 + 1（該当タグがなければ 0）
  → ビルドするたびにパッチバージョンが 1 ずつ増える
- --write を付けると src/wt/_version.py の PATCH を書き換える
  （wtm --version・exe のプロパティに反映させるため。CI 上でのみ使い、コミットはしない）

使い方:
    python packaging/next_version.py            # 例: 0.1.3 を表示
    python packaging/next_version.py --write    # 表示 + _version.py を書き換え
既存タグは `git tag --list "v*"` で取得する（タグを取得するため checkout は fetch-depth: 0 にすること）。
"""

from __future__ import annotations

import argparse
import re
import runpy
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = ROOT / "src" / "wt" / "_version.py"

_PATCH_LINE = re.compile(r"^PATCH = \d+.*$", re.MULTILINE)


def next_patch(major: int, minor: int, tags: list[str]) -> int:
    """既存タグから次のパッチ番号を求める。"""
    pattern = re.compile(rf"^v{major}\.{minor}\.(\d+)$")
    patches = [int(m.group(1)) for t in tags if (m := pattern.match(t.strip()))]
    return max(patches) + 1 if patches else 0


def write_patch(path: Path, patch: int) -> None:
    """_version.py の PATCH 行を書き換える。"""
    text = path.read_text(encoding="utf-8")
    new_text, n = _PATCH_LINE.subn(f"PATCH = {patch}  # CI でビルド時に設定", text)
    if n != 1:
        raise SystemExit(f"{path} に PATCH 行が見つかりません")
    path.write_text(new_text, encoding="utf-8")


def git_tags(cwd: Path = ROOT) -> list[str]:
    out = subprocess.run(["git", "tag", "--list", "v*"], cwd=cwd, check=True,
                         capture_output=True, text=True).stdout
    return out.splitlines()


def main(argv: list[str] | None = None) -> str:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="_version.py の PATCH を書き換える")
    args = parser.parse_args(argv)

    v = runpy.run_path(str(VERSION_FILE))
    major, minor = v["MAJOR"], v["MINOR"]
    patch = next_patch(major, minor, git_tags())
    if args.write:
        write_patch(VERSION_FILE, patch)
    version = f"{major}.{minor}.{patch}"
    print(version)
    return version


if __name__ == "__main__":
    main()
