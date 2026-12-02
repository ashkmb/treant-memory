"""The owner ``redact`` command: remove one exact value from every stored text of a namespace.

The pure helpers replace in text, JSON documents and text arrays. ``run`` applies them to every
listed column of one namespace in one admin transaction. The value is only ever a bound
parameter; it never reaches an exception, a log line or the audit row.
"""

import json
import uuid
from dataclasses import dataclass
from typing import Any

from psycopg import sql
from psycopg.types.json import Jsonb

from treant import jobs, names, owner
from treant.db import Database
from treant.errors import Conflict, InvalidInput, NotFound

REPLACEMENT = "[removed]"
MIN_LEN = 8


def json_needle(needle: str) -> str:
    """The needle as it appears inside a JSON string literal."""
    return json.dumps(needle, ensure_ascii=False)[1:-1]


def replace_text(text: str, needle: str) -> tuple[str, int]:
    count = text.count(needle)
    if not count:
        return text, 0
    return text.replace(needle, REPLACEMENT), count


def replace_json(value: Any, needle: str) -> tuple[Any, int]:
    """Replace in string values at any depth; keys are untouched."""
    if isinstance(value, str):
        return replace_text(value, needle)
    if isinstance(value, list):
        out, total, changed = [], 0, False
        for item in value:
            new, n = replace_json(item, needle)
            out.append(new)
            total += n
            changed = changed or n > 0
        return (out, total) if changed else (value, 0)
    if isinstance(value, dict):
        out, total, changed = {}, 0, False
        for key, item in value.items():
            new, n = replace_json(item, needle)
            out[key] = new
            total += n
            changed = changed or n > 0
        return (out, total) if changed else (value, 0)
    return value, 0


def json_keys_hold(value: Any, needle: str) -> bool:
    """``needle`` appears in an object key at any depth (``replace_json`` leaves keys alone)."""
    if isinstance(value, dict):
        return any(needle in k or json_keys_hold(v, needle) for k, v in value.items())
    if isinstance(value, list):
        return any(json_keys_hold(v, needle) for v in value)
    return False


def replace_array(items: list[str], needle: str) -> tuple[list[str], int]:
    out, total = [], 0
    for item in items:
        new, n = replace_text(item, needle)
        out.append(new)
        total += n
    return (out, total) if total else (items, 0)


def replace_aliases(items: list[str], needle: str) -> tuple[list[str], int]:
    """``replace_array`` for node aliases: an alias that would be only ``[removed]`` is dropped.
    Every workspace's names and aliases join the gate's deny list, where a bare ``[removed]``
    would block every general candidate that mentions it. The count is still occurrences."""
    out, total = replace_array(items, needle)
    if not total:
        return items, 0
    return [item for item in out if item != REPLACEMENT], total


@dataclass(frozen=True)
class _Column:
    schema: str | None  # None: the namespace's own schema
    table: str
    column: str
    kind: str  # "text", "json" or "array"
    keys: tuple[str, ...] = ("id",)
    item_kind: str | None = None  # embeddings item kind whose vector goes with a change
    by_workspace: bool = False  # control rows: only the namespace's (workspace runs only)
    optional: bool = False  # the table may not exist in older schemas


_WORKSPACE_COLUMNS = (
    _Column(None, "revisions", "sections", "json"),
    _Column(None, "journal_entries", "text", "text", item_kind="journal"),
    _Column(None, "facts", "text", "text", item_kind="fact"),
    # The general concept an unattached fact waits for; not embedded, so no vector goes.
    _Column(None, "facts", "wait_concept", "text"),
    _Column(None, "nodes", "name", "text", item_kind="node"),
    _Column(None, "nodes", "aliases", "array", item_kind="node"),
    _Column(None, "versions", "data", "json", keys=("item_kind", "item_id", "version")),
    _Column(None, "generations", "output", "json", keys=("revision_id",)),
    _Column(None, "stale_flags", "missing", "json", optional=True),
    _Column("control", "general_queue", "item", "json", by_workspace=True),
    _Column("control", "mistakes", "text", "text", by_workspace=True),
    _Column("control", "jobs", "payload", "json", by_workspace=True),
)

_GENERAL_COLUMNS = (
    _Column(None, "facts", "text", "text", item_kind="fact"),
    _Column(None, "nodes", "name", "text", item_kind="node"),
    _Column(None, "nodes", "aliases", "array", item_kind="node"),
    _Column(None, "versions", "data", "json", keys=("item_kind", "item_id", "version")),
    _Column("control", "general_queue", "item", "json"),  # every workspace's queue rows
)

