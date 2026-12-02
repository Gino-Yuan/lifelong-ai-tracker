"""Grok collector: discovery, both SQLite formats, privacy, pricing, incremental sync."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from conftest import FIXTURES, REPO, TEST_PRICING
from lifelong_ai_tracker.analytics import summarize
from lifelong_ai_tracker.cli import cli
from lifelong_ai_tracker.collectors import (
    COLLECTORS,
    TOOL_ORDER,
    get_collector,
    tool_label,
)
from lifelong_ai_tracker.collectors import grok as grok_mod
from lifelong_ai_tracker.collectors.grok import GrokCollector
from lifelong_ai_tracker.pricing import (
    PricingTable,
    model_family,
    pricing_drift,
    provider_of,
    reprice,
)
from lifelong_ai_tracker.web import create_app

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
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)
_COST_COLS = ("cost_usd", "cost", "price_usd")
_TS_COLS = ("ts", "timestamp", "event_time", "created_at", "time")


def _builder():
    path = FIXTURES / "grok" / "build_grok_db.py"
    spec = importlib.util.spec_from_file_location("build_grok_db", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _sync(collector, ledger: Path, source: Path, pricing: PricingTable):
    return collector.sync(ledger, source, pricing=pricing)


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
    rows = _rows(ledger, "events")
    return [row for row in rows if str(row.get("tool") or "") == "grok"]


def _field(row: dict, *names: str):
    for name in names:
        if name in row and row[name] is not None:
            return row[name]
    raise AssertionError(f"none of {names} in {sorted(row)}")


def _tokens(row: dict) -> int:
    total = 0
    seen = False
    for name in _TOKEN_COLS:
        if name in row and row[name] is not None:
            total += int(row[name])
            seen = True
    if not seen:
        raise AssertionError(f"no token columns in {sorted(row)}")
    return total


def _stamp(row: dict) -> str:
    value = _field(row, *_TS_COLS)
    if isinstance(value, (int, float)) and value > 10_000_000_000:
        from datetime import datetime, timezone

        value = datetime.fromtimestamp(value / 1000, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    return str(value)


def _msg_index(message_id: str) -> int:
    return int(str(message_id).split(":p", 1)[1])


def _rates(table: PricingTable, model: str) -> tuple[float, float, float]:
    entry = table.lookup(model)
    if isinstance(entry, str):
        entry = table.get(entry) if hasattr(table, "get") else table.models[entry]

    def pick(*names: str) -> float:
        for name in names:
            if isinstance(entry, dict) and name in entry:
                return float(entry[name])
            if hasattr(entry, name):
                return float(getattr(entry, name))
        raise AssertionError(f"{model} missing {names}: {entry!r}")

    return (
        pick("input", "input_per_mtok"),
        pick("output", "output_per_mtok"),
        pick("cache_read", "cache_read_per_mtok"),
    )


def _canonical(table: PricingTable, model: str):
    found = table.lookup(model)
    if found is None or isinstance(found, str):
        return found
    for attr in ("model_id", "model", "key", "name", "id"):
        value = found.get(attr) if isinstance(found, dict) else getattr(found, attr, None)
        if isinstance(value, str):
            return value
    if isinstance(found, tuple) and isinstance(found[0], str):
        return found[0]
    raise AssertionError(f"canonical id missing for {model}: {found!r}")


def _blended_cost(table: PricingTable, model: str, tokens: int) -> float:
    inp, out, cache = _rates(table, model)
    rate = 0.90 * cache + 0.08 * inp + 0.02 * out
    return tokens * rate / 1_000_000


def _exact_cost(table: PricingTable, model: str, row: dict) -> float:
    inp, out, cache = _rates(table, model)
    cache_write = 0.0
    reasoning = out
    entry = table.lookup(model)
    if isinstance(entry, str):
        entry = table.get(entry) if hasattr(table, "get") else table.models[entry]
    if isinstance(entry, dict):
        cache_write = float(entry.get("cache_write", cache))
        reasoning = float(entry.get("reasoning", out))
    else:
        cache_write = float(getattr(entry, "cache_write", cache))
        reasoning = float(getattr(entry, "reasoning", out))
    return (
        int(row.get("input_tokens") or 0) * inp
        + int(row.get("output_tokens") or 0) * out
        + int(row.get("cache_read_tokens") or 0) * cache
        + int(row.get("cache_write_tokens") or 0) * cache_write
        + int(row.get("reasoning_tokens") or 0) * reasoning
    ) / 1_000_000


def _cost(row: dict) -> float:
    return float(_field(row, *_COST_COLS))


def _stat(stats, name: str):
    if isinstance(stats, dict):
        return stats[name]
    return getattr(stats, name)


def _replaced(stats) -> bool:
    blob = repr(stats if isinstance(stats, dict) else getattr(stats, "__dict__", stats))
    return "replaced" in blob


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
    assert found == sorted(found, key=lambda path: str(path))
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


def test_discovery_rejects_non_sqlite_and_unknown_schema(tmp_path: Path):
    collector = get_collector("grok")
    bogus = tmp_path / "session.sqlite"
    bogus.write_text("not a database", encoding="utf-8")
    with pytest.raises(ValueError):
        collector.discover(bogus)

    empty = tmp_path / "store.db"
    conn = sqlite3.connect(empty)
    conn.execute("CREATE TABLE notes(id INTEGER)")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError):
        collector.discover(empty)


def test_format_a_session_sqlite_events(tmp_path: Path, db_path: Path, pricing: PricingTable):
    fx = _builder()
    session_dir = tmp_path / "sessions" / "s1"
    session_db = fx.build_session_db(session_dir)
    stats = _sync(get_collector("grok"), db_path, session_db, pricing)
    assert _stat(stats, "bad_lines") >= 1

    rows = _events(db_path)
    assert len(rows) == 7
    parsed = []
    for row in rows:
        message_id = str(row["message_id"])
        assert message_id.startswith("context_est:p")
        assert row["session_id"] == "sess-fx-grok-0001"
        assert row["request_id"] == "sess-fx-grok-0001"
        assert _field(row, "project", "project_name", "cwd") == "alpha-proj"
        assert fx.SESSION_CANARY not in json.dumps(row)
        parsed.append(
            (_msg_index(message_id), row["model"], _tokens(row), _stamp(row)[:19])
        )
    assert sorted(parsed) == list(_SESSION_EXPECT)
    for index, model, tokens, _ts in _SESSION_EXPECT:
        match = next(row for row in rows if _msg_index(str(row["message_id"])) == index)
        assert _cost(match) == pytest.approx(_blended_cost(pricing, model, tokens))


def test_format_b_store_db_events(tmp_path: Path, db_path: Path, pricing: PricingTable):
    fx = _builder()
    store_db = fx.build_store_db(tmp_path / "chats" / "h1" / "c1")
    _sync(get_collector("grok"), db_path, store_db, pricing)
    rows = _events(db_path)
    assert len(rows) == 2
    paired = {}
    for row in rows:
        assert str(row["message_id"]).startswith("context_est:b")
        assert _field(row, "project", "project_name", "cwd") == "cli-proj"
        assert fx.STORE_CANARY not in json.dumps(row)
        assert _tokens(row) != 99_999
        paired[row["model"]] = _tokens(row)
        assert _cost(row) == pytest.approx(
            _blended_cost(pricing, row["model"], _tokens(row))
        )
    assert paired == {
        "grok-4.7-low-fast": 12_000,
        "cursor-grok-4.6-high-fast": 15_000,
    }


def test_content_canary_absent_from_ledger_and_exports(
    tmp_path: Path, db_path: Path, pricing: PricingTable
):
    fx = _builder()
    root, _session_db, _store_db = _layout(tmp_path, fx)
    _sync(get_collector("grok"), db_path, root, pricing)
    events = _rows(db_path, "events")
    checkpoints = _rows(db_path, "sync_checkpoints")
    assert events
    dumped = json.dumps({"events": events, "sync_checkpoints": checkpoints})
    assert fx.SESSION_CANARY not in dumped
    assert fx.STORE_CANARY not in dumped

    client = TestClient(create_app(db_path, TEST_PRICING))
    csv_response = client.get("/api/export", params={"format": "csv"})
    json_response = client.get("/api/export", params={"format": "json"})
    assert csv_response.status_code == 200
    assert json_response.status_code == 200
    exported = csv_response.text + json_response.text
    assert fx.SESSION_CANARY not in exported
    assert fx.STORE_CANARY not in exported


def test_sql_trace_avoids_select_star_and_raw_blobs(
    tmp_path: Path, db_path: Path, pricing: PricingTable, monkeypatch: pytest.MonkeyPatch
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
    _sync(get_collector("grok"), db_path, root, pricing)
    assert sqls
    for statement in sqls:
        assert "select *" not in statement.lower()
    json_queries = [
        statement
        for statement in sqls
        if "json_extract" in statement.lower() or "json_each" in statement.lower()
    ]
    assert json_queries
    for statement in json_queries:
        folded = statement.lower()
        assert "json_extract" in folded or "json_each" in folded
        assert "b.value" not in folded
        assert "select data" not in folded
        assert "select distinct data" not in folded


def test_sync_is_read_only(tmp_path: Path, db_path: Path, pricing: PricingTable):
    fx = _builder()
    _root, session_db, store_db = _layout(tmp_path, fx)
    before = {session_db: _sha256(session_db), store_db: _sha256(store_db)}
    collector = get_collector("grok")
    _sync(collector, db_path, session_db, pricing)
    _sync(collector, db_path, store_db, pricing)
    assert _sha256(session_db) == before[session_db]
    assert _sha256(store_db) == before[store_db]
    _assert_no_journal(session_db)
    _assert_no_journal(store_db)


def test_incremental_sync_append_and_replace(
    tmp_path: Path, db_path: Path, pricing: PricingTable, monkeypatch: pytest.MonkeyPatch
):
    fx = _builder()
    root, session_db, store_db = _layout(tmp_path, fx)
    session_dir = session_db.parent
    store_dir = store_db.parent
    collector = get_collector("grok")
    first = _sync(collector, db_path, root, pricing)
    total = len(_rows(db_path, "events"))
    assert total == 9

    def _boom(*_args, **_kwargs):
        raise AssertionError("connect_readonly should not run for an unchanged file")

    monkeypatch.setattr(grok_mod, "connect_readonly", _boom)
    unchanged = _sync(collector, db_path, root, pricing)
    assert _stat(unchanged, "files_unchanged") == 1
    monkeypatch.undo()

    fx.append_session_turn(session_dir)
    fx.append_store_step(store_dir)
    grown = _sync(collector, db_path, root, pricing)
    rows = _rows(db_path, "events")
    assert len(rows) == total + 2
    assert _stat(grown, "inserted") == 2
    assert _stat(grown, "updated") == 0
    assert len({row["message_id"] for row in rows}) == len(rows)
    models = {row["model"] for row in rows}
    assert "grok-4.7-medium" in models

    repeat = _sync(collector, db_path, root, pricing)
    assert _stat(repeat, "inserted") == 0
    assert _stat(repeat, "updated") == 0
    assert len(_rows(db_path, "events")) == total + 2

    payload = session_db.read_bytes()
    session_db.unlink()
    session_db.write_bytes(payload)
    replaced = _sync(collector, db_path, session_db, pricing)
    assert _stat(replaced, "files_reset") == 1
    assert _replaced(replaced)
    again = _sync(collector, db_path, session_db, pricing)
    assert _stat(again, "inserted") == 0
    assert _stat(again, "updated") == 0
    assert len({row["message_id"] for row in _rows(db_path, "events")}) == len(
        _rows(db_path, "events")
    )


def _token_snapshot(ledger: Path) -> list[tuple]:
    snap = []
    for row in _rows(ledger, "events"):
        snap.append(
            (
                row["message_id"],
                tuple(int(row.get(name) or 0) for name in _TOKEN_COLS),
            )
        )
    return sorted(snap)


def _zero_costs(ledger: Path) -> str:
    conn = _connect(ledger)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
        column = next(name for name in _COST_COLS if name in cols)
        conn.execute(f"UPDATE events SET {column}=0")
        conn.commit()
        return column
    finally:
        conn.close()


def test_blended_pricing_and_cache_hit_parity(
    tmp_path: Path, db_path: Path, pricing: PricingTable
):
    fx = _builder()
    root, _session_db, _store_db = _layout(tmp_path, fx)
    _sync(get_collector("grok"), db_path, root, pricing)
    for row in _events(db_path):
        assert str(row["message_id"]).startswith("context_est:")
        assert _cost(row) == pytest.approx(
            _blended_cost(pricing, row["model"], _tokens(row))
        )
    assert summarize(db_path).cache_hit_rate is None

    tokens_before = _token_snapshot(db_path)
    column = _zero_costs(db_path)
    assert pricing_drift(db_path, pricing)
    reprice(db_path, pricing)
    assert _token_snapshot(db_path) == tokens_before
    for row in _events(db_path):
        assert _cost(row) == pytest.approx(
            _blended_cost(pricing, row["model"], _tokens(row))
        )

    _zero_costs(db_path)
    cli_result = CliRunner().invoke(
        cli,
        ["reprice", "--db", str(db_path), "--pricing", str(TEST_PRICING)],
    )
    assert cli_result.exit_code == 0, cli_result.output
    assert _token_snapshot(db_path) == tokens_before

    _zero_costs(db_path)
    client = TestClient(create_app(db_path, TEST_PRICING))
    response = client.post("/api/pricing")
    assert response.status_code == 200
    assert _token_snapshot(db_path) == tokens_before
    assert column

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
                cache_read_tokens=8_000,
                cache_write_tokens=0,
                reasoning_tokens=0,
            )
            if path == claude_only:
                conn.execute("DELETE FROM events WHERE message_id LIKE 'context_est:%'")
            conn.commit()
        finally:
            conn.close()
    claude_rate = summarize(claude_only).cache_hit_rate
    assert claude_rate is not None
    assert summarize(combined).cache_hit_rate == pytest.approx(claude_rate)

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
            cache_read_tokens=9_000,
            cache_write_tokens=0,
            reasoning_tokens=0,
        )
    finally:
        conn.close()
    _zero_costs(exact_db)
    reprice(exact_db, pricing)
    exact_rows = [
        row
        for row in _rows(exact_db, "events")
        if row["message_id"] == "exact-grok-1"
    ]
    assert len(exact_rows) == 1
    assert _cost(exact_rows[0]) == pytest.approx(
        _exact_cost(pricing, "grok-4.7-xhigh", exact_rows[0])
    )
    exact_rate = summarize(exact_db).cache_hit_rate
    assert exact_rate is not None
    assert exact_rate != pytest.approx(claude_rate)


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
        assert _canonical(table, model) == canonical
        if canonical in expected_prices:
            assert _rates(table, model) == expected_prices[canonical]

    assert model_family("grok-4.7-xhigh") == "grok-4.7"
    assert model_family("grok-4.7-high-fast") == "grok-4.7-fast"
    assert model_family("cursor-grok-4.6-xhigh-fast") == "grok-4.6-fast"
    assert model_family("claude-haiku-5-5-thinking-high") == "claude-haiku-5-5"
    assert model_family("claude-4.6-sonnet-medium-thinking") == "claude-sonnet-4-6"

    custom_path = REPO / "pricing.json"
    custom_file = custom_path.with_name("pricing.grok47-only.json")
    # Isolated custom table: only the non-fast Grok 4.7 row exists.
    payload = {
        "models": {
            "grok-4.7": {
                "input": 2.0,
                "output": 6.0,
                "cache_read": 0.5,
                "cache_write": 0.5,
                "reasoning": 6.0,
            }
        }
    }
    # Write beside the test's tmp usage via the table loader's dict/path API.
    del custom_file
    loaded = json.loads((REPO / "pricing.json").read_text(encoding="utf-8"))
    if isinstance(loaded, dict) and "models" in loaded:
        bare = {"models": payload["models"]}
    else:
        bare = payload["models"]
    custom_pricing = Path(__file__).resolve().parent / "_grok_custom_pricing.json"
    custom_pricing.write_text(json.dumps(bare), encoding="utf-8")
    try:
        custom = PricingTable.load(custom_pricing)
        assert _canonical(custom, "grok-4.7-high-fast") == "grok-4.7"
    finally:
        custom_pricing.unlink(missing_ok=True)

    for model in (
        "grok-4.9",
        "grok-4.8-high-fast",
        "grok-4.9-fast",
        "gpt-6.9",
        "claude-opus-4-9-high",
    ):
        assert table.lookup(model) is None
