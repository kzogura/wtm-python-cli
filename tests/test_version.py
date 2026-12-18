"""バージョン定義（src/wt/_version.py）と PyInstaller 設定のテスト。"""

from __future__ import annotations

import re
import runpy
import tomllib
from pathlib import Path

from typer.testing import CliRunner

import wt
from wt import _version
from wt.cli import app

ROOT = Path(__file__).resolve().parent.parent


def test_version_is_major_minor_with_patch_fixed_to_zero():
    assert isinstance(_version.MAJOR, int) and _version.MAJOR >= 0
    assert isinstance(_version.MINOR, int) and _version.MINOR >= 0
    assert _version.PATCH == 0
    assert _version.__version__ == f"{_version.MAJOR}.{_version.MINOR}.0"
    assert re.fullmatch(r"\d+\.\d+\.0", wt.__version__)
    assert wt.__version__ == _version.__version__


def test_cli_version_uses_version_file():
    r = CliRunner().invoke(app, ["--version"])
    assert r.exit_code == 0
    assert r.output.strip() == f"wtm {_version.__version__}"


def test_pyproject_reads_version_from_version_file():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "version" not in data["project"]
    assert "version" in data["project"]["dynamic"]
    assert data["tool"]["hatch"]["version"] == {"source": "code", "path": "src/wt/_version.py"}


def test_pyinstaller_spec_and_entry_exist():
    spec = ROOT / "wtm.spec"
    assert spec.is_file()
    text = spec.read_text(encoding="utf-8")
    assert "packaging" in text and "pyinstaller_entry.py" in text
    entry = runpy.run_path(str(ROOT / "packaging" / "pyinstaller_entry.py"), run_name="not_main")
    assert callable(entry["main"])