_REPLACE = {"text": replace_text, "json": replace_json, "array": replace_array}


class _DryRun(Exception):
    """Raised inside the transaction to roll a dry run back."""


def _schema_of(ns: str) -> str:
    if ns == "general":
        return ns
    try:
        return names.ws_schema(ns)
    except ValueError:
        raise NotFound("namespace not found") from None


def _prefilter(col: _Column) -> sql.Composable:
    ident = sql.Identifier(col.column)
    if col.kind == "json":
        return sql.SQL("position(%(json)s in {}::text) > 0").format(ident)
    if col.kind == "array":
        return sql.SQL(
            "EXISTS (SELECT 1 FROM unnest({}) e WHERE position(%(text)s in e) > 0)"
        ).format(ident)
    return sql.SQL("position(%(text)s in {}) > 0").format(ident)


def _free_name(conn: Any, table: sql.Composable, node_id: Any, node_type: str, name: str) -> str:
    """``name``, or ``[removed]-<id>`` when another node of the same type already has it (names
    are matched case-insensitively, as lookups do; earlier renames of this run are visible).
    A name that would be only ``[removed]`` always gets the id form: node names join the
    gate's deny list, where a bare ``[removed]`` would block every candidate mentioning it."""
    if name == REPLACEMENT:
        return f"{REPLACEMENT}-{str(node_id)[:8]}"
    taken = conn.execute(
        sql.SQL(
            "SELECT 1 FROM {} WHERE type = %s AND lower(name) = lower(%s) AND id <> %s LIMIT 1"
        ).format(table),
        (node_type, name, node_id),
    ).fetchone()
    return f"{REPLACEMENT}-{str(node_id)[:8]}" if taken else name


def _redact_column(
    conn: Any, schema: str, col: _Column, ns: str, needle: str
) -> tuple[int, list[Any], int]:
    """Replace in one column; returns the occurrence count, the keys of changed rows and the
    number of rows that still hold the value in a JSON object key (left in place)."""
    table = sql.Identifier(schema, col.table)
    keys = [sql.Identifier(k) for k in col.keys]
    rename_nodes = col.table == "nodes" and col.column == "name"
    is_aliases = (col.table, col.column) == ("nodes", "aliases")
    replace = replace_aliases if is_aliases else _REPLACE[col.kind]
    select = [*keys, sql.Identifier(col.column)]
    if rename_nodes:
        select.append(sql.Identifier("type"))
    where = _prefilter(col)
    if col.by_workspace:
        where = sql.SQL("{} AND workspace = %(ws)s").format(where)
    query = sql.SQL("SELECT {} FROM {} WHERE {} ORDER BY {} FOR UPDATE").format(
        sql.SQL(", ").join(select), table, where, sql.SQL(", ").join(keys)
    )
    rows = conn.execute(query, {"text": needle, "json": json_needle(needle), "ws": ns}).fetchall()
    update = sql.SQL("UPDATE {} SET {} = %s WHERE ({}) = ({})").format(
        table,
        sql.Identifier(col.column),
        sql.SQL(", ").join(keys),
        sql.SQL(", ").join(sql.Placeholder() for _ in keys),
    )
    total, changed, in_keys = 0, [], 0
    nkeys = len(col.keys)
    for row in rows:
        key, value = row[:nkeys], row[nkeys]
        new, n = replace(value, needle)
        if col.kind == "json" and json_keys_hold(value, needle):
            in_keys += 1
        if not n:
            continue  # the prefilter matched outside a string value (a JSON key, say)
        if rename_nodes:
            new = _free_name(conn, table, key[0], row[nkeys + 1], new)
        conn.execute(update, (Jsonb(new) if col.kind == "json" else new, *key))
        total += n
        changed.append(key[0])
    return total, changed, in_keys


def _table_exists(conn: Any, schema: str, table: str) -> bool:
    qualified = sql.Identifier(schema, table).as_string(conn)
    return conn.execute("SELECT to_regclass(%s)", (qualified,)).fetchone()[0] is not None


