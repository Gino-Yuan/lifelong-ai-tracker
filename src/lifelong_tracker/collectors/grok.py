"""Grok collector (`session.sqlite` or `store.db`, SQLite).

Two on-disk layouts share one incremental contract:

* Format A — Grok Build / Agent Host (`session.sqlite`): `ItemTable` + `cursorDiskKV`.
* Format B — Cursor/Grok CLI (`store.db`): `meta` + `blobs`.

The database is opened only through `connect_readonly`. Conversation text, titles,
thinking, tool arguments, encryption keys, and full paths never leave SQLite or
the protobuf walker: SQL `json_extract` keeps assistant *id* and
`providerOptions.cursor.modelName`, and the protobuf reader whitelists token
counts, 32-byte message refs, a workspace basename, and a start timestamp.
Unlisted length-delimited fields are skipped by offset.

Usage is a running context total, not a per-message bill. Each assistant call
in a window is one estimated event (`message_id` `context_est:p<idx>` or
`context_est:b<ref16>`). The same key UPSERTs when the file grows.

Incremental state is the database signature plus a sibling `meta.json` (size and
mtime only). An unchanged signature is a fast skip: SQLite is not opened.
`head_hash` stores `ms:<high-water>` like the other SQLite collectors.
"""

from __future__ import annotations

import json
import os
import re
import stat
import struct
import urllib.parse
from contextlib import closing
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, ClassVar, NamedTuple

from lifelong_tracker.collectors.base import BaseCollector, FileScan
from lifelong_tracker.collectors.sqlite_source import (
    MARK_PREFIX,
    check_schema,
    connect_readonly,
    is_number,
    is_sqlite_file,
    ms_to_utc,
    signature,
    to_ms,
)
from lifelong_tracker.fsutil import inode_replaced
from lifelong_tracker.models import FileState, UsageEvent

_DB_NAMES = frozenset({"session.sqlite", "store.db"})

_TABLES_SQL = "SELECT name FROM sqlite_master WHERE type = 'table'"

_MANIFEST_SQL = """
SELECT CASE WHEN json_valid(CAST(value AS TEXT))
            THEN json_extract(CAST(value AS TEXT), '$.sessionId', '$.createdAtMs', '$.latestRootBlobIdHex')
       END
FROM ItemTable
WHERE key = 'agentHost:sessionManifest'
  AND json_valid(CAST(value AS TEXT))
"""

_TURNS_SQL = """
SELECT t.key, b.value
FROM cursorDiskKV t
JOIN cursorDiskKV b ON b.key = 'agentKv:blob:' || lower(hex(t.value))
WHERE t.key LIKE 'agentHost:turns:%'
ORDER BY t.key
"""

_PROMPTS_SQL = """
SELECT p.key,
       CASE WHEN substr(CAST(b.value AS TEXT), 1, 1) = '{'
                 AND json_valid(CAST(b.value AS TEXT))
            THEN json_extract(CAST(b.value AS TEXT), '$.id')
       END AS msg_id,
       CASE WHEN substr(CAST(b.value AS TEXT), 1, 1) = '{'
                 AND json_valid(CAST(b.value AS TEXT))
                 AND json_type(CAST(b.value AS TEXT), '$.content') = 'array'
            THEN (
                SELECT CASE WHEN je.type = 'object'
                            THEN json_extract(je.value, '$.providerOptions.cursor.modelName')
                       END
                FROM json_each(CAST(b.value AS TEXT), '$.content') AS je
                WHERE CASE WHEN je.type = 'object'
                           THEN json_extract(je.value, '$.providerOptions.cursor.modelName')
                      END IS NOT NULL
                LIMIT 1
            )
       END AS model_name
FROM cursorDiskKV p
JOIN cursorDiskKV b ON b.key = 'agentKv:blob:' || lower(hex(p.value))
WHERE p.key LIKE 'agentHost:prompt:%'
  AND CASE WHEN substr(CAST(b.value AS TEXT), 1, 1) = '{'
                AND json_valid(CAST(b.value AS TEXT))
           THEN json_extract(CAST(b.value AS TEXT), '$.role')
      END = 'assistant'
ORDER BY p.key
"""

