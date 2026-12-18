"""Issue #7: Claude セッションのクレジット消費レポート。

CLAUDE_CONFIG_DIR は conftest で一時ディレクトリに差し替えられ、実際の履歴には触れない。
"""

from __future__ import annotations

import json
import sys
import uuid

import pytest
from typer.testing import CliRunner

from wt import cli, credits, service
from wt.claude_store import claude_projects_dir
from wt.errors import NotManagedError

from .conftest import start
from .test_phase4 import user, write_session

runner = CliRunner()


def reply(model="claude-opus-5-5", mid=None, ts="2026-11-01T10:01:00.000Z", **usage):
    base = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    return {"type": "assistant", "uuid": uuid.uuid4().hex, "timestamp": ts, "version": "2.1.318",
            "message": {"id": mid or f"msg_{uuid.uuid4().hex}", "role": "assistant", "model": model,
                        "content": [{"type": "text", "text": "応答"}], "usage": {**base, **usage}}}


def record_launch(env, issue, session_id):
    """wtm start / resume で起動した記録を作る。"""
    wid = service.get_managed(env.app, issue)["id"]
    with env.app.db.transaction() as c:
        c.execute("INSERT INTO agent_runs(worktree_id, agent, pid, session_id, status, started_at)"
                  " VALUES (?, 'claude', NULL, ?, 'exited', '2026-11-01T00:00:00+00:00')", (wid, session_id))


@pytest.fixture
def cli_env(env, monkeypatch):
    monkeypatch.setattr(cli, "_app", lambda: env.app)
    return env


# --- 単価 --------------------------------------------------------------------
@pytest.mark.parametrize(("model", "expected"), [
    ("claude-opus-5-5", (4, 20)),
    ("claude-opus-5-5[1m]", (4, 20)),
    ("claude-opus-5", (5, 25)),
    ("claude-opus-4-1-20250805", (15, 75)),
    ("claude-opus-4-20250514", (15, 75)),
    ("claude-opus-4-8", (5, 25)),
    ("claude-sonnet-4-5-20250929", (3, 15)),
    ("claude-haiku-4-5-20251001", (1, 5)),
])
def test_price_lookup_uses_longest_prefix(model, expected):
    price = credits.price_for(model)
    assert price is not None and (price.input, price.output) == expected


def test_unknown_model_has_no_price():
    assert credits.price_for("claude-opus-55") is None
    assert credits.price_for("gpt-5") is None


def test_cost_calculation():
    u = credits.Usage(1, input_tokens=1_000_000, output_tokens=1_000_000, cache_write_5m_tokens=1_000_000,
                      cache_write_1h_tokens=1_000_000, cache_read_tokens=1_000_000)
    # opus 5.5: 4 + 20 + 5 (1.25x) + 8 (2x) + 0.2
    assert u.cost(credits.price_for("claude-opus-5-5")) == pytest.approx(37.2)
    # 単価に読込の指定が無ければ入力の 0.1 倍
    assert credits.Price(10, 50).cache_read_rate == pytest.approx(1.0)


# --- 集計 --------------------------------------------------------------------
def test_streamed_message_is_counted_once_with_last_values(env, tmp_path):
    path = tmp_path / "s.jsonl"
    rows = [reply(mid="msg_1", input_tokens=10, output_tokens=1, cache_read_input_tokens=100),
            reply(mid="msg_1", input_tokens=10, output_tokens=50, cache_read_input_tokens=100),
            reply(mid="msg_2", model="claude-sonnet-5-5", input_tokens=5, output_tokens=5),
            reply(model="<synthetic>", input_tokens=999),
            {"type": "assistant", "message": {"id": "msg_3", "content": "usage なし"}},
            user("指示")]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n{broken\n", encoding="utf-8")
    usage = credits.read_usage(path)
    assert set(usage.by_model) == {"claude-opus-5-5", "claude-sonnet-5-5"}
    opus = usage.by_model["claude-opus-5-5"]
    assert (opus.requests, opus.input_tokens, opus.output_tokens, opus.cache_read_tokens) == (1, 10, 50, 100)
    assert usage.total.requests == 2


def test_cache_creation_breakdown(env, tmp_path):
    path = tmp_path / "s.jsonl"
    row = reply(cache_creation_input_tokens=300,
                cache_creation={"ephemeral_5m_input_tokens": 100, "ephemeral_1h_input_tokens": 200})
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    u = credits.read_usage(path).by_model["claude-opus-5-5"]
    assert (u.cache_write_5m_tokens, u.cache_write_1h_tokens, u.cache_write_tokens) == (100, 200, 300)


def test_subagent_records_are_included(env, tmp_path):
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps(reply(input_tokens=1)) + "\n", encoding="utf-8")
    sub = tmp_path / "s" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-a.jsonl").write_text(json.dumps(reply(model="claude-haiku-5-5", input_tokens=7)) + "\n",
                                       encoding="utf-8")
    usage = credits.read_usage(path)
    assert usage.subagent_files == 1
    assert usage.by_model["claude-haiku-5-5"].input_tokens == 7