def _lock_jobs(conn: Any, ns: str) -> bool:
    """Lock the namespace's queued and running jobs (for ``general``, every such job) until
    commit, so ``jobs.claim`` (``FOR UPDATE SKIP LOCKED``) passes them over meanwhile. True when
    one of them is running under a live lease; a lease that expired (a worker stopped mid-job)
    does not count: that job waits, locked, like a queued one."""
    query = (
        "SELECT status = 'running' AND coalesce(lease_until > now(), false) FROM control.jobs "
        "WHERE status IN ('queued', 'running')"
    )
    params: tuple = ()
    if ns != "general":
        query += " AND workspace = %s"
        params = (ns,)
    rows = conn.execute(query + " ORDER BY id FOR UPDATE", params).fetchall()
    return any(live for (live,) in rows)


def run(
    db: Database,
    actor: str,
    ns: str,
    needle: str,
    dry_run: bool,
    in_keys: dict[str, int] | None = None,
) -> dict[str, int]:
    """Replace every occurrence of ``needle`` in namespace ``ns`` with ``[removed]``.

    Returns ``{"<schema>.<table>.<column>": occurrences}`` for non-zero columns. Changed facts,
    nodes and journal entries lose their vector; in a workspace an embed job is queued so the
    worker's sweep re-embeds them (``general`` is left to ``worker.embed_general``). A changed
    fact's version goes up by one with no snapshot, so an embed of the old text in flight
    stores nothing. A dry run does the same work and rolls it back, with no audit row.

    Object keys of JSON documents are never changed. When ``in_keys`` is given, it receives
    ``{"<schema>.<table>.<column>": rows}`` for rows that still hold the value in a key.

    A job running under a live lease refuses the run (``Conflict``); the namespace's queued and
    running jobs are locked first, so no worker claims one until commit. ``worker.embed_general``
    is not a job and is not covered: stop the worker before a run, dry or real.
    """
    if not isinstance(needle, str) or len(needle) < MIN_LEN:
        raise InvalidInput("value too short")
    schema = _schema_of(ns)
    columns = _GENERAL_COLUMNS if ns == "general" else _WORKSPACE_COLUMNS
    counts: dict[str, int] = {}
    try:
        with db.admin_tx() as conn:
            if ns != "general":
                registered = conn.execute(
                    "SELECT 1 FROM control.workspaces WHERE name = %s", (ns,)
                ).fetchone()
                if registered is None:
                    raise NotFound("namespace not found")
            if _lock_jobs(conn, ns):
                raise Conflict("jobs running")
            changed: dict[str, set[Any]] = {}
            for col in columns:
                col_schema = col.schema or schema
                if col.optional and not _table_exists(conn, col_schema, col.table):
                    continue
                n, keys, key_rows = _redact_column(conn, col_schema, col, ns, needle)
                name = f"{col_schema}.{col.table}.{col.column}"
                if n:
                    counts[name] = n
                if key_rows and in_keys is not None:
                    in_keys[name] = key_rows
                if col.item_kind and keys:
                    changed.setdefault(col.item_kind, set()).update(keys)
            for item_kind, ids in sorted(changed.items()):
                conn.execute(
                    sql.SQL("DELETE FROM {} WHERE item_kind = %s AND item_id = ANY(%s)").format(
                        sql.Identifier(schema, "embeddings")
                    ),
                    (item_kind, sorted(ids, key=str)),
                )
            if changed.get("fact"):
                conn.execute(
                    sql.SQL("UPDATE {} SET version = version + 1 WHERE id = ANY(%s)").format(
                        sql.Identifier(schema, "facts")
                    ),
                    (sorted(changed["fact"], key=str),),
                )
            if dry_run:
                raise _DryRun
            if changed and ns != "general":  # general: worker.embed_general re-embeds
                jobs.enqueue(conn, ns, "embed", f"redact:{uuid.uuid4()}", {"revision_id": None})
            owner.audit(
                conn, actor, "redact", {"namespace": ns, "counts": counts, "dry_run": False}
            )
    except _DryRun:
        pass
    return counts


_VECTOR_TABLES = ("facts", "nodes", "journal_entries")


def changed_tables(counts: dict[str, int]) -> list[str]:
    """The ``<schema>.<table>`` names behind ``counts``, sorted and unique (for VACUUM), plus
    ``<schema>.embeddings`` where a changed fact, node or journal entry lost its vector."""
    tables = set()
    for key in counts:
        schema, table, _column = key.split(".")
        tables.add(f"{schema}.{table}")
        if schema != "control" and table in _VECTOR_TABLES:
            tables.add(f"{schema}.embeddings")
    return sorted(tables)