_ANCHOR_SQL = """
SELECT CASE WHEN json_valid(CAST(value AS TEXT))
            THEN json_extract(CAST(value AS TEXT), '$.rootBlobIdHex')
       END
FROM ItemTable
WHERE key LIKE 'agentHost:anchor:%'
  AND json_valid(CAST(value AS TEXT))
"""

_BLOB_SQL = "SELECT value FROM cursorDiskKV WHERE key = ?"

_META_ROW_SQL = "SELECT value FROM meta WHERE key = '0'"

_STORE_PROMPTS_SQL = """
SELECT id,
       CASE WHEN substr(CAST(data AS TEXT), 1, 1) = '{'
                 AND json_valid(CAST(data AS TEXT))
            THEN json_extract(CAST(data AS TEXT), '$.id')
       END AS msg_id,
       CASE WHEN substr(CAST(data AS TEXT), 1, 1) = '{'
                 AND json_valid(CAST(data AS TEXT))
                 AND json_type(CAST(data AS TEXT), '$.content') = 'array'
            THEN (
                SELECT CASE WHEN je.type = 'object'
                            THEN json_extract(je.value, '$.providerOptions.cursor.modelName')
                       END
                FROM json_each(CAST(data AS TEXT), '$.content') AS je
                WHERE CASE WHEN je.type = 'object'
                           THEN json_extract(je.value, '$.providerOptions.cursor.modelName')
                      END IS NOT NULL
                LIMIT 1
            )
       END AS model_name
FROM blobs
WHERE CASE WHEN substr(CAST(data AS TEXT), 1, 1) = '{'
                AND json_valid(CAST(data AS TEXT))
           THEN json_extract(CAST(data AS TEXT), '$.role')
      END = 'assistant'
"""

_STORE_STATE_SQL = """
SELECT id, data
FROM blobs
WHERE CASE WHEN substr(CAST(data AS TEXT), 1, 1) = '{'
           THEN json_valid(CAST(data AS TEXT))
           ELSE 0
      END = 0
"""


class _ProtoState(NamedTuple):
    msg_refs: list[str]
    has_pending: bool
    used_tokens: int
    project_basename: str | None
    started_ms: int | None


def _decode_varint(buf: bytes | memoryview, pos: int) -> tuple[int, int]:
    """Decode one protobuf varint. Raises ValueError if truncated or overlong."""
    result = 0
    shift = 0
    n = len(buf)
    while shift < 64:
        if pos >= n:
            raise ValueError("truncated varint")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, pos
        shift += 7
    raise ValueError("varint too long")


def _iter_proto_fields(buf: bytes | memoryview):
    """Yield `(field_no, wire_type, value_or_bounds)` until the buffer ends.

    Wire type 0 yields the varint integer. Wire types 1, 2, and 5 yield
    `(start, end)` bounds into `buf` and do not copy the slice. Truncated or
    corrupt input stops the walk instead of raising.
    """
    pos = 0
    n = len(buf)
    while pos < n:
        try:
            tag, pos = _decode_varint(buf, pos)
        except (ValueError, IndexError):
            return
        field_no = tag >> 3
        wire = tag & 7
        if field_no <= 0:
            return
        try:
            if wire == 0:
                value, pos = _decode_varint(buf, pos)
                yielded: Any = value
            elif wire == 1:
                if pos + 8 > n:
                    return
                yielded = (pos, pos + 8)
                pos += 8
            elif wire == 2:
                length, pos = _decode_varint(buf, pos)
                if length < 0 or pos + length > n:
                    return
                yielded = (pos, pos + length)
                pos += length
            elif wire == 5:
                if pos + 4 > n:
                    return
                yielded = (pos, pos + 4)
                pos += 4
            else:
                return
        except (ValueError, IndexError):
            return
        yield field_no, wire, yielded


_EPHEMERAL_WT_RE = re.compile(r"-\d{8}(?:-\d{6})?$")
_HOME_PARENTS = frozenset({"users", "home"})


