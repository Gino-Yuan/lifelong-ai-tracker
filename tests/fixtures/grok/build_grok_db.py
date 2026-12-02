"""Deterministic Grok session/store SQLite fixtures (stdlib only)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import struct
import time
from pathlib import Path

SESSION_CANARY = "FAKE_GROK_SESSION_CANARY_9911"
STORE_CANARY = "FAKE_GROK_STORE_CANARY_8822"

_SESSION_TURNS = (
    {
        "idx": 0,
        "ts": 1795940000000,
        "turns": (0, 1),
        "body": (0, 4),
        "used_tokens": 20000,
    },
    {
        "idx": 1,
        "ts": 1796026400000,
        "turns": (0, 2),
        "body": (0, 9),
        "used_tokens": 50000,
    },
    {
        "idx": 2,
        "ts": 1796112800000,
        "turns": (0, 3),
        "body": (9, 13),
        "used_tokens": 30000,
    },
)


def _varint(n: int) -> bytes:
    if n < 0:
        raise ValueError("varint must be non-negative")
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _field_varint(fno: int, val: int) -> bytes:
    return _varint((fno << 3) | 0) + _varint(val)


def _field_bytes(fno: int, payload: bytes) -> bytes:
    return _varint((fno << 3) | 2) + _varint(len(payload)) + payload


def encode_state_proto(
    *,
    used_tokens: int = 0,
    max_tokens: int = 256000,
    msg_refs: list[bytes] = (),
    workspace_uri: str | None = None,
    started_ms: int | None = None,
    pending_payload: bytes | None = None,
    use_breakdown_fallback: bool = False,
) -> bytes:
    parts: list[bytes] = []
    for ref in msg_refs:
        if len(ref) != 32:
            raise ValueError("msg ref must be 32 bytes")
        parts.append(_field_bytes(1, ref))
    if pending_payload is not None:
        parts.append(_field_bytes(4, pending_payload))
    if used_tokens > 0:
        if use_breakdown_fallback:
            inner = _field_varint(1, used_tokens) + _field_varint(2, max_tokens)
            details = _field_bytes(3, inner)
        else:
            details = _field_varint(1, used_tokens) + _field_varint(2, max_tokens)
        parts.append(_field_bytes(5, details))
    if workspace_uri is not None:
        parts.append(_field_bytes(9, workspace_uri.encode("utf-8")))
    if started_ms is not None:
        parts.append(_field_varint(26, started_ms))
    return b"".join(parts)


def encode_turn_proto(
    started_ms: int | None = None,
    ended_ms: int | None = None,
    request_id: str = "req-fx-1",
) -> bytes:
    inner = _field_bytes(3, request_id.encode("utf-8"))
    if started_ms is not None or ended_ms is not None:
        run = b""
        if started_ms is not None:
            run += _field_varint(3, started_ms)
        if ended_ms is not None:
            run += _field_varint(4, ended_ms)
        inner += _field_bytes(17, run)
    return _field_bytes(1, inner)


def frame_root_blob(header: dict, proto: bytes) -> bytes:
    hdr_bytes = json.dumps(header, separators=(",", ":")).encode("utf-8")
    return struct.pack("<I", len(hdr_bytes)) + hdr_bytes + proto


def _sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _json_bytes(obj: dict) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _write_json(path: Path, obj: dict) -> None:
    path.write_text(
        json.dumps(obj, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _bump_mtime(path: Path) -> None:
    current = path.stat().st_mtime_ns
    updated = max(current + 1_000_000_000, time.time_ns())
    os.utime(path, ns=(updated, updated))


def _session_parent() -> str:
    return f"/Users/demo/secret_{SESSION_CANARY}_parent/alpha-proj"


def _session_uri() -> str:
    return "file://" + _session_parent()


def _assistant_msg(msg_id: str, model: str, canary: str, *, include_tool_call: bool = False) -> dict:
    blocks: list[dict] = [
        {"type": "reasoning", "text": f"thinking {msg_id} {canary}"},
        {
            "type": "text",
            "text": f"assistant {msg_id} {canary}",
            "providerOptions": {"cursor": {"modelName": model}},
        },
    ]
    if include_tool_call:
        blocks.append(
            {
                "type": "tool-call",
                "toolName": "shell",
                "args": {"cmd": f"echo {canary}"},
            }
        )
    return {"id": msg_id, "role": "assistant", "content": blocks}


def _session_messages() -> list[dict]:
    c = SESSION_CANARY
    haiku = "claude-haiku-5-5-thinking-high"

    def user(idx: int, content: str, *, role: str = "user") -> dict:
        return {"id": f"msg-{idx}", "role": role, "content": content}

    return [
        user(0, f"user prompt 0 {c}"),
        _assistant_msg("msg-1", haiku, c, include_tool_call=True),
        user(2, f"tool result 2 {c}", role="tool"),
        _assistant_msg("msg-3", haiku, c),
        user(4, f"user prompt 4 {c}"),
        _assistant_msg("msg-5", "grok-4.7-high", c),
        _assistant_msg("msg-6", "grok-4.7-high", c),
        user(7, f"user prompt 7 {c}"),
        _assistant_msg("msg-8", "grok-4.7-high", c),
        user(9, f"user prompt 9 {c}"),
        _assistant_msg("msg-10", "grok-4.7-xhigh", c),
        user(11, f"user prompt 11 {c}"),
        _assistant_msg("msg-12", "grok-4.7-high-fast", c),
    ]


def _message_blob(row: dict) -> bytes:
    return _json_bytes(row)


def _framed_state_root(
    *,
    turns: tuple[int, int] | list[int],
    body: tuple[int, int] | list[int],
    used_tokens: int,
    started_ms: int,
    use_breakdown_fallback: bool = False,
) -> bytes:
    header = {
        "turns": [int(turns[0]), int(turns[1])],
        "body": [int(body[0]), int(body[1])],
    }
    proto = encode_state_proto(
        used_tokens=used_tokens,
        workspace_uri=_session_uri(),
        started_ms=started_ms,
        use_breakdown_fallback=use_breakdown_fallback,
    )
    return frame_root_blob(header, proto)


def _put_item(conn: sqlite3.Connection, key: str, value: bytes) -> None:
    conn.execute(
        "INSERT INTO ItemTable(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def _put_kv(conn: sqlite3.Connection, key: str, value: bytes) -> None:
    conn.execute(
        "INSERT INTO cursorDiskKV(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def _store_blob(conn: sqlite3.Connection, data: bytes) -> tuple[bytes, str]:
    digest = _sha256(data)
    blob_id = digest.hex()
    _put_kv(conn, f"agentKv:blob:{blob_id}", data)
    return digest, blob_id


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=DELETE")
    return conn


def _session_manifest(session_id: str, created_at_ms: int, latest: str) -> dict:
    return {
        "sessionId": session_id,
        "createdAtMs": created_at_ms,
        "latestRootBlobIdHex": latest,
    }


def build_session_db(session_dir: Path, *, session_id: str = "sess-fx-grok-0001") -> Path:
    session_dir = Path(session_dir)
    session_dir.mkdir(parents=True, exist_ok=True)
    db_path = session_dir / "session.sqlite"
    if db_path.exists():
        db_path.unlink()
    messages = _session_messages()
    msg_blobs = [_message_blob(row) for row in messages]
    created_at = int(_SESSION_TURNS[0]["ts"])
    conn = _connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE ItemTable(key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)"
        )
        conn.execute(
            "CREATE TABLE cursorDiskKV(key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)"
        )
        for idx, blob in enumerate(msg_blobs):
            digest, _blob_id = _store_blob(conn, blob)
            _put_kv(conn, f"agentHost:prompt:{idx:012d}", digest)
        latest = ""
        for spec in _SESSION_TURNS:
            turn_idx = int(spec["idx"])
            ts_ms = int(spec["ts"])
            turn_proto = encode_turn_proto(
                started_ms=ts_ms,
                ended_ms=ts_ms,
                request_id=f"req-fx-{turn_idx + 1}",
            )
            turn_digest, _turn_hex = _store_blob(conn, turn_proto)
            _put_kv(conn, f"agentHost:turns:{turn_idx:012d}", turn_digest)

            root = _framed_state_root(
                turns=spec["turns"],
                body=spec["body"],
                used_tokens=int(spec["used_tokens"]),
                started_ms=created_at,
                use_breakdown_fallback=(turn_idx == 2),
            )
            _root_digest, latest = _store_blob(conn, root)
            _put_item(
                conn,
                f"agentHost:anchor:{turn_idx:012d}",
                _json_bytes({"rootBlobIdHex": latest}),
            )
        # Corrupt framed root blob referenced by an anchor exercises bad_lines accounting.
        _put_kv(conn, "agentKv:blob:deadbeef", b"\xff\xff\xff\xffbad")
        _put_item(
            conn,
            "agentHost:anchor:000000000099",
            _json_bytes({"rootBlobIdHex": "deadbeef"}),
        )
        manifest = _session_manifest(session_id, created_at, latest)
        _put_item(conn, "agentHost:sessionManifest", _json_bytes(manifest))
        conn.commit()
    finally:
        conn.close()
    _write_json(
        session_dir / "meta.json",
        {
            "sessionId": session_id,
            "createdAtMs": created_at,
            "updatedAtMs": int(_SESSION_TURNS[-1]["ts"]),
            "title": f"Title {SESSION_CANARY}",
            "workspacePaths": [_session_parent()],
            "latestRootBlobIdHex": latest,
        },
    )
    return db_path


def append_session_turn(
    session_dir: Path,
    *,
    turn_idx: int = 3,
    prompt_idx: int = 13,
    model: str = "grok-4.7-xhigh",
    used_tokens: int = 42000,
    ts_ms: int = 1796199200000,
) -> Path:
    session_dir = Path(session_dir)
    db_path = session_dir / "session.sqlite"
    meta_path = session_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    new_blob = _message_blob(_assistant_msg(f"msg-{prompt_idx}", model, SESSION_CANARY))
    turn_proto = encode_turn_proto(
        started_ms=ts_ms,
        ended_ms=ts_ms,
        request_id=f"req-fx-{turn_idx + 1}",
    )
    root = _framed_state_root(
        turns=(0, turn_idx + 1),
        body=(9, prompt_idx + 1),
        used_tokens=used_tokens,
        started_ms=int(meta["createdAtMs"]),
    )
    conn = _connect(db_path)
    try:
        msg_digest, _ = _store_blob(conn, new_blob)
        _put_kv(conn, f"agentHost:prompt:{prompt_idx:012d}", msg_digest)
        turn_digest, _ = _store_blob(conn, turn_proto)
        _put_kv(conn, f"agentHost:turns:{turn_idx:012d}", turn_digest)
        _root_digest, latest = _store_blob(conn, root)
        _put_item(
            conn,
            f"agentHost:anchor:{turn_idx:012d}",
            _json_bytes({"rootBlobIdHex": latest}),
        )
        manifest = _session_manifest(str(meta["sessionId"]), int(meta["createdAtMs"]), latest)
        _put_item(conn, "agentHost:sessionManifest", _json_bytes(manifest))
        conn.commit()
    finally:
        conn.close()
    meta["updatedAtMs"] = ts_ms
    meta["latestRootBlobIdHex"] = latest
    _write_json(meta_path, meta)
    _bump_mtime(db_path)
    _bump_mtime(meta_path)
    return db_path


def _store_workspace() -> str:
    return f"/Users/demo/secret_{STORE_CANARY}/cli-proj"


def _store_uri() -> str:
    return "file://" + _store_workspace()


def _store_message_rows() -> list[dict]:
    c = STORE_CANARY
    return [
        {"id": "u0", "role": "user", "content": f"user {c}"},
        _assistant_msg("a1", "grok-4.7-low-fast", c),
        {"id": "u1", "role": "user", "content": f"user 2 {c}"},
        _assistant_msg("a2", "cursor-grok-4.6-high-fast", c),
    ]


def _blob_put(conn: sqlite3.Connection, data: bytes, blob_id: str | None = None) -> str:
    if blob_id is None:
        blob_id = _sha256(data).hex()
    conn.execute(
        "INSERT INTO blobs(id, data) VALUES(?, ?) "
        "ON CONFLICT(id) DO UPDATE SET data=excluded.data",
        (blob_id, data),
    )
    return blob_id


def _state_blob(
    refs: list[bytes],
    *,
    used_tokens: int,
    started_ms: int,
    pending_payload: bytes | None = None,
) -> bytes:
    return encode_state_proto(
        used_tokens=used_tokens,
        msg_refs=refs,
        workspace_uri=_store_uri(),
        started_ms=started_ms,
        pending_payload=pending_payload,
    )


def _meta_record(agent_id: str, latest: str, created_ms: int) -> str:
    payload = {
        "agentId": agent_id,
        "latestRootBlobId": latest,
        "createdAt": created_ms,
        "name": f"Chat {STORE_CANARY}",
        "blobEncryptionKey": f"key-{STORE_CANARY}",
    }
    return _json_bytes(payload).hex()


def build_store_db(
    chat_dir: Path,
    *,
    agent_id: str = "chat-fx-grok-0001",
    created_ms: int = 1796197000000,
) -> Path:
    chat_dir = Path(chat_dir)
    chat_dir.mkdir(parents=True, exist_ok=True)
    db_path = chat_dir / "store.db"
    if db_path.exists():
        db_path.unlink()
    rows = _store_message_rows()
    blobs = [_json_bytes(row) for row in rows]
    refs = [_sha256(blob) for blob in blobs]
    streaming = _state_blob(
        [],
        used_tokens=99999,
        started_ms=created_ms,
        pending_payload=STORE_CANARY.encode("utf-8"),
    )
    completed_1 = _state_blob(refs[:2], used_tokens=12000, started_ms=created_ms)
    completed_2 = _state_blob(refs, used_tokens=15000, started_ms=created_ms)
    conn = _connect(db_path)
    try:
        conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE blobs(id TEXT PRIMARY KEY, data BLOB)")
        for blob, ref in zip(blobs, refs):
            _blob_put(conn, blob, ref.hex())
        _blob_put(conn, streaming)
        _blob_put(conn, completed_1)
        latest = _blob_put(conn, completed_2)
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?)",
            ("0", _meta_record(agent_id, latest, created_ms)),
        )
        conn.commit()
    finally:
        conn.close()
    _write_json(
        chat_dir / "meta.json",
        {
            "createdAtMs": created_ms,
            "updatedAtMs": created_ms,
            "cwd": _store_workspace(),
        },
    )
    return db_path


def append_store_step(
    chat_dir: Path,
    *,
    model: str = "grok-4.7-medium",
    used_tokens: int = 18500,
) -> Path:
    chat_dir = Path(chat_dir)
    db_path = chat_dir / "store.db"
    meta_path = chat_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    created_ms = int(meta["createdAtMs"])
    rows = _store_message_rows()
    blobs = [_json_bytes(row) for row in rows]
    extra = _assistant_msg("a3", model, STORE_CANARY)
    extra_blob = _json_bytes(extra)
    refs = [_sha256(blob) for blob in blobs] + [_sha256(extra_blob)]
    state = _state_blob(refs, used_tokens=used_tokens, started_ms=created_ms)
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='0'").fetchone()
        if row is None:
            raise RuntimeError("missing store meta row 0")
        record = json.loads(bytes.fromhex(row[0]).decode("utf-8"))
        _blob_put(conn, extra_blob, refs[-1].hex())
        latest = _blob_put(conn, state)
        record["latestRootBlobId"] = latest
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("0", _json_bytes(record).hex()),
        )
        conn.commit()
    finally:
        conn.close()
    meta["updatedAtMs"] = created_ms + 60_000
    _write_json(meta_path, meta)
    _bump_mtime(db_path)
    _bump_mtime(meta_path)
    return db_path
