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

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .claude_store import _iter_lines
from .db import now_iso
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


def read_usage(path: Path) -> SessionUsage:
    """セッションファイル（とサブエージェントの記録）の消費量を集計する。元のファイルは読むだけ。"""
    files = [path]
    subagents = path.with_suffix("") / "subagents"
    if subagents.is_dir():
        files += sorted(p for p in subagents.glob("*.jsonl") if p.is_file() and not p.is_symlink())
    latest: dict[str, tuple[str, Usage]] = {}  # message.id → (model, usage)。ストリーミングの途中経過は上書きする
    anonymous: list[tuple[str, Usage]] = []
    result = SessionUsage(subagent_files=len(files) - 1)
    for file in files:
        for record in _iter_lines(file):
            if record is None or record.get("type") != "assistant":
                continue
            message = record.get("message")
            if not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
                continue
            model = message.get("model")
            if not isinstance(model, str) or not model or model == SYNTHETIC_MODEL:
                continue
            ts = record.get("timestamp")
            if isinstance(ts, str):
                result.first_at = ts if result.first_at is None or ts < result.first_at else result.first_at
                result.last_at = ts if result.last_at is None or ts > result.last_at else result.last_at
            entry = (model, _usage_of(message["usage"]))
            mid = message.get("id")
            if isinstance(mid, str) and mid:
                latest[mid] = entry
            else:
                anonymous.append(entry)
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


def collect_report(app: App, issue_number: int, *, session_ref: str | None = None,
                   include_external: bool = False) -> dict[str, Any]:
    """Issue のセッションごとの消費量と合計を返す（JSON 出力にもそのまま使う）。"""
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
