"""PID の使い回し検出のテスト（Issue #15）。"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest

from wt import proc, service
from wt.errors import CommandNotFoundError, ConflictError

from .conftest import start

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def add_run(env, *, pid: int | None = None, started_at: datetime = NOW) -> int:
    """終了が記録されなかった claude の記録を作る（PID は生きている自プロセス）。"""
    wid = service.get_managed(env.app, 1)["id"]
    with env.app.db.transaction() as c:
        cur = c.execute("INSERT INTO agent_runs(worktree_id, agent, pid, status, started_at) VALUES (?,?,?,?,?)",
                        (wid, "claude", pid or os.getpid(), "running", started_at.isoformat(timespec="seconds")))
        return int(cur.lastrowid)


def run_row(env, run_id: int):
    with env.app.db.read() as c:
        return c.execute("SELECT * FROM agent_runs WHERE id=?", (run_id,)).fetchone()


def metadata_check(env, *, fix: bool = False):
    checks = service.doctor(None, env.repo, env.app.git, fix=fix)
    return next(c for c in checks if c.name == "worktree メタデータ")


@pytest.fixture
def process_time(monkeypatch):
    """PID の現在の持ち主の起動時刻を差し替える。"""
    def set_time(value: datetime | None) -> None:
        monkeypatch.setattr(service, "process_started_at", lambda _pid: value)
    return set_time


@pytest.fixture
def agent_env(env):
    start(env, 1)
    env.app.config.agents.commands["codex"] = [sys.executable, "-c", "pass"]
    return env


# --- 使い回されている場合 -------------------------------------------------------
def test_launch_proceeds_when_pid_is_reused(agent_env, process_time):
    run_id = add_run(agent_env)
    process_time(NOW + timedelta(hours=1))
    assert service.launch_agent(agent_env.app, 1, "codex").rc == 0
    old = run_row(agent_env, run_id)
    assert old["status"] == "exited" and old["ended_at"]


def test_resume_plan_has_no_warning_when_pid_is_reused(agent_env, process_time):
    run_id = add_run(agent_env)
    process_time(NOW + timedelta(hours=1))
    plan = service.plan_resume(agent_env.app, 1)
    assert not any("動作中" in w for w in plan.warnings)
    assert run_row(agent_env, run_id)["status"] == "exited"


def test_doctor_detects_and_fixes_reused_pid(agent_env, process_time):
    run_id = add_run(agent_env)
    process_time(NOW + timedelta(hours=1))
    assert f"run {run_id}" in metadata_check(agent_env).message
    assert run_row(agent_env, run_id)["status"] == "running"  # --fix なしでは変更しない
    metadata_check(agent_env, fix=True)
    assert run_row(agent_env, run_id)["status"] == "exited"


# --- 動作中・判定不能の場合は従来どおり中断する -----------------------------------
@pytest.mark.parametrize("actual", [
    NOW - timedelta(seconds=1),           # 記録の秒未満の切り捨てや時計の誤差
    NOW + timedelta(seconds=30),          # 記録から実際の起動までの遅れ
    NOW + service.PID_REUSE_MARGIN,       # 境界
    None,                                 # 起動時刻を取得できない
])
def test_launch_is_refused_when_process_may_be_the_agent(agent_env, process_time, actual):
    run_id = add_run(agent_env)
    process_time(actual)
    with pytest.raises(ConflictError, match="動作中"):
        service.launch_agent(agent_env.app, 1, "codex")
    assert any("動作中" in w for w in service.plan_resume(agent_env.app, 1).warnings)
    assert f"run {run_id}" not in metadata_check(agent_env, fix=True).message
    assert run_row(agent_env, run_id)["status"] == "running"


def test_real_process_time_is_used(agent_env):
    """差し替えなしで、実プロセスの起動時刻から判定できる。"""
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        current = add_run(agent_env, pid=child.pid, started_at=datetime.now(UTC))
        reused = add_run(agent_env, pid=child.pid, started_at=datetime.now(UTC) - timedelta(days=1))
        assert [r["id"] for r in service.possibly_running_agents(agent_env.app, 1)] == [current]
        assert run_row(agent_env, reused)["status"] == "exited"
    finally:
        child.communicate(b"\n")


# --- 起動時刻の取得 -------------------------------------------------------------
def test_process_started_at_of_real_process():
    before = datetime.now(UTC)
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        started = proc.process_started_at(child.pid)
    finally:
        child.communicate(b"\n")
    assert started is not None and abs(started - before) < timedelta(seconds=10)


def test_process_started_at_returns_none_when_unavailable(monkeypatch):
    assert proc.process_started_at(0) is None
    monkeypatch.setattr(sys, "platform", "linux")

    def missing(*_a, **_k):
        raise CommandNotFoundError("ps がありません")

    monkeypatch.setattr(proc, "run", missing)
    assert proc.process_started_at(os.getpid()) is None
    monkeypatch.setattr(proc, "run", lambda args, **_k: proc.CmdResult(args, 0, "想定外の出力", ""))
    assert proc.process_started_at(os.getpid()) is None


def test_process_started_at_on_windows_access_denied(monkeypatch):
    """権限が無く OpenProcess に失敗した場合は None。"""
    class Function:
        def __call__(self, *_args):
            return None

    class Kernel32:
        OpenProcess = Function()
        GetProcessTimes = Function()
        CloseHandle = Function()

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_k: Kernel32(), raising=False)
    assert proc.process_started_at(4) is None
