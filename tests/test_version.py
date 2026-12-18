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


def test_version_is_major_minor_patch():
    assert isinstance(_version.MAJOR, int) and _version.MAJOR >= 0
    assert isinstance(_version.MINOR, int) and _version.MINOR >= 0
    assert isinstance(_version.PATCH, int) and _version.PATCH >= 0
    assert _version.__version__ == f"{_version.MAJOR}.{_version.MINOR}.{_version.PATCH}"
    assert re.fullmatch(r"\d+\.\d+\.\d+", wt.__version__)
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


# --- packaging/next_version.py（CI でのパッチ自動インクリメント） ---

def _next_version_module():
    return runpy.run_path(str(ROOT / "packaging" / "next_version.py"), run_name="not_main")


def test_next_patch_starts_at_zero_without_tags():
    nv = _next_version_module()
    assert nv["next_patch"](0, 1, []) == 0
    assert nv["next_patch"](0, 1, ["v0.0.5", "v1.1.3", "foo"]) == 0


def test_next_patch_increments_max_of_same_major_minor():
    nv = _next_version_module()
    tags = ["v0.1.0", "v0.1.2", "v0.1.10", "v0.1.9", "v0.2.0", "v0.1.x", "0.1.20"]
    assert nv["next_patch"](0, 1, tags) == 11
    assert nv["next_patch"](0, 2, tags) == 1


def test_write_patch_rewrites_only_patch_line(tmp_path):
    nv = _next_version_module()
    src = (ROOT / "src" / "wt" / "_version.py").read_text(encoding="utf-8")
    f = tmp_path / "_version.py"
    f.write_text(src, encoding="utf-8")
    nv["write_patch"](f, 7)
    v = runpy.run_path(str(f))
    assert (v["MAJOR"], v["MINOR"], v["PATCH"]) == (_version.MAJOR, _version.MINOR, 7)
    assert v["__version__"] == f"{_version.MAJOR}.{_version.MINOR}.7"


def test_release_workflow_exists():
    wf = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "windows-latest" in wf
    assert "next_version.py --write" in wf
    assert "gh release create" in wf and "dist/wtm.exe" in wf