# --- Issue 単位のレポート -------------------------------------------------------
def test_report_targets_sessions_launched_by_wtm(env):
    path = start(env, 1).plan.path
    launched, _ = write_session(path, records=[user("指示"), reply(input_tokens=1000, output_tokens=2000)])
    external, _ = write_session(path, records=[user("外"), reply(input_tokens=5)])
    record_launch(env, 1, launched)

    data = credits.collect_report(env.app, 1)
    assert [s["session_id"] for s in data["sessions"]] == [launched]
    assert data["excluded_external_sessions"] == 1
    assert data["total"]["input_tokens"] == 1000 and data["total"]["output_tokens"] == 2000
    assert data["total"]["cost_usd"] == pytest.approx((1000 * 4 + 2000 * 20) / 1_000_000)

    everything = credits.collect_report(env.app, 1, include_external=True)
    assert {s["session_id"] for s in everything["sessions"]} == {launched, external}
    assert next(s for s in everything["sessions"] if s["session_id"] == external)["launched_by_wtm"] is False


def test_report_reads_backup_after_source_deleted(env):
    from wt import sessions

    path = start(env, 1).plan.path
    sid, source = write_session(path, records=[user("指示"), reply(output_tokens=42)])
    record_launch(env, 1, sid)
    sessions.backup_issue(env.app, 1)
    source.unlink()
    entry = credits.collect_report(env.app, 1)["sessions"][0]
    assert entry["origin"] == "backup" and entry["output_tokens"] == 42


def test_unknown_model_is_warned_and_excluded_from_cost(env):
    path = start(env, 1).plan.path
    sid, _ = write_session(path, records=[user("指示"), reply(model="claude-future-9", input_tokens=10)])
    record_launch(env, 1, sid)
    data = credits.collect_report(env.app, 1)
    assert data["total"]["input_tokens"] == 10 and data["total"]["cost_usd"] == 0
    assert data["models"][0]["cost_usd"] is None
    assert any("claude-future-9" in w for w in data["warnings"])


def test_session_ref_prefix_and_errors(env):
    path = start(env, 1).plan.path
    sid, _ = write_session(path, records=[user("指示"), reply(input_tokens=3)])
    assert credits.collect_report(env.app, 1, session_ref=sid[:8])["sessions"][0]["session_id"] == sid
    with pytest.raises(NotManagedError):
        credits.collect_report(env.app, 1, session_ref="zzzz")


# --- CLI ---------------------------------------------------------------------
def test_cli_table_json_and_session(cli_env):
    env = cli_env
    path = start(env, 1).plan.path
    sid, _ = write_session(path, records=[user("指示"), reply(input_tokens=1234567, output_tokens=10)])
    record_launch(env, 1, sid)

    r = runner.invoke(cli.app, ["credits", "1"])
    assert r.exit_code == 0, r.output
    assert sid in r.output and "1.23M" in r.output and "claude-opus-5-5" in r.output and "$4.94" in r.output

    data = json.loads(runner.invoke(cli.app, ["credits", "1", "--json"]).output)
    assert data["schema_version"] == 1 and data["sessions"][0]["session_id"] == sid

    r = runner.invoke(cli.app, ["credits", "1", "--session", sid[:8]])
    assert r.exit_code == 0 and "モデル別" in r.output


def test_cli_infers_issue_from_cwd(cli_env, monkeypatch):
    path = start(cli_env, 1).plan.path
    monkeypatch.chdir(path)
    r = runner.invoke(cli.app, ["credits"])
    assert r.exit_code == 0, r.output
    assert "集計対象のセッションはありません" in r.output


def test_cli_hints_external_sessions(cli_env):
    write_session(start(cli_env, 1).plan.path, records=[user("指示"), reply(input_tokens=1)])
    r = runner.invoke(cli.app, ["credits", "1"])
    assert r.exit_code == 0 and "--all" in r.output


def test_resume_prints_session_credits(cli_env):
    """wtm resume の終了後に、そのセッションの累計を表示する。"""
    env = cli_env
    start(env, 1)
    script = env.workspace / "fake-claude-credits.py"
    script.write_text(
        "import json,os,pathlib,sys\n"
        "sid = sys.argv[sys.argv.index('--session-id') + 1]\n"
        f"d = pathlib.Path({str(claude_projects_dir())!r}) / 'p'\n"
        "d.mkdir(parents=True, exist_ok=True)\n"
        "base = {'cwd': os.getcwd(), 'sessionId': sid, 'version': '2.1.318', 'timestamp': '2026-11-01T00:00:00Z'}\n"
        "recs = [{**base, 'type': 'user', 'message': {'content': '指示'}},\n"
        "        {**base, 'type': 'assistant', 'message': {'id': 'm1', 'model': 'claude-opus-5-5', 'content': [],\n"
        "         'usage': {'input_tokens': 100, 'output_tokens': 200}}}]\n"
        "(d / f'{sid}.jsonl').write_text('\\n'.join(json.dumps(r) for r in recs) + '\\n', encoding='utf-8')\n",
        encoding="utf-8")
    env.app.config.agents.commands["claude"] = [sys.executable, str(script)]
    r = runner.invoke(cli.app, ["resume", "1", "--new-session", "--offline"])
    assert r.exit_code == 0, r.output
    assert "このセッションの累計" in r.output and "300" in r.output and "wtm credits 1" in r.output