def _path_parts(text: str) -> tuple[str, ...]:
    """Normalize a POSIX/Windows path or file:// URI into clean path segments."""
    cleaned = text.strip()
    if cleaned.lower().startswith("file://"):
        cleaned = urllib.parse.urlsplit(cleaned).path
        cleaned = urllib.parse.unquote(cleaned)
        if len(cleaned) >= 3 and cleaned[0] == "/" and cleaned[2] == ":":
            cleaned = cleaned[1:]
    cleaned = cleaned.strip().rstrip("/\\")
    if not cleaned:
        return ()
    is_win = "\\" in cleaned or (len(cleaned) >= 2 and cleaned[1] == ":")
    pure = PureWindowsPath(cleaned) if is_win else PurePosixPath(cleaned)
    anchor = pure.anchor
    return tuple(p for p in pure.parts if p and p != anchor and p not in ("/", "\\"))


def _project_from_path(value: Any) -> str | None:
    """Derive a clean project name from a workspace path or file:// URI.

    Never retains full paths, never leaks OS usernames from bare home folders,
    maps known agent worktree layouts back to their repository name, and drops
    hidden tool-internal or ephemeral timestamped worktree directories so the
    collector falls back to its default project.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    parts = _path_parts(value)
    if not parts:
        return None
    lower = tuple(p.lower() for p in parts)

    if len(parts) <= 2 and lower[0] in _HOME_PARENTS:
        return None
    if len(parts) == 1 and parts[0] in ("~", "."):
        return None

    for i, seg in enumerate(lower):
        if seg == "worktrees" and i >= 1:
            parent = lower[i - 1]
            if parent == ".cursor" and i + 2 < len(parts):
                candidate = parts[i + 1].strip()
                return candidate if candidate and not candidate.startswith(".") else None
            if parent in (".claude", ".git") and i >= 2:
                repo_parts = parts[: i - 1]
                if len(repo_parts) <= 2 and repo_parts[0].lower() in _HOME_PARENTS:
                    return None
                if any(s.startswith(".") for s in repo_parts):
                    return None
                repo_leaf = repo_parts[-1].strip()
                return repo_leaf or None

    if any(seg.startswith(".") for seg in parts):
        return None
    if len(parts) >= 2 and lower[-2] == "worktrees" and _EPHEMERAL_WT_RE.search(parts[-1]):
        return None

    leaf = parts[-1].strip()
    return leaf or None


def _uri_basename(value: str) -> str | None:
    """Project name from a workspace URI. The full path is not retained."""
    return _project_from_path(value)


def _used_from_token_details(view: memoryview) -> int | None:
    """Field 1 varint, else field 3 (snapshot) field 1 varint."""
    direct: int | None = None
    fallback: int | None = None
    for field_no, wire, val in _iter_proto_fields(view):
        if field_no == 1 and wire == 0 and direct is None:
            direct = int(val)
        elif field_no == 3 and wire == 2 and fallback is None:
            start, end = val
            for nested_no, nested_wire, nested_val in _iter_proto_fields(view[start:end]):
                if nested_no == 1 and nested_wire == 0:
                    fallback = int(nested_val)
                    break
    if direct is not None:
        return direct
    return fallback


def _parse_state_proto(buf: bytes | memoryview) -> _ProtoState:
    """Whitelist fields 1, 4, 5, 9, and 26 of a conversation-state message."""
    msg_refs: list[str] = []
    has_pending = False
    used_tokens = 0
    saw_used = False
    project: str | None = None
    started: int | None = None
    try:
        view = buf if isinstance(buf, memoryview) else memoryview(buf)
    except TypeError:
        return _ProtoState(msg_refs, False, 0, None, None)
    for field_no, wire, val in _iter_proto_fields(view):
        if field_no == 1 and wire == 2:
            start, end = val
            if end - start == 32:
                msg_refs.append(view[start:end].hex())
        elif field_no == 4:
            has_pending = True
        elif field_no == 5 and wire == 2:
            start, end = val
            parsed = _used_from_token_details(view[start:end])
            if parsed is not None:
                used_tokens = parsed
                saw_used = True
        elif field_no == 9 and wire == 2 and project is None:
            start, end = val
            try:
                text = bytes(view[start:end]).decode("utf-8")
            except UnicodeDecodeError:
                continue
            project = _uri_basename(text)
        elif field_no == 26 and wire == 0 and started is None:
            started = to_ms(val)
    if not saw_used:
        used_tokens = 0
    if used_tokens < 0:
        used_tokens = 0
    return _ProtoState(msg_refs, has_pending, used_tokens, project, started)


def _parse_turn_ts(buf: bytes | memoryview) -> int | None:
    """`ConversationTurnStructure` field 1 → field 17 run → field 3 or 4."""
    try:
        view = buf if isinstance(buf, memoryview) else memoryview(buf)
    except TypeError:
        return None
    for field_no, wire, val in _iter_proto_fields(view):
        if field_no != 1 or wire != 2:
            continue
        start, end = val
        agent = view[start:end]
        for run_no, run_wire, run_val in _iter_proto_fields(agent):
            if run_no != 17 or run_wire != 2:
                continue
            run_start, run_end = run_val
            started: int | None = None
            ended: int | None = None
            for stamp_no, stamp_wire, stamp_val in _iter_proto_fields(agent[run_start:run_end]):
                if stamp_wire != 0:
                    continue
                if stamp_no == 3 and started is None:
                    started = to_ms(stamp_val)
                elif stamp_no == 4 and ended is None:
                    ended = to_ms(stamp_val)
            found = started or ended
            if found is not None:
                return found
    return None


def _grok_signature(path: Path) -> tuple[int, int, int]:
    """Database + WAL signature, plus a regular sibling `meta.json` if present."""
    inode, size, mtime = signature(path)
    meta = path.with_name("meta.json")
    try:
        meta_stat = meta.lstat()
    except OSError:
        return inode, size, mtime
    if not stat.S_ISREG(meta_stat.st_mode):
        return inode, size, mtime
    return inode, size + meta_stat.st_size, max(mtime, meta_stat.st_mtime_ns)


def _as_view(value: Any) -> memoryview | None:
    if isinstance(value, memoryview):
        return value
    if isinstance(value, bytes):
        return memoryview(value)
    if isinstance(value, str):
        try:
            return memoryview(value.encode("latin-1"))
        except UnicodeEncodeError:
            return None
    return None


def _nonempty(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _norm_id(value: Any) -> str | None:
    if isinstance(value, str):
        text = value.strip().lower()
        return text or None
    if isinstance(value, (bytes, memoryview)):
        return bytes(value).hex()
    return None


def _suffix_index(key: Any) -> int | None:
    if not isinstance(key, str):
        return None
    tail = key.rsplit(":", 1)[-1]
    if not tail.isdigit():
        return None
    try:
        return int(tail)
    except ValueError:
        return None


def _pair_end(value: Any) -> int | None:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    if not is_number(value[0]) or not is_number(value[1]):
        return None
    try:
        return int(value[1])
    except (OverflowError, ValueError):
        return None


def _model_name(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return "unknown"


def _estimate(start_u: int, used: int, index: int, count: int) -> int:
    estimated = round(start_u + (used - start_u) * (index / count))
    if not isinstance(estimated, int):
        estimated = int(estimated)
    return estimated if estimated > 0 else 0


def _lookup_turn_ts(
    turns_end: int, turn_ts: dict[int, int], fallback: int | None
) -> int | None:
    if turns_end > 0 and turn_ts:
        target = turns_end - 1
        found = turn_ts.get(target)
        if found is not None:
            return found
        lower = [idx for idx in turn_ts if idx <= target]
        if lower:
            return turn_ts[max(lower)]
    return fallback


def _read_json_object(path: Path) -> tuple[dict[str, Any] | None, bool]:
    """Read a regular, non-symlink JSON object. `(None, True)` means corrupt."""
    if path.is_symlink() or not path.is_file():
        return None, False
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None, True
    try:
        data = json.loads(text)
    except ValueError:
        return None, True
    if not isinstance(data, dict):
        return None, True
    return data, False


def _session_meta(path: Path) -> tuple[dict[str, Any], bool]:
    """Allowlist from a sibling `meta.json` next to `session.sqlite`."""
    data, bad = _read_json_object(path.with_name("meta.json"))
    if data is None:
        return {}, bad
    paths = data.get("workspacePaths")
    first = paths[0] if isinstance(paths, list) and paths else None
    allowed = {
        "sessionId": data.get("sessionId"),
        "createdAtMs": data.get("createdAtMs"),
        "latestRootBlobIdHex": data.get("latestRootBlobIdHex"),
        "workspace": _project_from_path(first),
    }
    return allowed, bad


def _store_meta_json(path: Path) -> tuple[dict[str, Any], bool]:
    """Allowlist from a sibling `meta.json` next to `store.db`."""
    data, bad = _read_json_object(path.with_name("meta.json"))
    if data is None:
        return {}, bad
    allowed = {
        "createdAtMs": data.get("createdAtMs"),
        "workspace": _project_from_path(data.get("cwd")),
    }
    return allowed, bad


def _hex_json_allowlist(value: Any) -> tuple[dict[str, Any] | None, bool]:
    """Hex-decode a UTF-8 JSON object and copy agentId / latestRootBlobId / createdAt."""
    if isinstance(value, str):
        text = value.strip()
    elif isinstance(value, (bytes, memoryview)):
        try:
            text = bytes(value).decode("utf-8").strip()
        except UnicodeDecodeError:
            return None, True
    else:
        return None, True
    try:
        decoded = bytes.fromhex(text).decode("utf-8")
        obj = json.loads(decoded)
    except (ValueError, UnicodeDecodeError):
        return None, True
    if not isinstance(obj, dict):
        return None, True
    allowed: dict[str, Any] = {}
    if "agentId" in obj:
        allowed["agentId"] = obj["agentId"]
    if "latestRootBlobId" in obj:
        allowed["latestRootBlobId"] = obj["latestRootBlobId"]
    if "createdAt" in obj:
        allowed["createdAt"] = obj["createdAt"]
    return allowed, False


def _parse_framed_root(blob: memoryview) -> tuple[_ProtoState, int, int] | None:
    """Length-prefixed JSON header (`turns`, `body`) plus a state protobuf."""
    if len(blob) < 4:
        return None
    (json_len,) = struct.unpack("<I", blob[:4])
    if json_len > len(blob) - 4:
        return None
    try:
        header = json.loads(bytes(blob[4:4 + json_len]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(header, dict):
        return None
    turns_end = _pair_end(header.get("turns"))
    body_end = _pair_end(header.get("body"))
    if turns_end is None or body_end is None:
        return None
    state = _parse_state_proto(blob[4 + json_len:])
    return state, turns_end, body_end


def _table_names(conn: Any) -> set[str]:
    names: set[str] = set()
    for (name,) in conn.execute(_TABLES_SQL):
        if isinstance(name, str):
            names.add(name)
    return names


class GrokCollector(BaseCollector):
    tool = "grok"
    display_name = "Grok"
    accepts_file = True
    default_project: ClassVar[str] = "grok"

    def discover(self, source: Path) -> list[Path]:
        src = Path(source)
        if src.is_symlink():
            return []
        if src.is_file():
            if not is_sqlite_file(src):
                raise ValueError(f"not an SQLite database: {src.name}")
            return [src]
        if not src.is_dir():
            return []
        found: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
            dirnames[:] = [
                name
                for name in dirnames
                if not os.path.islink(os.path.join(dirpath, name))
            ]
            for name in filenames:
                if name not in _DB_NAMES:
                    continue
                full = os.path.join(dirpath, name)
                if os.path.islink(full):
                    continue
                try:
                    info = os.lstat(full)
                except OSError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                candidate = Path(full)
                if is_sqlite_file(candidate):
                    found.append(candidate)
        found.sort()
        return found

    def read_incremental(self, path: Path, checkpoint: FileState | None) -> FileScan:
        inode, size, mtime = _grok_signature(path)
        prev_lines = 0
        prev_resets = 0
        reset: str | None = None
        if checkpoint is not None:
            prev_lines = checkpoint.lines_read
            prev_resets = checkpoint.resets
            if (
                not inode_replaced(checkpoint.inode, inode)
                and (size, mtime) == (checkpoint.size, checkpoint.mtime_ns)
            ):
                return FileScan(path=path, state=checkpoint, unchanged=True)
            if inode_replaced(checkpoint.inode, inode):
                reset = "replaced"

        wal_path = path.with_name(path.name + "-wal")
        had_wal = wal_path.exists()
        with closing(connect_readonly(path)) as conn:
            tables = _table_names(conn)
            if "ItemTable" in tables and "cursorDiskKV" in tables:
                check_schema(conn, path, "ItemTable", frozenset({"key", "value"}), "a Grok session")
                check_schema(conn, path, "cursorDiskKV", frozenset({"key", "value"}), "a Grok session")
                events, rows_scanned, bad, high_ms = self._read_session(conn, path)
            elif "meta" in tables and "blobs" in tables:
                check_schema(conn, path, "meta", frozenset({"key", "value"}), "a Cursor/Grok chat")
                check_schema(conn, path, "blobs", frozenset({"id", "data"}), "a Cursor/Grok chat")
                events, rows_scanned, bad, high_ms = self._read_store(conn, path)
            else:
                raise ValueError(
                    f"{path.name}: expected Grok/Cursor session tables "
                    "(ItemTable+cursorDiskKV or meta+blobs)"
                )
        # Opening a cleanly-checkpointed WAL database with ?mode=ro can materialize an
        # empty 0-byte -wal sidecar; fold its mtime in so the next sync fast-skips.
        if not had_wal:
            try:
                wst = wal_path.stat()
            except OSError:
                pass
            else:
                if wst.st_size == 0:
                    mtime = max(mtime, wst.st_mtime_ns)

        state = FileState(
            inode=inode,
            size=size,
            mtime_ns=mtime,
            offset=0,
            head_hash=f"{MARK_PREFIX}{high_ms}",
            lines_read=(0 if reset else prev_lines) + rows_scanned,
            resets=prev_resets + (1 if reset else 0),
        )
        return FileScan(
            path=path,
            state=state,
            events=events,
            reset_reason=reset,
            lines_read=rows_scanned,
            bad_lines=bad,
        )

    def _read_session(
        self, conn: Any, path: Path
    ) -> tuple[list[UsageEvent], int, int, int]:
        rows_scanned = 0
        bad = 0
        meta, meta_bad = _session_meta(path)
        if meta_bad:
            bad += 1

        manifest_sid = manifest_created = manifest_root = None
        manifest_row = conn.execute(_MANIFEST_SQL).fetchone()
        if manifest_row is not None:
            rows_scanned += 1
            raw = manifest_row[0]
            if isinstance(raw, str):
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    bad += 1
                    parsed = None
                if isinstance(parsed, list):
                    if len(parsed) > 0:
                        manifest_sid = parsed[0]
                    if len(parsed) > 1:
                        manifest_created = parsed[1]
                    if len(parsed) > 2:
                        manifest_root = parsed[2]
                elif parsed is not None:
                    bad += 1

        session_id = (
            _nonempty(manifest_sid)
            or _nonempty(meta.get("sessionId"))
            or _nonempty(path.parent.name)
        )
        if not session_id:
            raise ValueError(f"{path.name}: session id missing")

        turn_ts: dict[int, int] = {}
        for key, blob in conn.execute(_TURNS_SQL):
            rows_scanned += 1
            index = _suffix_index(key)
            view = _as_view(blob)
            if index is None or view is None:
                bad += 1
                continue
            stamp = _parse_turn_ts(view)
            if stamp is not None:
                turn_ts[index] = stamp

        calls: list[tuple[int, Any]] = []
        for key, _msg_id, model_name in conn.execute(_PROMPTS_SQL):
            rows_scanned += 1
            index = _suffix_index(key)
            if index is None:
                bad += 1
                continue
            calls.append((index, model_name))
        calls.sort(key=lambda item: item[0])

        roots: list[str] = []
        seen: set[str] = set()

        def add_root(value: Any) -> None:
            ident = _norm_id(value)
            if ident is None or ident in seen:
                return
            seen.add(ident)
            roots.append(ident)

        for (root_hex,) in conn.execute(_ANCHOR_SQL):
            rows_scanned += 1
            add_root(root_hex)
        add_root(manifest_root)
        add_root(meta.get("latestRootBlobIdHex"))

        snapshots: dict[tuple[int, int], int] = {}
        proto_ws: str | None = None
        proto_started: int | None = None
        for root_hex in roots:
            row = conn.execute(_BLOB_SQL, (f"agentKv:blob:{root_hex}",)).fetchone()
            rows_scanned += 1
            if row is None or row[0] is None:
                continue
            view = _as_view(row[0])
            if view is None:
                bad += 1
                continue
            framed = _parse_framed_root(view)
            if framed is None:
                bad += 1
                continue
            state, turns_end, body_end = framed
            if proto_ws is None and state.project_basename:
                proto_ws = state.project_basename
            if proto_started is None and state.started_ms is not None:
                proto_started = state.started_ms
            if state.used_tokens <= 0:
                continue
            key = (turns_end, body_end)
            previous = snapshots.get(key)
            if previous is None or state.used_tokens > previous:
                snapshots[key] = state.used_tokens

        project_name = meta.get("workspace") or proto_ws or self.default_project
        fallback_ts = proto_started or to_ms(manifest_created) or to_ms(meta.get("createdAtMs"))
        events: list[UsageEvent] = []
        high_ms = 0

        def emit(ts_ms: int, prompt_idx: int, model: Any, tokens: int) -> None:
            nonlocal high_ms
            count = tokens if isinstance(tokens, int) and tokens > 0 else 0
            if count <= 0:
                return
            if ts_ms > high_ms:
                high_ms = ts_ms
            events.append(
                UsageEvent(
                    timestamp=ms_to_utc(ts_ms),
                    tool=self.tool,
                    model=_model_name(model),
                    project_name=project_name,
                    session_id=session_id,
                    request_id=session_id,
                    message_id=f"context_est:p{prompt_idx}",
                    input_tokens=count,
                )
            )

        prev_body_end = 0
        prev_used = 0
        last_ts: int | None = None
        for turns_end, body_end in sorted(snapshots):
            used = snapshots[(turns_end, body_end)]
            span = [
                (prompt_idx, model)
                for prompt_idx, model in calls
                if prev_body_end <= prompt_idx < body_end
            ]
            stamp = _lookup_turn_ts(turns_end, turn_ts, fallback_ts)
            if stamp is not None:
                last_ts = stamp
            if span:
                if stamp is None:
                    bad += 1
                else:
                    count = len(span)
                    start_u = prev_used if 0 < prev_used <= used else used
                    for offset, (prompt_idx, model) in enumerate(span, 1):
                        try:
                            estimated = _estimate(start_u, used, offset, count)
                        except (OverflowError, ValueError):
                            bad += 1
                            continue
                        emit(stamp, prompt_idx, model, estimated)
            prev_body_end = max(prev_body_end, body_end)
            prev_used = used

        trailing = [
            (prompt_idx, model)
            for prompt_idx, model in calls
            if prompt_idx >= prev_body_end
        ]
        if trailing and prev_used > 0:
            stamp = last_ts if last_ts is not None else fallback_ts
            if stamp is None:
                bad += 1
            else:
                for prompt_idx, model in trailing:
                    emit(stamp, prompt_idx, model, prev_used)

        return events, rows_scanned, bad, high_ms

    def _read_store(
        self, conn: Any, path: Path
    ) -> tuple[list[UsageEvent], int, int, int]:
        rows_scanned = 0
        bad = 0
        meta_json, meta_bad = _store_meta_json(path)
        if meta_bad:
            bad += 1

        agent_id = None
        latest_root = None
        created_at = None
        meta_row = conn.execute(_META_ROW_SQL).fetchone()
        if meta_row is not None:
            rows_scanned += 1
            allowed, failed = _hex_json_allowlist(meta_row[0])
            if failed or allowed is None:
                bad += 1
            elif allowed:
                agent_id = allowed.get("agentId")
                latest_root = allowed.get("latestRootBlobId")
                created_at = allowed.get("createdAt")

        session_id = _nonempty(agent_id) or _nonempty(path.parent.name)
        if not session_id:
            raise ValueError(f"{path.name}: session id missing")

        assistants: dict[str, Any] = {}
        for blob_id, _msg_id, model_name in conn.execute(_STORE_PROMPTS_SQL):
            rows_scanned += 1
            ident = _norm_id(blob_id)
            if ident is None:
                bad += 1
                continue
            assistants[ident] = model_name

        by_id: dict[str, _ProtoState] = {}
        candidates: list[_ProtoState] = []
        for blob_id, data in conn.execute(_STORE_STATE_SQL):
            rows_scanned += 1
            view = _as_view(data)
            if view is None:
                bad += 1
                continue
            state = _parse_state_proto(view)
            ident = _norm_id(blob_id)
            if ident is not None:
                by_id[ident] = state
            if state.used_tokens > 0 and state.msg_refs:
                candidates.append(state)

        clean = [state for state in candidates if not state.has_pending]
        if clean:
            pool = clean
        else:
            root_key = _norm_id(latest_root)
            root = by_id.get(root_key) if root_key is not None else None
            pool = [root] if root is not None and root.used_tokens > 0 and root.msg_refs else []

        best: dict[int, _ProtoState] = {}
        for state in pool:
            length = len(state.msg_refs)
            current = best.get(length)
            if current is None or state.used_tokens > current.used_tokens:
                best[length] = state
        ordered = [best[length] for length in sorted(best)]

        proto_ws: str | None = None
        proto_started: int | None = None
        for state in [*ordered, *candidates]:
            if proto_ws is None and state.project_basename:
                proto_ws = state.project_basename
            if proto_started is None and state.started_ms is not None:
                proto_started = state.started_ms
            if proto_ws is not None and proto_started is not None:
                break

        project_name = meta_json.get("workspace") or proto_ws or self.default_project
        ts_ms = proto_started or to_ms(created_at) or to_ms(meta_json.get("createdAtMs"))
        events: list[UsageEvent] = []
        high_ms = 0
        if ts_ms is None:
            emitted_probe: set[str] = set()
            for state in ordered:
                for ref in state.msg_refs:
                    if ref in assistants and ref not in emitted_probe:
                        emitted_probe.add(ref)
            if emitted_probe:
                bad += 1
            return events, rows_scanned, bad, high_ms

        emitted: set[str] = set()
        prev_used = 0
        for state in ordered:
            used = state.used_tokens
            fresh = [
                ref
                for ref in state.msg_refs
                if ref in assistants and ref not in emitted
            ]
            count = len(fresh)
            if count > 0:
                start_u = prev_used if 0 < prev_used <= used else used
                for offset, ref in enumerate(fresh, 1):
                    try:
                        estimated = _estimate(start_u, used, offset, count)
                    except (OverflowError, ValueError):
                        bad += 1
                        continue
                    if estimated <= 0:
                        continue
                    if ts_ms > high_ms:
                        high_ms = ts_ms
                    events.append(
                        UsageEvent(
                            timestamp=ms_to_utc(ts_ms),
                            tool=self.tool,
                            model=_model_name(assistants.get(ref)),
                            project_name=project_name,
                            session_id=session_id,
                            request_id=session_id,
                            message_id=f"context_est:b{ref[:16]}",
                            input_tokens=estimated,
                        )
                    )
                    emitted.add(ref)
            prev_used = used

        return events, rows_scanned, bad, high_ms
