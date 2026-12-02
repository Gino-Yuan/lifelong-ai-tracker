"""Grok collector: discovery, both SQLite formats, privacy, pricing, incremental sync."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sqlite3
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from conftest import FIXTURES
from lifelong_tracker import analytics, cli
from lifelong_tracker.collectors import (
    COLLECTORS,
    TOOL_ORDER,
    get_collector,
    tool_label,
)
from lifelong_tracker.collectors import grok as grok_mod
from lifelong_tracker.collectors.grok import GrokCollector
from lifelong_tracker.pricing import (
    PricingTable,
    is_blended_total,
    is_grok_context_estimate,
    model_family,
    provider_of,
)
from lifelong_tracker.storage import connect
from lifelong_tracker.storage.db import pricing_drift, reprice
from lifelong_tracker.sync import sync_source
from lifelong_tracker.web.app import create_app

REPO = Path(__file__).resolve().parents[1]
BASE = "http://127.0.0.1:8765"
TODAY = date(2026, 12, 2)

_TS = {
    0: "2026-11-29T08:13:20",
    1: "2026-11-30T08:13:20",
    2: "2026-12-01T08:13:20",
}
_SESSION_EXPECT = (
    (1, "claude-haiku-5-5-thinking-high", 20_000, _TS[0]),
    (3, "claude-haiku-5-5-thinking-high", 20_000, _TS[0]),
    (5, "grok-4.7-high", 30_000, _TS[1]),
    (6, "grok-4.7-high", 40_000, _TS[1]),
    (8, "grok-4.7-high", 50_000, _TS[1]),
    (10, "grok-4.7-xhigh", 30_000, _TS[2]),
    (12, "grok-4.7-high-fast", 30_000, _TS[2]),
)
_TOKEN_COLS = (
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
)


def _builder():
    path = FIXTURES / "grok" / "build_grok_db.py"
    spec = importlib.util.spec_from_file_location("build_grok_db", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def grok_pricing_path(tmp_path: Path) -> Path:
    """Isolated writable copy of the repo pricing table with Grok + Claude models."""
    dst = tmp_path / "prices" / "pricing.json"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text((REPO / "pricing.json").read_text(encoding="utf-8"), encoding="utf-8")
    return dst


@pytest.fixture
def grok_pricing(grok_pricing_path: Path) -> PricingTable:
    return PricingTable.load(grok_pricing_path)


def _sync(collector: GrokCollector, ledger: Path, source: Path, pricing: PricingTable):
    with connect(ledger) as conn:
        return sync_source(conn, collector, source, pricing)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _connect(ledger: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(ledger)
    conn.row_factory = sqlite3.Row
    return conn


def _rows(ledger: Path, table: str) -> list[dict]:
    conn = _connect(ledger)
    try:
        found = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        if found is None:
            return []
        fetched = conn.execute(f"SELECT * FROM {table}").fetchall()
        return [dict(row) for row in fetched]
    finally:
        conn.close()


def _events(ledger: Path) -> list[dict]:
    return [row for row in _rows(ledger, "events") if row.get("tool") == "grok"]


def _tokens(row: dict) -> int:
    return sum(int(row.get(name) or 0) for name in _TOKEN_COLS)


def _msg_index(message_id: str) -> int:
    return int(str(message_id).split(":p", 1)[1])


def _blended_cost(table: PricingTable, model: str, tokens: int) -> float:
    hit = table.lookup(model)
    assert hit is not None, model
    price = hit[1]
    rate = 0.90 * price.cache_read + 0.08 * price.input + 0.02 * price.output
    return tokens * rate / 1_000_000


def _exact_cost(table: PricingTable, model: str, row: dict) -> float:
    hit = table.lookup(model)
    assert hit is not None, model
    price = hit[1]
    return price.cost(
        input_tokens=int(row["input_tokens"]),
        output_tokens=int(row["output_tokens"]),
        thinking_tokens=int(row["thinking_tokens"]),
        cache_read_tokens=int(row["cache_read_tokens"]),
        cache_write_tokens=int(row["cache_write_tokens"]),
    )


def _layout(tmp_path: Path, fx) -> tuple[Path, Path, Path]:
    root = tmp_path / "grok-home"
    session_db = fx.build_session_db(root / "sessions" / "s1")
    store_db = fx.build_store_db(root / "chats" / "h1" / "c1")
    return root, session_db, store_db


def _assert_no_journal(path: Path) -> None:
    parent = path.parent
    for suffix in ("-journal", "-wal", "-shm"):
        assert not (parent / f"{path.name}{suffix}").exists()


def _clone_event(conn: sqlite3.Connection, **overrides: object) -> None:
    source = conn.execute("SELECT * FROM events LIMIT 1").fetchone()
    cols = [desc[0] for desc in conn.execute("SELECT * FROM events LIMIT 0").description]
    data = dict(zip(cols, source))
    data.update(overrides)
    names = [col for col in cols if col != "id"]
    conn.execute(
        f"INSERT INTO events ({', '.join(names)}) VALUES ({', '.join('?' for _ in names)})",
        [data[col] for col in names],
    )
    conn.commit()


def test_registry_and_order():
    assert COLLECTORS["grok"] is GrokCollector
    assert TOOL_ORDER == (
        "claude-code",
        "antigravity",
        "opencode",
        "codex",
        "grok",
        "t3",
    )
    assert tool_label("grok") == "Grok"
    collector = get_collector("grok")
    assert collector.implemented
    assert collector.accepts_file


def test_discovery_finds_both_formats_sorted(tmp_path: Path):
    fx = _builder()
    root, session_db, store_db = _layout(tmp_path, fx)
    found = list(get_collector("grok").discover(root))
    assert found == sorted(found)
    assert found == [store_db, session_db]


def test_discovery_single_file_sources(tmp_path: Path):
    fx = _builder()
    session_db = fx.build_session_db(tmp_path / "sess")
    store_db = fx.build_store_db(tmp_path / "chat")
    collector = get_collector("grok")
    assert list(collector.discover(session_db)) == [session_db]
    assert list(collector.discover(store_db)) == [store_db]


def test_discovery_skips_symlinked_files_and_directories(tmp_path: Path):
    fx = _builder()
    root, session_db, store_db = _layout(tmp_path, fx)
    linked_file = tmp_path / "linked-session.sqlite"
    linked_file.symlink_to(session_db)
    linked_root = tmp_path / "linked-root"
    linked_root.mkdir()
    (linked_root / "sessions").symlink_to(session_db.parent.parent)
    (linked_root / "chats").symlink_to(store_db.parent.parent.parent)
    real_holder = tmp_path / "file-holder"
    real_holder.mkdir()
    (real_holder / "session.sqlite").symlink_to(session_db)
    collector = get_collector("grok")
    assert list(collector.discover(linked_file)) == []
    assert list(collector.discover(linked_root)) == []
    assert list(collector.discover(real_holder)) == []
    assert session_db in list(collector.discover(root))


def test_discovery_and_read_reject_non_sqlite_and_unknown_schema(tmp_path: Path):
    collector = get_collector("grok")
    bogus = tmp_path / "session.sqlite"
    bogus.write_text("not a database", encoding="utf-8")
    with pytest.raises(ValueError, match="not an SQLite database"):
        collector.discover(bogus)

    empty = tmp_path / "store.db"
    conn = sqlite3.connect(empty)
    conn.execute("CREATE TABLE notes(id INTEGER)")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="expected Grok/Cursor session tables"):
        collector.read_incremental(empty, None)

    bad_cols = tmp_path / "bad_cols.sqlite"
    conn = sqlite3.connect(bad_cols)
    conn.execute("CREATE TABLE ItemTable(k TEXT)")
    conn.execute("CREATE TABLE cursorDiskKV(k TEXT)")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="missing column"):
        collector.read_incremental(bad_cols, None)


def test_format_a_session_sqlite_events(tmp_path: Path, db_path: Path, grok_pricing: PricingTable):
    fx = _builder()
    session_dir = tmp_path / "sessions" / "s1"
    session_db = fx.build_session_db(session_dir)
    report = _sync(get_collector("grok"), db_path, session_db, grok_pricing)
    assert report.bad_lines >= 1

    rows = _events(db_path)
    assert len(rows) == 7
    parsed = []
    for row in rows:
        message_id = str(row["message_id"])
        assert message_id.startswith("context_est:p")
        assert row["session_id"] == "sess-fx-grok-0001"
        assert row["request_id"] == "sess-fx-grok-0001"
        assert row["project_name"] == "alpha-proj"
        assert fx.SESSION_CANARY not in json.dumps(row)
        parsed.append(
            (_msg_index(message_id), row["model"], _tokens(row), str(row["timestamp"])[:19])
        )
    assert sorted(parsed) == list(_SESSION_EXPECT)
    for index, model, tokens, _ts in _SESSION_EXPECT:
        match = next(row for row in rows if _msg_index(str(row["message_id"])) == index)
        assert match["cost_usd"] == pytest.approx(_blended_cost(grok_pricing, model, tokens))


def test_format_b_store_db_events(tmp_path: Path, db_path: Path, grok_pricing: PricingTable):
    fx = _builder()
    store_db = fx.build_store_db(tmp_path / "chats" / "h1" / "c1")
    _sync(get_collector("grok"), db_path, store_db, grok_pricing)
    rows = _events(db_path)
    assert len(rows) == 2
    paired = {}
    for row in rows:
        assert str(row["message_id"]).startswith("context_est:b")
        assert row["project_name"] == "cli-proj"
        assert fx.STORE_CANARY not in json.dumps(row)
        assert _tokens(row) != 99_999
        paired[row["model"]] = _tokens(row)
        assert row["cost_usd"] == pytest.approx(
            _blended_cost(grok_pricing, row["model"], _tokens(row))
        )
    assert paired == {
        "grok-4.7-low-fast": 12_000,
        "cursor-grok-4.6-high-fast": 15_000,
    }


def test_content_canary_absent_from_ledger_and_exports(
    tmp_path: Path, db_path: Path, grok_pricing_path: Path, grok_pricing: PricingTable
):
    fx = _builder()
    root, _session_db, _store_db = _layout(tmp_path, fx)
    _sync(get_collector("grok"), db_path, root, grok_pricing)
    events = _rows(db_path, "events")
    checkpoints = _rows(db_path, "sync_checkpoints")
    assert len(events) == 9
    dumped = json.dumps({"events": events, "sync_checkpoints": checkpoints})
    assert fx.SESSION_CANARY not in dumped
    assert fx.STORE_CANARY not in dumped

    client = TestClient(create_app(db_path, grok_pricing_path, today=lambda: TODAY), base_url=BASE)
    csv_response = client.get("/api/export", params={"format": "csv"})
    json_response = client.get("/api/export", params={"format": "json"})
    assert csv_response.status_code == 200
    assert json_response.status_code == 200
    exported = csv_response.text + json_response.text
    assert fx.SESSION_CANARY not in exported
    assert fx.STORE_CANARY not in exported


def test_sql_trace_avoids_select_star_and_raw_message_json(
    tmp_path: Path, db_path: Path, grok_pricing: PricingTable, monkeypatch: pytest.MonkeyPatch
):
    fx = _builder()
    root, _session_db, _store_db = _layout(tmp_path, fx)
    sqls: list[str] = []
    original = grok_mod.connect_readonly

    def traced(path, *args, **kwargs):
        conn = original(path, *args, **kwargs)
        conn.set_trace_callback(sqls.append)
        return conn

    monkeypatch.setattr(grok_mod, "connect_readonly", traced)
    _sync(get_collector("grok"), db_path, root, grok_pricing)
    assert sqls
    for statement in sqls:
        folded = " ".join(statement.lower().split())
        assert "select *" not in folded
    prompt_queries = [
        " ".join(s.lower().split())
        for s in sqls
        if "agenthost:prompt:" in s.lower()
        or ("$.role')" in s.lower() and "'assistant'" in s.lower())
    ]
    assert len(prompt_queries) == 2
    for folded in prompt_queries:
        assert "json_extract" in folded and "json_each" in folded
        # Raw blob column must only appear inside json_extract/json_each, never as a bare projection
        select_head = folded.split(" from ", 1)[0]
        assert ", b.value" not in select_head
        assert ", data" not in select_head
        assert not select_head.endswith(" b.value")
        assert not select_head.endswith(" data")


def test_sync_is_read_only(tmp_path: Path, db_path: Path, grok_pricing: PricingTable):
    fx = _builder()
    _root, session_db, store_db = _layout(tmp_path, fx)
    before = {session_db: _sha256(session_db), store_db: _sha256(store_db)}
    collector = get_collector("grok")
    _sync(collector, db_path, session_db, grok_pricing)
    _sync(collector, db_path, store_db, grok_pricing)
    assert _sha256(session_db) == before[session_db]
    assert _sha256(store_db) == before[store_db]
    _assert_no_journal(session_db)
    _assert_no_journal(store_db)


def test_incremental_sync_append_and_replace(
    tmp_path: Path, db_path: Path, grok_pricing: PricingTable, monkeypatch: pytest.MonkeyPatch
):
    fx = _builder()
    root, session_db, store_db = _layout(tmp_path, fx)
    session_dir = session_db.parent
    store_dir = store_db.parent
    collector = get_collector("grok")
    first = _sync(collector, db_path, root, grok_pricing)
    assert first.upsert.inserted == 9
    total = len(_rows(db_path, "events"))
    assert total == 9

    def _boom(*_args, **_kwargs):
        raise AssertionError("connect_readonly should not run for an unchanged file")

    monkeypatch.setattr(grok_mod, "connect_readonly", _boom)
    unchanged = _sync(collector, db_path, root, grok_pricing)
    assert unchanged.files_unchanged == 2
    monkeypatch.undo()

    fx.append_session_turn(session_dir)
    fx.append_store_step(store_dir)
    grown = _sync(collector, db_path, root, grok_pricing)
    rows = _rows(db_path, "events")
    assert len(rows) == total + 2
    assert grown.upsert.inserted == 2
    assert grown.upsert.updated == 0
    assert len({row["message_id"] for row in rows}) == len(rows)
    assert "grok-4.7-medium" in {row["model"] for row in rows}

    repeat = _sync(collector, db_path, root, grok_pricing)
    assert repeat.upsert.inserted == 0
    assert repeat.upsert.updated == 0
    assert len(_rows(db_path, "events")) == total + 2

    # Atomic replace via a separate temp file guarantees a distinct inode on APFS/ext4/NTFS.
    replacement = session_db.with_name("session.sqlite.replacement")
    replacement.write_bytes(session_db.read_bytes())
    os.replace(replacement, session_db)
    replaced = _sync(collector, db_path, session_db, grok_pricing)
    assert replaced.files_reset == 1
    assert any(reason == "replaced" for _p, reason in replaced.resets)
    again = _sync(collector, db_path, session_db, grok_pricing)
    assert again.upsert.inserted == 0
    assert again.upsert.updated == 0
    all_rows = _rows(db_path, "events")
    assert len({row["message_id"] for row in all_rows}) == len(all_rows)


def _token_snapshot(ledger: Path) -> list[tuple]:
    return sorted(
        (row["message_id"], tuple(int(row.get(name) or 0) for name in _TOKEN_COLS))
        for row in _rows(ledger, "events")
    )


def _zero_costs(ledger: Path) -> None:
    conn = _connect(ledger)
    try:
        conn.execute("UPDATE events SET cost_usd = 0")
        conn.commit()
    finally:
        conn.close()


def test_blended_pricing_and_cache_hit_parity(
    tmp_path: Path, db_path: Path, grok_pricing_path: Path, grok_pricing: PricingTable
):
    fx = _builder()
    root, _session_db, _store_db = _layout(tmp_path, fx)
    _sync(get_collector("grok"), db_path, root, grok_pricing)
    for row in _events(db_path):
        assert str(row["message_id"]).startswith("context_est:")
        assert row["cost_usd"] == pytest.approx(
            _blended_cost(grok_pricing, row["model"], _tokens(row))
        )
    with connect(db_path) as conn:
        assert analytics.summarize(conn, "lifelong", TODAY).cache_hit_rate is None

    tokens_before = _token_snapshot(db_path)
    _zero_costs(db_path)
    with connect(db_path) as conn:
        assert pricing_drift(conn, grok_pricing)
        reprice(conn, grok_pricing)
        assert pricing_drift(conn, grok_pricing) == []
    assert _token_snapshot(db_path) == tokens_before
    for row in _events(db_path):
        assert row["cost_usd"] == pytest.approx(
            _blended_cost(grok_pricing, row["model"], _tokens(row))
        )

    _zero_costs(db_path)
    cli_result = CliRunner().invoke(
        cli.app,
        ["reprice", "--db", str(db_path), "--pricing", str(grok_pricing_path)],
    )
    assert cli_result.exit_code == 0, cli_result.output
    assert _token_snapshot(db_path) == tokens_before
    for row in _events(db_path):
        assert row["cost_usd"] == pytest.approx(
            _blended_cost(grok_pricing, row["model"], _tokens(row))
        )

    # Web POST /api/pricing updates a Grok rate and reprices blended rows cleanly
    client = TestClient(create_app(db_path, grok_pricing_path, today=lambda: TODAY), base_url=BASE)
    response = client.post(
        "/api/pricing",
        json={"model": "grok-4.7", "input": 3.0, "output": 9.0, "thinking": 9.0, "cache_read": 0.75, "cache_write": 0.0},
        headers={"Origin": BASE},
    )
    assert response.status_code == 200, response.text
    assert _token_snapshot(db_path) == tokens_before
    updated_table = PricingTable.load(grok_pricing_path)
    for row in _events(db_path):
        assert row["cost_usd"] == pytest.approx(
            _blended_cost(updated_table, row["model"], _tokens(row))
        )

    # Underscore literal guard: contextXest:p1 must NOT be treated as a blended Grok row
    assert is_grok_context_estimate("grok", "context_est:p1") is True
    assert is_grok_context_estimate("grok", "contextXest:p1") is False
    assert is_blended_total("grok", "contextXest:p1") is False
    non_prefix_db = tmp_path / "non-prefix.db"
    non_prefix_db.write_bytes(db_path.read_bytes())
    conn = _connect(non_prefix_db)
    try:
        _clone_event(
            conn,
            tool="grok",
            model="grok-4.7-high",
            message_id="contextXest:p99",
            input_tokens=100_000,
            output_tokens=0,
            thinking_tokens=0,
            cache_read_tokens=0,
            cache_write_tokens=0,
        )
    finally:
        conn.close()
    with connect(non_prefix_db) as conn:
        reprice(conn, updated_table)
        assert pricing_drift(conn, updated_table) == []
    non_prefix_row = next(r for r in _rows(non_prefix_db, "events") if r["message_id"] == "contextXest:p99")
    assert non_prefix_row["cost_usd"] == pytest.approx(_exact_cost(updated_table, "grok-4.7-high", non_prefix_row))

    # Cache Hit % parity: Grok context_est:* rows do NOT drag down Claude Code's Cache Hit %
    claude_only = tmp_path / "claude-only.db"
    combined = tmp_path / "combined.db"
    claude_only.write_bytes(db_path.read_bytes())
    combined.write_bytes(db_path.read_bytes())
    for path in (claude_only, combined):
        conn = _connect(path)
        try:
            _clone_event(
                conn,
                tool="claude-code",
                model="claude-sonnet-4-6",
                message_id="claude-cache-1",
                input_tokens=2_000,
                output_tokens=100,
                thinking_tokens=0,
                cache_read_tokens=8_000,
                cache_write_tokens=0,
            )
            if path == claude_only:
                conn.execute("DELETE FROM events WHERE substr(message_id, 1, 12) = 'context_est:'")
            conn.commit()
        finally:
            conn.close()
    with connect(claude_only) as conn:
        claude_rate = analytics.summarize(conn, "lifelong", TODAY).cache_hit_rate
    with connect(combined) as conn:
        combined_rate = analytics.summarize(conn, "lifelong", TODAY).cache_hit_rate
    assert claude_rate == pytest.approx(0.8)
    assert combined_rate == pytest.approx(claude_rate)

    # Exact-token Grok event (e.g. OpenCode calling grok-4.7-xhigh) uses exact 5-category pricing & Cache Hit %
    exact_db = tmp_path / "exact.db"
    exact_db.write_bytes(claude_only.read_bytes())
    conn = _connect(exact_db)
    try:
        _clone_event(
            conn,
            tool="opencode",
            model="grok-4.7-xhigh",
            message_id="exact-grok-1",
            input_tokens=1_000,
            output_tokens=500,
            thinking_tokens=0,
            cache_read_tokens=9_000,
            cache_write_tokens=0,
        )
    finally:
        conn.close()
    _zero_costs(exact_db)
    with connect(exact_db) as conn:
        reprice(conn, updated_table)
        exact_rate = analytics.summarize(conn, "lifelong", TODAY).cache_hit_rate
    exact_row = next(r for r in _rows(exact_db, "events") if r["message_id"] == "exact-grok-1")
    assert exact_row["cost_usd"] == pytest.approx(_exact_cost(updated_table, "grok-4.7-xhigh", exact_row))
    assert exact_rate == pytest.approx((8_000 + 9_000) / (2_000 + 8_000 + 1_000 + 9_000))


def test_cross_model_adaptation_against_repo_pricing():
    table = PricingTable.load(REPO / "pricing.json")
    for model in (
        "grok-4.7",
        "grok-4.7-high-fast",
        "cursor-grok-4.6-xhigh-fast",
        "xai/grok-4.5",
        "x-ai/grok-4-fast",
        "grok-code-fast-1",
        "grok-3-mini",
    ):
        assert provider_of(model) == "Grok"

    families = {
        "grok-4.7-low": "grok-4.7",
        "grok-4.7-medium": "grok-4.7",
        "grok-4.7-high": "grok-4.7",
        "grok-4.7-xhigh": "grok-4.7",
        "grok-4.7-low-fast": "grok-4.7-fast",
        "grok-4.7-medium-fast": "grok-4.7-fast",
        "grok-4.7-high-fast": "grok-4.7-fast",
        "grok-4.7-xhigh-fast": "grok-4.7-fast",
        "cursor-grok-4.6-high": "grok-4.6",
        "cursor-grok-4.6-xhigh-fast": "grok-4.6-fast",
        "cursor-grok-4.5-low": "grok-4.5",
        "cursor-grok-4.5-high-fast": "grok-4.5-fast",
        "grok-4.5-fast-xhigh": "grok-4.5-fast",
        "xai/grok-4": "grok-4",
        "x-ai/grok-4-fast": "grok-4-fast",
        "grok-code-fast-1": "grok-code-fast-1",
        "grok-3-mini": "grok-3-mini",
        "claude-haiku-5-5-thinking-high": "claude-haiku-5-5",
        "claude-opus-5-5-max-fast": "claude-opus-5-5",
        "claude-opus-5-thinking-xhigh-fast": "claude-opus-5",
        "claude-4.6-sonnet-medium-thinking": "claude-sonnet-4-6",
        "claude-4.5-opus-high": "claude-opus-4-5",
        "claude-4-sonnet-thinking": "claude-sonnet-4",
        "gpt-5.6-sol-high-fast": "gpt-5.6-sol",
        "gpt-5.6-sol-max": "gpt-5.6-sol",
        "gpt-5.6-sol-none": "gpt-5.6-sol",
        "gpt-5.6-terra-xhigh-fast": "gpt-5.6-terra",
    }
    expected_prices = {
        "grok-4.7": (2.0, 6.0, 0.50),
        "grok-4.7-fast": (4.0, 12.0, 1.00),
    }
    for model, canonical in families.items():
        hit = table.lookup(model)
        assert hit is not None, model
        assert hit[0] == canonical, (model, hit[0], canonical)
        if canonical in expected_prices:
            p = hit[1]
            assert (p.input, p.output, p.cache_read) == expected_prices[canonical]

    assert model_family("grok-4.7-xhigh") == "grok-4.7"
    assert model_family("grok-4.7-high-fast") == "grok-4.7-fast"
    assert model_family("cursor-grok-4.6-xhigh-fast") == "grok-4.6-fast"
    assert model_family("claude-haiku-5-5-thinking-high") == "claude-haiku-5-5"
    assert model_family("claude-4.6-sonnet-medium-thinking") == "claude-sonnet-4-6"

    custom = PricingTable.from_dict({
        "models": {
            "grok-4.7": {"input": 2.0, "output": 6.0, "thinking": 6.0, "cache_read": 0.5, "cache_write": 0.0}
        }
    })
    assert custom.lookup("grok-4.7-high-fast")[0] == "grok-4.7"

    for model in (
        "grok-4.9",
        "grok-4.8-high-fast",
        "grok-4.9-fast",
        "gpt-6.9",
        "claude-opus-4-9-high",
    ):
        assert table.lookup(model) is None


def test_malformed_json_and_string_content_blobs_do_not_crash(
    tmp_path: Path, db_path: Path, grok_pricing: PricingTable
):
    fx = _builder()
    root, session_db, store_db = _layout(tmp_path, fx)

    # Inject edge-case blobs: binary blob starting with '{', string content, mixed content array.
    string_content_msg = json.dumps(
        {"id": "plain-1", "role": "assistant", "content": "plain text without array"}
    ).encode("utf-8")
    mixed_array_msg = json.dumps(
        {
            "id": "mixed-1",
            "role": "assistant",
            "content": [
                "raw-string-item",
                42,
                None,
                {"providerOptions": {"cursor": {"modelName": "grok-4.7-high"}}},
            ],
        }
    ).encode("utf-8")
    brace_binary = b"{not\xffvalid\x00json"

    sconn = sqlite3.connect(session_db)
    try:
        for idx, payload in ((90, string_content_msg), (91, mixed_array_msg), (92, brace_binary)):
            digest = hashlib.sha256(payload).digest()
            sconn.execute(
                "INSERT OR REPLACE INTO cursorDiskKV(key, value) VALUES(?, ?)",
                (f"agentKv:blob:{digest.hex()}", payload),
            )
            sconn.execute(
                "INSERT OR REPLACE INTO cursorDiskKV(key, value) VALUES(?, ?)",
                (f"agentHost:prompt:{idx:012d}", digest),
            )
        sconn.commit()
    finally:
        sconn.close()

    bconn = sqlite3.connect(store_db)
    try:
        for blob_id, payload in (
            ("plain1", string_content_msg),
            ("mixed1", mixed_array_msg),
            ("brace1", brace_binary),
        ):
            bconn.execute(
                "INSERT OR REPLACE INTO blobs(id, data) VALUES(?, ?)",
                (blob_id, payload),
            )
        bconn.commit()
    finally:
        bconn.close()

    report = _sync(get_collector("grok"), db_path, root, grok_pricing)
    assert report.upsert.inserted >= 9
    models = {row["model"] for row in _events(db_path)}
    assert "grok-4.7-high" in models
    assert "unknown" in models  # plain-1 trailing assistant prompt without modelName falls back safely


def test_wal_store_fast_skips_immediately_on_second_sync(
    tmp_path: Path, db_path: Path, grok_pricing: PricingTable
):
    fx = _builder()
    store_db = fx.build_store_db(tmp_path / "chats" / "h1" / "wal-chat")
    # Put the DB in WAL mode and close cleanly so no -wal sidecar exists before sync 1.
    conn = sqlite3.connect(store_db)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.commit()
    finally:
        conn.close()
    assert not store_db.with_name("store.db-wal").exists()

    collector = get_collector("grok")
    r1 = _sync(collector, db_path, store_db, grok_pricing)
    assert r1.upsert.inserted == 2
    r2 = _sync(collector, db_path, store_db, grok_pricing)
    assert r2.files_unchanged == 1
    assert r2.files_scanned == 0


def test_project_name_normalization_filters_worktrees_and_home_dirs():
    fn = grok_mod._project_from_path
    # Real project directories stay intact
    assert fn("/Users/demo/Documents/Lifelong AI Tracker") == "Lifelong AI Tracker"
    assert fn("file:///Users/demo/Desktop/stats_hw") == "stats_hw"
    assert fn("file:///Users/demo/my%20app") == "my app"
    assert fn("C:\\Users\\alice\\Code\\my-proj") == "my-proj"
    # Bare home directories never leak OS username as a project name
    assert fn("/Users/alice") is None
    assert fn("file:///Users/alice/") is None
    assert fn("/home/bob") is None
    assert fn("C:\\Users\\alice") is None
    # Known agent worktree conventions resolve back to the real repository name
    assert fn("/Users/alice/.cursor/worktrees/my-repo/wt-01") == "my-repo"
    assert fn("/Users/alice/Projects/my-repo/.claude/worktrees/feat-x") == "my-repo"
    assert fn("/Users/alice/Projects/my-repo/.git/worktrees/feat-y") == "my-repo"
    # Tool-internal hidden directories and ephemeral timestamped worktrees fall back to default
    assert fn("/Users/alice/.local/share/cursor-grok-mcp/worktrees/my-repo-task-20261202-163244") is None
    assert fn("/Users/alice/.gemini/antigravity/brain/abc-123/scratch") is None
    assert fn("/tmp/worktrees/demo-fix-20261202-155449") is None


def test_overview_and_card_mark_grok_unsplit_tokens(
    tmp_path: Path, db_path: Path, grok_pricing_path: Path, grok_pricing: PricingTable
):
    fx = _builder()
    root, _session_db, _store_db = _layout(tmp_path, fx)
    _sync(get_collector("grok"), db_path, root, grok_pricing)

    client = TestClient(create_app(db_path, grok_pricing_path, today=lambda: TODAY), base_url=BASE)
    ov = client.get("/api/overview", params={"range": "lifelong", "tool": "grok"}).json()
    tot = ov["totals"]
    assert tot["cache_hit_rate"] is None
    assert tot["no_breakdown_events"] == tot["events"] == 9
    assert tot["no_breakdown_tokens"] == tot["total_tokens"]

    card_svg = client.get("/api/card", params={"range": "lifelong", "tool": "grok"}).text
    assert "TOKEN MIX · ESTIMATED (90/8/2)" in card_svg
    assert "90.0%" in card_svg and "8.0%" in card_svg and "2.0%" in card_svg
    assert "No cache breakdown" in card_svg

    # Mixed ledger (Claude Code + Grok): unsplit tokens blend via 90/8/2 into the five categories.
    conn = _connect(db_path)
    try:
        _clone_event(
            conn,
            tool="claude-code",
            model="claude-sonnet-4-6",
            message_id="claude-mix-1",
            input_tokens=2_000,
            output_tokens=500,
            thinking_tokens=0,
            cache_read_tokens=8_000,
            cache_write_tokens=0,
        )
    finally:
        conn.close()
    mixed_ov = client.get("/api/overview", params={"range": "lifelong"}).json()["totals"]
    assert mixed_ov["no_breakdown_tokens"] == tot["total_tokens"]
    assert mixed_ov["total_tokens"] == tot["total_tokens"] + 10_500
    mixed_svg = client.get("/api/card", params={"range": "lifelong"}).text
    assert "Input" in mixed_svg and "Output" in mixed_svg and "Cache Read" in mixed_svg