# --- スキル別（Issue #13） ------------------------------------------------------
def command(name, args="", ts="2026-11-01T10:00:00.000Z"):
    return user(f"<command-message>{name}</command-message>\n<command-name>/{name}</command-name>\n"
                f"<command-args>{args}</command-args>", ts=ts)


def skill_call(skill, args="", ts="2026-11-01T10:05:00.000Z", **usage):
    row = reply(ts=ts, **usage)
    row["message"]["content"] = [{"type": "tool_use", "id": f"toolu_{uuid.uuid4().hex}", "name": "Skill",
                                  "input": {"skill": skill, "args": args}}]
    return row


def test_model_family():
    assert credits.model_family("claude-opus-5-5[1m]") == "opus"
    assert credits.model_family("claude-3-5-haiku-20241022") == "haiku"
    assert credits.model_family("claude-sonnet-4-5") == "sonnet"
    assert credits.model_family("claude-fable-5-2") == "other"


def test_skill_segments_split_by_command_skill_tool_and_prompt(env, tmp_path):
    path = tmp_path / "s.jsonl"
    rows = [
        user("最初の指示", ts="2026-11-01T09:00:00.000Z"),
        reply(ts="2026-11-01T09:00:10.000Z", input_tokens=1_000_000),            # スキルなし: opus $4
        command("code-review", "high 12", ts="2026-11-01T10:00:00.000Z"),
        user("スキルの本文", ts="2026-11-01T10:00:00.000Z", isMeta=True),
        reply(mid="m1", ts="2026-11-01T10:00:10.000Z", output_tokens=10),
        reply(mid="m1", ts="2026-11-01T10:00:11.000Z", output_tokens=1_000_000),  # /code-review: opus $20
        skill_call("simplify", ts="2026-11-01T10:05:00.000Z", input_tokens=1_000_000),  # 呼ぶ前の区間に数える
        reply(model="claude-sonnet-5-5", ts="2026-11-01T10:06:00.000Z", input_tokens=1_000_000),  # simplify: $2
        user("<local-command-stdout>ok</local-command-stdout>", ts="2026-11-01T10:07:00.000Z"),
        user("[Request interrupted by user]", ts="2026-11-01T10:07:30.000Z"),
        user("次の指示", ts="2026-11-01T11:00:00.000Z"),
        reply(model="claude-haiku-5-5", ts="2026-11-01T11:00:10.000Z", output_tokens=2_000_000),  # $1
        command("clear", ts="2026-11-01T11:30:00.000Z"),                         # 消費なしは表示しない
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    sub = tmp_path / "s" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-a.jsonl").write_text(json.dumps(reply(model="claude-haiku-5-5", ts="2026-11-01T10:02:00.000Z",
                                                        input_tokens=10_000_000)) + "\n", encoding="utf-8")
    segments = credits.read_skill_segments(path, "sid")
    assert [(s.skill, s.args, s.invoked_by) for s in segments] == [
        (None, "", None), ("/code-review", "high 12", "user"), ("/simplify", "", "model"), (None, "", None)]
    review = segments[1]
    assert review.requests == 3 and review.subagents == 1
    assert credits._cost_of(review.main) == pytest.approx(24) and credits._cost_of(review.sub) == pytest.approx(1)
    row = credits._skill_row(review)
    assert row["cost_usd"]["opus"] == pytest.approx(24) and row["cost_usd"]["haiku"] == pytest.approx(1)
    assert row["cost_usd"]["total"] == pytest.approx(25)


def test_skill_report_and_cli(cli_env):
    env = cli_env
    path = start(env, 1).plan.path
    sid, _ = write_session(path, records=[
        user("指示", ts="2026-11-01T01:00:00.000Z"), reply(ts="2026-11-01T01:00:01.000Z", input_tokens=250_000),
        command("implement", "#13", ts="2026-11-01T02:00:00.000Z"),
        reply(ts="2026-11-01T02:00:01.000Z", input_tokens=750_000)])
    record_launch(env, 1, sid)

    data = credits.collect_skill_report(env.app, 1)
    assert [r["skill"] for r in data["skills"]] == [None, "/implement"]
    assert [r["ratio"] for r in data["skills"]] == [pytest.approx(0.25), pytest.approx(0.75)]
    assert data["total"]["cost_usd"]["total"] == pytest.approx(4)

    r = runner.invoke(cli.app, ["credits", "1", "--by-skill"], env={"COLUMNS": "200"})
    assert r.exit_code == 0, r.output
    assert "/implement" in r.output and "#13" in r.output and "75.0%" in r.output
    assert "2026-11-01 11:00" in r.output  # JST で表示する
    out = json.loads(runner.invoke(cli.app, ["credits", "1", "--by-skill", "--json"]).output)
    assert out["kind"] == "skills" and out["skills"][1]["index"] == 2
