"""Claude セッションのクレジット（トークン）消費レポート（Issue #7）。

対象は Issue の worktree で `wtm start` / `wtm resume` が起動した Claude Code のセッション
（`agent_runs` に記録されたもの）。`include_external=True` で、wtm を通さず起動して検出された
セッションも含める。

セッションファイル（元の保存先、無ければバックアップ）の `assistant` レコードにある
`message.usage` を集計する。Claude Code はストリーミング中の 1 応答を複数行に分けて書くため、
`message.id` ごとに最後の行の値だけを使う。サブエージェントの記録
（`<セッション ID>/subagents/*.jsonl`）も合算する。

金額は API の公開単価からの推定（USD）であり、サブスクリプションの利用枠や実際の請求額とは異なる。
単価は 2026-11 時点のもの。未知のモデルは金額を求めず、トークン数だけを集計する。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .claude_store import _iter_lines
from .db import now_iso, parse_iso
from .errors import NotManagedError, WtError

if TYPE_CHECKING:
    import sqlite3

    from .service import App

REPORT_SCHEMA_VERSION = 1
PRICE_SOURCE = "Anthropic API の公開単価（2026-11 時点）による推定"
SYNTHETIC_MODEL = "<synthetic>"  # Claude Code が API を呼ばずに作る応答


@dataclass(frozen=True)
class Price:
    """100 万トークンあたりの USD 単価。"""

    input: float
    output: float
    cache_read: float | None = None  # None: 入力の 0.1 倍

    @property
    def cache_write_5m(self) -> float:
        return self.input * 1.25

    @property
    def cache_write_1h(self) -> float:
        return self.input * 2.0

    @property
    def cache_read_rate(self) -> float:
        return self.cache_read if self.cache_read is not None else self.input * 0.1


# モデル ID の先頭一致（最長一致）で引く。日付付きの ID（claude-opus-4-1-20250805 など）にも一致する。
PRICES: dict[str, Price] = {
    "claude-fable-5-2": Price(8, 40, 0.20),
    "claude-mythos-5-2": Price(8, 40, 0.20),
    "claude-fable-5-1": Price(10, 50),
    "claude-mythos-5-1": Price(10, 50),
    "claude-fable-5": Price(10, 50),
    "claude-mythos-5": Price(10, 50),
    "claude-opus-5-5": Price(4, 20, 0.20),
    "claude-opus-5": Price(5, 25),
    "claude-opus-4-8": Price(5, 25),
    "claude-opus-4-7": Price(5, 25),
    "claude-opus-4-6": Price(5, 25),
    "claude-opus-4-5": Price(5, 25),
    "claude-opus-4-1": Price(15, 75),
    "claude-opus-4": Price(15, 75),
    "claude-sonnet-5-5": Price(2, 10, 0.10),
    "claude-sonnet-5": Price(2, 10),
    "claude-sonnet-4-6": Price(3, 15),
    "claude-sonnet-4-5": Price(3, 15),
    "claude-sonnet-4": Price(3, 15),
    "claude-3-7-sonnet": Price(3, 15),
    "claude-haiku-5-5": Price(0.10, 0.50),
    "claude-haiku-4-5": Price(1, 5),
    "claude-3-5-haiku": Price(0.80, 4),
}


def price_for(model: str) -> Price | None:
    best: str | None = None
    for key in PRICES:
        matched = model == key or model.startswith((key + "-", key + "[", key + "@"))
        if matched and (best is None or len(key) > len(best)):
            best = key
    return PRICES[best] if best else None


@dataclass
class Usage:
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    cache_read_tokens: int = 0

    @property
    def cache_write_tokens(self) -> int:
        return self.cache_write_5m_tokens + self.cache_write_1h_tokens

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.cache_write_tokens + self.cache_read_tokens

    def add(self, other: Usage) -> None:
        self.requests += other.requests
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_write_5m_tokens += other.cache_write_5m_tokens
        self.cache_write_1h_tokens += other.cache_write_1h_tokens
        self.cache_read_tokens += other.cache_read_tokens

    def cost(self, price: Price) -> float:
        return (self.input_tokens * price.input + self.output_tokens * price.output
                + self.cache_write_5m_tokens * price.cache_write_5m
                + self.cache_write_1h_tokens * price.cache_write_1h
                + self.cache_read_tokens * price.cache_read_rate) / 1_000_000

    def to_dict(self) -> dict[str, int]:
        return {"requests": self.requests, "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "cache_write_tokens": self.cache_write_tokens, "cache_write_5m_tokens": self.cache_write_5m_tokens,
                "cache_write_1h_tokens": self.cache_write_1h_tokens, "cache_read_tokens": self.cache_read_tokens,
                "total_tokens": self.total_tokens}


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _usage_of(raw: dict[str, Any]) -> Usage:
    u = Usage(requests=1, input_tokens=_int(raw.get("input_tokens")), output_tokens=_int(raw.get("output_tokens")),
              cache_read_tokens=_int(raw.get("cache_read_input_tokens")))
    creation = raw.get("cache_creation")
    total_write = _int(raw.get("cache_creation_input_tokens"))
    if isinstance(creation, dict):
        u.cache_write_1h_tokens = _int(creation.get("ephemeral_1h_input_tokens"))
        u.cache_write_5m_tokens = _int(creation.get("ephemeral_5m_input_tokens"))
        # 内訳と合計が食い違う場合は、合計との差を 5 分キャッシュとして扱う
        u.cache_write_5m_tokens += max(0, total_write - u.cache_write_1h_tokens - u.cache_write_5m_tokens)
    else:
        u.cache_write_5m_tokens = total_write
    return u


@dataclass
class SessionUsage:
    by_model: dict[str, Usage] = field(default_factory=dict)
    subagent_files: int = 0
    first_at: str | None = None
    last_at: str | None = None

    @property
    def total(self) -> Usage:
        total = Usage()
        for u in self.by_model.values():
            total.add(u)
        return total

    @property
    def unknown_models(self) -> list[str]:
        return sorted(m for m in self.by_model if price_for(m) is None)

    @property
    def cost(self) -> float:
        return sum(u.cost(p) for m, u in self.by_model.items() if (p := price_for(m)) is not None)


def _assistant_usage(record: dict[str, Any] | None) -> tuple[str | None, str, str | None, Usage] | None:
    """API の応答レコードなら (message.id, モデル, 時刻, 消費量) を返す。それ以外は None。"""
    if record is None or record.get("type") != "assistant":
        return None
    message = record.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
        return None
    model = message.get("model")
    if not isinstance(model, str) or not model or model == SYNTHETIC_MODEL:
        return None
    ts = record.get("timestamp")
    mid = message.get("id")
    return (mid if isinstance(mid, str) and mid else None, model, ts if isinstance(ts, str) else None,
            _usage_of(message["usage"]))


def _subagent_files(path: Path) -> list[Path]:
    subagents = path.with_suffix("") / "subagents"
    if not subagents.is_dir():
        return []
    return sorted(p for p in subagents.glob("*.jsonl") if p.is_file() and not p.is_symlink())


def read_usage(path: Path) -> SessionUsage:
    """セッションファイル（とサブエージェントの記録）の消費量を集計する。元のファイルは読むだけ。"""
    files = [path, *_subagent_files(path)]
    latest: dict[str, tuple[str, Usage]] = {}  # message.id → (model, usage)。ストリーミングの途中経過は上書きする
    anonymous: list[tuple[str, Usage]] = []
    result = SessionUsage(subagent_files=len(files) - 1)
    for file in files:
        for record in _iter_lines(file):
            found = _assistant_usage(record)
            if found is None:
                continue
            mid, model, ts, usage = found
            if ts is not None:
                result.first_at = ts if result.first_at is None or ts < result.first_at else result.first_at
                result.last_at = ts if result.last_at is None or ts > result.last_at else result.last_at
            if mid is not None:
                latest[mid] = (model, usage)
            else:
                anonymous.append((model, usage))
    for model, usage in [*latest.values(), *anonymous]:
        result.by_model.setdefault(model, Usage()).add(usage)
    return result


# ---------------------------------------------------------------------------
# Issue 単位のレポート
# ---------------------------------------------------------------------------
def _launched_session_ids(app: App, worktree_ids: list[int]) -> set[str]:
    marks = ",".join("?" * len(worktree_ids))
    with app.db.read() as c:
        rows = c.execute(f"SELECT DISTINCT session_id FROM agent_runs WHERE agent='claude' AND session_id IS NOT NULL"
                         f" AND worktree_id IN ({marks})", worktree_ids).fetchall()
    return {r["session_id"] for r in rows}


def _source_of(s: sqlite3.Row) -> tuple[Path | None, str]:
    source = Path(s["source_path"]) if s["source_path"] else None
    backup = Path(s["backup_path"]) if s["backup_path"] else None
    if source and source.is_file():
        return source, "live"
    if backup and backup.is_file():
        return backup, "backup"
    return None, "missing"


def _models_dict(usage: SessionUsage) -> list[dict[str, Any]]:
    models = []
    for model, u in sorted(usage.by_model.items(), key=lambda kv: kv[1].total_tokens, reverse=True):
        price = price_for(model)
        models.append({"model": model, **u.to_dict(), "cost_usd": round(u.cost(price), 6) if price else None})
    return models


def session_entry(session_id: str, path: Path | None, origin: str, *, title: str | None = None,
                  launched_by_wtm: bool = True) -> dict[str, Any]:
    entry: dict[str, Any] = {"session_id": session_id, "title": title, "origin": origin,
                             "launched_by_wtm": launched_by_wtm, "first_at": None, "last_at": None,
                             "subagent_files": 0, "models": [], **Usage().to_dict(), "cost_usd": None,
                             "unknown_models": [], "error": None}
    if path is None:
        entry["error"] = "セッションの内容が元の保存先にもバックアップにもありません。"
        return entry
    try:
        usage = read_usage(path)
    except WtError as e:
        entry["error"] = e.message
        return entry
    entry.update(usage.total.to_dict())
    entry.update(first_at=usage.first_at, last_at=usage.last_at, subagent_files=usage.subagent_files,
                 models=_models_dict(usage), unknown_models=usage.unknown_models,
                 cost_usd=round(usage.cost, 6) if usage.by_model else 0.0)
    return entry


def _select_sessions(app: App, issue_number: int, session_ref: str | None,
                     include_external: bool) -> tuple[list[str], list[sqlite3.Row], set[str], int]:
    """集計対象のセッションを選ぶ。(警告, 対象, wtm が起動したセッション ID, 除外した wtm 外の件数)"""
    from . import sessions as sessions_mod

    warnings = sessions_mod.sync_sessions(app, issue_number)
    rows = sessions_mod.issue_rows(app, issue_number)
    launched = _launched_session_ids(app, [r["id"] for r in rows])
    candidates = [s for s in sessions_mod._sessions_of_issue(app, issue_number) if s["agent"] == "claude"]
    if session_ref is not None:
        matched = [s for s in candidates if s["session_id"] == session_ref] or [
            s for s in candidates if s["session_id"].startswith(session_ref)]
        if not matched:
            raise NotManagedError(f"Issue #{issue_number} にセッション {session_ref} はありません。",
                                  hint=f"wtm history {issue_number} で一覧を確認してください。")
        if len(matched) > 1:
            raise WtError(f"セッション {session_ref} に複数が一致します: "
                          + ", ".join(s["session_id"] for s in matched))
        selected = matched
    else:
        selected = [s for s in candidates if include_external or s["session_id"] in launched]
    excluded = 0 if session_ref is not None or include_external else len(candidates) - len(selected)
    return warnings, selected, launched, excluded


def collect_report(app: App, issue_number: int, *, session_ref: str | None = None,
                   include_external: bool = False) -> dict[str, Any]:
    """Issue のセッションごとの消費量と合計を返す（JSON 出力にもそのまま使う）。"""
    warnings, selected, launched, excluded = _select_sessions(app, issue_number, session_ref, include_external)

    entries = []
    for s in selected:
        path, origin = _source_of(s)
        entries.append(session_entry(s["session_id"], path, origin, title=s["title"],
                                     launched_by_wtm=s["session_id"] in launched))
    entries.sort(key=lambda e: (e["first_at"] or "", e["session_id"]))

    total = Usage()
    by_model: dict[str, Usage] = {}
    for e in entries:
        for m in e["models"]:
            u = Usage(m["requests"], m["input_tokens"], m["output_tokens"], m["cache_write_5m_tokens"],
                      m["cache_write_1h_tokens"], m["cache_read_tokens"])
            total.add(u)
            by_model.setdefault(m["model"], Usage()).add(u)
    unknown = sorted(m for m in by_model if price_for(m) is None)
    for e in entries:
        if e["error"]:
            warnings.append(f"{e['session_id']}: {e['error']}")
    if unknown:
        warnings.append("単価が不明なモデルは金額に含めていません: " + ", ".join(unknown))
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "generated_at": now_iso(),
        "issue": issue_number,
        "price_source": PRICE_SOURCE,
        "currency": "USD",
        "sessions": entries,
        "models": [{"model": m, **u.to_dict(), "cost_usd": round(u.cost(p), 6) if (p := price_for(m)) else None}
                   for m, u in sorted(by_model.items(), key=lambda kv: kv[1].total_tokens, reverse=True)],
        "total": {**total.to_dict(),
                  "cost_usd": round(sum(u.cost(p) for m, u in by_model.items() if (p := price_for(m))), 6)},
        "excluded_external_sessions": excluded,
        "warnings": warnings,
    }


def session_report(app: App, issue_number: int, session_id: str) -> dict[str, Any] | None:
    """1 セッションの消費量（wtm resume の終了時の表示用）。見つからなければ None。"""
    try:
        data = collect_report(app, issue_number, session_ref=session_id)
    except WtError:
        return None
    entry = data["sessions"][0]
    return None if entry["error"] else entry


# ---------------------------------------------------------------------------
# スキル単位のレポート（Issue #13）
# ---------------------------------------------------------------------------
NO_SKILL = "(スキルなし)"
FAMILIES = ("opus", "sonnet", "haiku")
SKILL_TOOLS = ("Skill", "SlashCommand")  # モデルがスキルを起動するツール（SlashCommand は旧名）
_COMMAND_NAME = re.compile(r"<command-name>\s*(.*?)\s*</command-name>", re.S)
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# ユーザーの指示ではないテキスト（ローカルコマンドの出力や中断の通知）
_NOT_PROMPT = ("<local-command-", "[Request interrupted", "Caveat:")


def model_family(model: str) -> str:
    """モデル ID を opus / sonnet / haiku / other に分類する。"""
    lowered = model.lower()
    return next((f for f in FAMILIES if f in lowered), "other")


@dataclass
class SkillSegment:
    """1 回のスキル起動（またはスキルを使わない指示）から、次の起動・指示までの消費量。"""

    session_id: str
    skill: str | None  # None: スキルなし
    args: str = ""
    invoked_by: str | None = None  # user（スラッシュコマンド） | model（Skill ツール） | None
    started_at: str | None = None
    main: dict[str, Usage] = field(default_factory=dict)
    sub: dict[str, Usage] = field(default_factory=dict)
    subagents: int = 0

    def add(self, model: str, usage: Usage, *, subagent: bool) -> None:
        (self.sub if subagent else self.main).setdefault(model, Usage()).add(usage)

    @property
    def requests(self) -> int:
        return sum(u.requests for u in [*self.main.values(), *self.sub.values()])

    @property
    def models(self) -> set[str]:
        return set(self.main) | set(self.sub)


def _user_text(record: dict[str, Any]) -> str | None:
    """ユーザーが入力した指示のテキスト。ツールの結果やメタ情報なら None。"""
    if record.get("isSidechain") or record.get("isMeta") or record.get("isCompactSummary"):
        return None
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    blocks = [b for b in content if isinstance(b, dict)]
    if any(b.get("type") == "tool_result" for b in blocks):
        return None
    return "\n".join(b["text"] for b in blocks if b.get("type") == "text" and isinstance(b.get("text"), str))


def _skill_tool_uses(record: dict[str, Any]) -> list[tuple[str, str, str]]:
    """応答に含まれるスキル起動の (tool_use の id, スキル名, 引数)。"""
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    found = []
    for b in content if isinstance(content, list) else []:
        if not isinstance(b, dict) or b.get("type") != "tool_use" or b.get("name") not in SKILL_TOOLS:
            continue
        data = b.get("input") if isinstance(b.get("input"), dict) else {}
        if b.get("name") == "Skill":
            name, args = str(data.get("skill") or "").strip(), str(data.get("args") or "")
        else:  # SlashCommand: {"command": "/name args"}
            name, _, args = str(data.get("command") or "").strip().partition(" ")
        if name:
            found.append((str(b.get("id") or ""), name if name.startswith("/") else "/" + name, args.strip()))
    return found


def read_skill_segments(path: Path, session_id: str) -> list[SkillSegment]:
    """セッションをスキルの起動ごとに区切って消費量を集計する。元のファイルは読むだけ。

    区切りは、スラッシュコマンドの入力、モデルによる Skill ツールの呼び出し、スキルを使わない指示の入力。
    Skill ツールを呼んだ応答そのものは、呼ぶ前の区間に数える。サブエージェントは開始時刻の区間に数える。
    """
    segments: list[SkillSegment] = []
    current: SkillSegment | None = None

    def begin(skill: str | None, args: str, by: str | None, ts: str | None) -> SkillSegment:
        nonlocal current
        if skill is None and current is not None and current.skill is None:
            return current  # スキルなしの指示が続く間は 1 つにまとめる
        current = SkillSegment(session_id, skill, args, by, ts)
        segments.append(current)
        return current

    latest: dict[str, tuple[SkillSegment, str, Usage]] = {}
    seen_tools: set[str] = set()
    for record in _iter_lines(path):
        if record is None:
            continue
        ts = record.get("timestamp") if isinstance(record.get("timestamp"), str) else None
        if record.get("type") == "user":
            text = _user_text(record)
            if text is None or not text.strip():
                continue
            name = _COMMAND_NAME.search(text)
            if name and name.group(1):
                args = _COMMAND_ARGS.search(text)
                skill = name.group(1) if name.group(1).startswith("/") else "/" + name.group(1)
                begin(skill, args.group(1).strip() if args else "", "user", ts)
            elif not text.lstrip().startswith(_NOT_PROMPT):
                begin(None, "", None, ts)
            continue
        found = _assistant_usage(record)
        if found is not None:
            mid, model, _, usage = found
            segment = current or begin(None, "", None, ts)
            if mid is None:
                segment.add(model, usage, subagent=False)
            else:  # ストリーミングの途中経過は上書きし、区間は最初の行で決める
                latest[mid] = (latest[mid][0] if mid in latest else segment, model, usage)
        if record.get("type") == "assistant" and not record.get("isSidechain"):
            for tool_id, skill, args in _skill_tool_uses(record):
                if tool_id and tool_id in seen_tools:
                    continue
                seen_tools.add(tool_id)
                begin(skill, args, "model", ts)
    for segment, model, usage in latest.values():
        segment.add(model, usage, subagent=False)

    for file in _subagent_files(path):
        sub_latest: dict[str, tuple[str, Usage]] = {}
        anonymous: list[tuple[str, Usage]] = []
        first: datetime | None = None
        for record in _iter_lines(file):
            found = _assistant_usage(record)
            if found is None:
                continue
            mid, model, ts, usage = found
            at = parse_iso(ts) if ts else None
            if at is not None and (first is None or at < first):
                first = at
            if mid is None:
                anonymous.append((model, usage))
            else:
                sub_latest[mid] = (model, usage)
        if not sub_latest and not anonymous:
            continue
        segment = _segment_at(segments, first) or begin(None, "", None, None)
        segment.subagents += 1
        for model, usage in [*sub_latest.values(), *anonymous]:
            segment.add(model, usage, subagent=True)
    return [s for s in segments if s.requests]


def _segment_at(segments: list[SkillSegment], at: datetime | None) -> SkillSegment | None:
    """時刻 at に実行中だった区間（at 以前に始まった最後の区間）。"""
    if not segments:
        return None
    chosen = segments[0]
    if at is None:
        return segments[-1]
    for s in segments:
        started = parse_iso(s.started_at) if s.started_at else None
        if started is not None and started <= at:
            chosen = s
    return chosen


def _cost_of(by_model: dict[str, Usage]) -> float:
    return sum(u.cost(p) for m, u in by_model.items() if (p := price_for(m)) is not None)


def _skill_row(segment: SkillSegment) -> dict[str, Any]:
    by_family = dict.fromkeys((*FAMILIES, "other"), 0.0)
    for m, u in [*segment.main.items(), *segment.sub.items()]:
        if (p := price_for(m)) is not None:
            by_family[model_family(m)] += u.cost(p)
    main, sub = _cost_of(segment.main), _cost_of(segment.sub)
    tokens = Usage()
    for u in [*segment.main.values(), *segment.sub.values()]:
        tokens.add(u)
    return {"session_id": segment.session_id, "started_at": segment.started_at, "skill": segment.skill,
            "args": segment.args, "invoked_by": segment.invoked_by, "requests": segment.requests,
            "subagents": segment.subagents, "total_tokens": tokens.total_tokens,
            "cost_usd": {**{k: round(v, 6) for k, v in by_family.items()}, "main": round(main, 6),
                         "sub": round(sub, 6), "total": round(main + sub, 6)},
            "ratio": 0.0, "unknown_models": sorted(m for m in segment.models if price_for(m) is None)}


def collect_skill_report(app: App, issue_number: int, *, session_ref: str | None = None,
                         include_external: bool = False) -> dict[str, Any]:
    """Issue のセッションをスキルの起動ごとに集計する（wtm credits --by-skill）。"""
    warnings, selected, _, excluded = _select_sessions(app, issue_number, session_ref, include_external)
    rows: list[dict[str, Any]] = []
    for s in selected:
        path, _ = _source_of(s)
        if path is None:
            warnings.append(f"{s['session_id']}: セッションの内容が元の保存先にもバックアップにもありません。")
            continue
        try:
            rows += [_skill_row(seg) for seg in read_skill_segments(path, s["session_id"])]
        except WtError as e:
            warnings.append(f"{s['session_id']}: {e.message}")
    rows.sort(key=lambda r: (parse_iso(r["started_at"]) or _EPOCH, r["session_id"]))
    keys = (*FAMILIES, "other", "main", "sub", "total")
    total = {k: round(sum(r["cost_usd"][k] for r in rows), 6) for k in keys}
    for i, r in enumerate(rows, 1):
        r["index"] = i
        r["ratio"] = round(r["cost_usd"]["total"] / total["total"], 6) if total["total"] else 0.0
    unknown = sorted({m for r in rows for m in r["unknown_models"]})
    if unknown:
        warnings.append("単価が不明なモデルは金額に含めていません: " + ", ".join(unknown))
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "kind": "skills",
        "generated_at": now_iso(),
        "issue": issue_number,
        "price_source": PRICE_SOURCE,
        "currency": "USD",
        "skills": rows,
        "total": {"requests": sum(r["requests"] for r in rows), "subagents": sum(r["subagents"] for r in rows),
                  "cost_usd": total},
        "excluded_external_sessions": excluded,
        "warnings": warnings,
    }
