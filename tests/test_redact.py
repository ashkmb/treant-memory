"""``redact.run``: remove one exact value from every stored text of one namespace."""

import json
import uuid

import pytest
from db_helpers import DAY1, _journal, _revision
from fakes import FakeEmbedder
from psycopg import sql
from psycopg.types.json import Jsonb

from treant import graph, jobs, migrate, names, redact, worker
from treant.errors import Conflict, InvalidInput, NotFound
from treant.redact import REPLACEMENT, changed_tables, json_needle, run


def _value() -> str:
    return "zz-fake-redact-" + uuid.uuid4().hex[:8]


def _tricky() -> str:
    """A value with a quote, a backslash and a newline, so jsonb escapes it."""
    return f'zz-fake-redact-{uuid.uuid4().hex[:8]}"q\\z\nend'


@pytest.fixture
def ws(db, admin_dsn, prefix):
    """A fresh workspace on the shared database that no other test writes to."""
    name = "sr" + uuid.uuid4().hex[:8]
    migrate.create_workspace(admin_dsn, prefix, name)
    return name


# Every place a workspace stores text: (schema or None for the workspace, table, column, kind).
_WS_PLACES = [
    (None, "revisions", "sections", "json"),
    (None, "journal_entries", "text", "text"),
    (None, "facts", "text", "text"),
    (None, "facts", "wait_concept", "text"),
    (None, "nodes", "name", "text"),
    (None, "nodes", "aliases", "array"),
    (None, "versions", "data", "json"),
    (None, "generations", "output", "json"),
    (None, "stale_flags", "missing", "json"),
    ("control", "general_queue", "item", "json"),
    ("control", "mistakes", "text", "text"),
    ("control", "jobs", "payload", "json"),
]


def _rows_with(conn, schema, table, column, kind, needle, workspace=None) -> int:
    """Rows whose column holds ``needle`` (as stored: JSON-escaped in jsonb, per array item)."""
    col = sql.Identifier(column)
    if kind == "json":
        expr, arg = sql.SQL("position(%s in {}::text) > 0").format(col), json_needle(needle)
    elif kind == "array":
        expr = sql.SQL("EXISTS (SELECT 1 FROM unnest({}) e WHERE position(%s in e) > 0)").format(
            col
        )
        arg = needle
    else:
        expr, arg = sql.SQL("position(%s in {}) > 0").format(col), needle
    query = sql.SQL("SELECT count(*) FROM {}.{} WHERE {}").format(
        sql.Identifier(schema), sql.Identifier(table), expr
    )
    params: tuple = (arg,)
    if workspace is not None:
        query += sql.SQL(" AND workspace = %s")
        params += (workspace,)
    return conn.execute(query, params).fetchone()[0]


def _queue_row(conn, ws, item) -> int:
    return conn.execute(
        "INSERT INTO control.general_queue (workspace, session_id, revision_id, item, item_key) "
        "VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (ws, str(uuid.uuid4()), str(uuid.uuid4()), Jsonb(item), uuid.uuid4().hex),
    ).fetchone()[0]


def _plant_everywhere(db, ws, v) -> dict:
    """The value in every listed workspace column; returns the expected counts."""
    s = names.ws_schema(ws)
    rev = _revision(db, ws, "redact-session", DAY1)
    _journal(db, ws, rev, f"journal {v}")
    with db.admin_tx() as c:
        c.execute(
            sql.SQL("UPDATE {}.revisions SET sections = %s WHERE id = %s").format(
                sql.Identifier(s)
            ),
            (Jsonb({"notes": f"a {v} b", "list": [v, "keep"], v[:5]: 1}), rev),
        )
        fact = graph.add_fact(c, ws, "fact", f"fact {v} and {v}")
        graph.add_fact(c, ws, "fact", "waits for a concept", wait_concept=f"concept {v}")
        graph.add_node(c, ws, "instance", "service", f"svc-{v}", aliases=[f"a-{v}", "other"])
        c.execute(
            sql.SQL(
                "INSERT INTO {}.versions (item_kind, item_id, version, data) "
                "VALUES ('fact', %s, 1, %s)"
            ).format(sql.Identifier(s)),
            (str(uuid.uuid4()), Jsonb({"text": v})),
        )
        c.execute(
            sql.SQL("INSERT INTO {}.generations (revision_id, output) VALUES (%s, %s)").format(
                sql.Identifier(s)
            ),
            (rev, Jsonb({"facts": [{"text": f"gen {v}"}]})),
        )
        c.execute(
            sql.SQL(
                "INSERT INTO {}.stale_flags "
                "(fact_id, repo, commit, missing, fact_version, text_sha256) "
                "VALUES (%s, 'repo', 'c0ffee', %s, 1, 'x')"
            ).format(sql.Identifier(s)),
            (fact, Jsonb([v])),
        )
        _queue_row(c, ws, {"kind": "fact", "text": f"q {v}"})
        c.execute("INSERT INTO control.mistakes (workspace, text) VALUES (%s, %s)", (ws, f"m {v}"))
        c.execute(
            # Finished, so no worker claims it; the payload still holds the value.
            "INSERT INTO control.jobs (workspace, kind, key, payload, status) "
            "VALUES (%s, %s, %s, %s, 'done')",
            (ws, "embed", uuid.uuid4().hex, Jsonb({"revision_id": None, "note": v})),
        )
    return {
        f"{s}.revisions.sections": 2,
        f"{s}.journal_entries.text": 1,
        f"{s}.facts.text": 2,
        f"{s}.facts.wait_concept": 1,
        f"{s}.nodes.name": 1,
        f"{s}.nodes.aliases": 1,
        f"{s}.versions.data": 1,
        f"{s}.generations.output": 1,
        f"{s}.stale_flags.missing": 1,
        "control.general_queue.item": 1,
        "control.mistakes.text": 1,
        "control.jobs.payload": 1,
    }


def _fact(db, ns, fact_id) -> tuple[str, int]:
    with db.admin_tx() as c:
        return c.execute(
            sql.SQL("SELECT text, version FROM {}.facts WHERE id = %s").format(graph.schema_of(ns)),
            (fact_id,),
        ).fetchone()


def _vectors(db, ns, ids) -> dict[str, list[float]]:
    with db.admin_tx() as c:
        rows = c.execute(
            sql.SQL(
                "SELECT item_id::text, vec::text FROM {}.embeddings WHERE item_id = ANY(%s)"
            ).format(graph.schema_of(ns)),
            ([str(i) for i in ids],),
        ).fetchall()
    return {i: json.loads(v) for i, v in rows}


def _redact_jobs(db, ws) -> list[tuple]:
    """Queued embed jobs a redact of ``ws`` left behind: (status, payload)."""
    with db.admin_tx() as c:
        return c.execute(
            "SELECT status, payload FROM control.jobs "
            "WHERE workspace = %s AND kind = 'embed' AND key LIKE 'redact:%%'",
            (ws,),
        ).fetchall()


def _embed_ws(db, ws, emb):
    """Embed everything pending in ``ws``, journals included (as in test_search)."""
    schema = sql.Identifier(names.ws_schema(ws))
    while True:
        with db.ws_tx(ws) as conn:
            items = worker._pending(conn, schema, True)
        if not items:
            return
        vecs = worker._embed_all(emb, items)
        with db.ws_tx(ws) as conn:
            worker._upsert(conn, schema, items, vecs)


# --- validation without a database ------------------------------------------------------------


def test_short_value_refused_before_any_database_work():
    with pytest.raises(InvalidInput) as e:
        run(None, "cli", "alpha", "1234567", False)
    assert str(e.value) == "value too short"
    assert "1234567" not in str(e.value)


def test_invalid_namespace_name_is_not_found():
    with pytest.raises(NotFound) as e:
        run(None, "cli", "Not-A-Workspace", _value(), False)
    assert str(e.value) == "namespace not found"


def test_conflict_is_not_a_value_error():
    assert not issubclass(Conflict, ValueError)


def test_changed_tables_sorted_unique():
    counts = {
        "ws_alpha.nodes.name": 1,
        "control.jobs.payload": 2,
        "ws_alpha.nodes.aliases": 1,
        "ws_alpha.facts.text": 3,
    }
    assert changed_tables(counts) == [
        "control.jobs",
        "ws_alpha.embeddings",
        "ws_alpha.facts",
        "ws_alpha.nodes",
    ]
    assert changed_tables({}) == []


# --- database ---------------------------------------------------------------------------------


def test_redacts_every_workspace_column(db, ws):
    v = _tricky()
    expected = _plant_everywhere(db, ws, v)
    counts = run(db, "cli", ws, v, False)
    assert counts == expected
    s = names.ws_schema(ws)
    with db.admin_tx() as c:
        for schema, table, column, kind in _WS_PLACES:
            filt = ws if schema == "control" else None
            schema = schema or s
            assert _rows_with(c, schema, table, column, kind, v, filt) == 0, (table, column)
            assert _rows_with(c, schema, table, column, kind, REPLACEMENT, filt) >= 1, (
                table,
                column,
            )
        # The JSON document stays valid and its keys are untouched.
        sections = c.execute(
            sql.SQL("SELECT sections FROM {}.revisions").format(sql.Identifier(s))
        ).fetchone()[0]
    assert sections == {"notes": f"a {REPLACEMENT} b", "list": [REPLACEMENT, "keep"], v[:5]: 1}


def test_vectors_dropped_then_rebuilt(db, ws):
    v, emb = _value(), FakeEmbedder()
    rev = _revision(db, ws, "vec-session", DAY1)
    journal = _journal(db, ws, rev, f"journal {v}")
    with db.admin_tx() as c:
        fact = graph.add_fact(c, ws, "fact", f"the password is {v}")
        node = graph.add_node(c, ws, "instance", "service", f"svc-{v}")
        other = graph.add_fact(c, ws, "fact", "an unrelated fact")
    _embed_ws(db, ws, emb)
    assert set(_vectors(db, ws, [journal, fact, node, other])) == {journal, fact, node, other}
    run(db, "cli", ws, v, False)
    assert set(_vectors(db, ws, [journal, fact, node, other])) == {other}
    assert _redact_jobs(db, ws) == [("queued", {"revision_id": None})]
    _embed_ws(db, ws, emb)
    vecs = _vectors(db, ws, [journal, fact, node])
    assert set(vecs) == {journal, fact, node}
    clean = _fact(db, ws, fact)[0]
    assert clean == f"the password is {REPLACEMENT}"
    assert vecs[fact] == pytest.approx(emb.embed_documents([clean])[0], abs=1e-6)


def test_fact_version_bumped_without_snapshot(db, ws):
    v = _value()
    s = sql.Identifier(names.ws_schema(ws))
    with db.admin_tx() as c:
        fact = graph.add_fact(c, ws, "fact", f"fact {v}")
    count_versions = sql.SQL("SELECT count(*) FROM {}.versions").format(s)
    with db.admin_tx() as c:
        before = c.execute(count_versions).fetchone()[0]
    run(db, "cli", ws, v, False)
    assert _fact(db, ws, fact) == (f"fact {REPLACEMENT}", 2)
    with db.admin_tx() as c:
        assert c.execute(count_versions).fetchone()[0] == before


def test_other_workspace_and_general_untouched(db, ws, admin_dsn, prefix):
    v = _value()
    other = "sr" + uuid.uuid4().hex[:8]
    migrate.create_workspace(admin_dsn, prefix, other)
    with db.admin_tx() as c:
        mine = graph.add_fact(c, ws, "fact", f"mine {v}")
        theirs = graph.add_fact(c, other, "fact", f"theirs {v}")
        their_queue = _queue_row(c, other, {"kind": "fact", "text": v})
        c.execute("INSERT INTO control.mistakes (workspace, text) VALUES (%s, %s)", (other, v))
    with db.publisher_tx() as c:
        general = graph.add_fact(c, "general", "fact", f"general {v}")
    counts = run(db, "cli", ws, v, False)
    assert counts == {f"{names.ws_schema(ws)}.facts.text": 1}
    assert _fact(db, ws, mine)[0] == f"mine {REPLACEMENT}"
    assert len(_redact_jobs(db, ws)) == 1 and _redact_jobs(db, other) == []
    assert _fact(db, other, theirs) == (f"theirs {v}", 1)
    assert _fact(db, "general", general) == (f"general {v}", 1)
    with db.admin_tx() as c:
        item = c.execute(
            "SELECT item FROM control.general_queue WHERE id = %s", (their_queue,)
        ).fetchone()[0]
        assert item == {"kind": "fact", "text": v}
        assert _rows_with(c, "control", "mistakes", "text", "text", v, other) == 1


def test_general_namespace(fresh_db):
    db, v = fresh_db, _tricky()
    with db.admin_tx() as c:
        g_fact = graph.add_fact(c, "general", "fact", f"general {v}")
        graph.add_node(c, "general", "concept", "tool", f"tool-{v}", aliases=[f"a {v}"])
        c.execute(
            "INSERT INTO general.versions (item_kind, item_id, version, data) "
            "VALUES ('fact', %s, 1, %s)",
            (g_fact, Jsonb({"text": v})),
        )
        q_alpha = _queue_row(c, "alpha", {"text": v})
        q_beta = _queue_row(c, "beta", {"text": [v, "x"]})
        a_fact = graph.add_fact(c, "alpha", "fact", f"alpha {v}")
        c.execute("INSERT INTO control.mistakes (workspace, text) VALUES ('alpha', %s)", (v,))
    counts = run(db, "cli", "general", v, False)
    assert counts == {
        "general.facts.text": 1,
        "general.nodes.name": 1,
        "general.nodes.aliases": 1,
        "general.versions.data": 1,
        "control.general_queue.item": 2,
    }
    assert _fact(db, "general", g_fact) == (f"general {REPLACEMENT}", 2)
    assert _fact(db, "alpha", a_fact) == (f"alpha {v}", 1)
    for name in ("alpha", "beta", "gamma"):
        assert _redact_jobs(db, name) == []  # general is re-embedded by worker.embed_general
    with db.admin_tx() as c:
        for table, column, kind in (
            ("facts", "text", "text"),
            ("nodes", "name", "text"),
            ("nodes", "aliases", "array"),
            ("versions", "data", "json"),
        ):
            assert _rows_with(c, "general", table, column, kind, v) == 0, (table, column)
        items = dict(
            c.execute(
                "SELECT id, item FROM control.general_queue WHERE id = ANY(%s)",
                ([q_alpha, q_beta],),
            ).fetchall()
        )
        assert items == {q_alpha: {"text": REPLACEMENT}, q_beta: {"text": [REPLACEMENT, "x"]}}
        assert _rows_with(c, "control", "mistakes", "text", "text", v, "alpha") == 1


def test_node_name_collision_gets_suffix(db, ws):
    v = _value()
    s = sql.Identifier(names.ws_schema(ws))
    with db.admin_tx() as c:
        existing = graph.add_node(c, ws, "instance", "service", f"SVC-{REPLACEMENT}")
        clash = graph.add_node(c, ws, "instance", "service", f"svc-{v}")
        other_type = graph.add_node(c, ws, "instance", "cluster", f"svc-{v}")
        twin_a = graph.add_node(c, ws, "instance", "queue", f"q-{v}")
        twin_b = graph.add_node(c, ws, "instance", "queue", f"q-{v}")
    counts = run(db, "cli", ws, v, False)
    assert counts == {f"{names.ws_schema(ws)}.nodes.name": 4}
    with db.admin_tx() as c:
        got = dict(c.execute(sql.SQL("SELECT id::text, name FROM {}.nodes").format(s)).fetchall())
    assert got[existing] == f"SVC-{REPLACEMENT}"
    assert got[clash] == f"{REPLACEMENT}-{clash[:8]}"
    assert got[other_type] == f"svc-{REPLACEMENT}"
    # Two nodes that redact to the same name: one keeps it, the other gets its id suffix.
    if got[twin_a] == f"q-{REPLACEMENT}":
        assert got[twin_b] == f"{REPLACEMENT}-{twin_b[:8]}"
    else:
        assert got[twin_a] == f"{REPLACEMENT}-{twin_a[:8]}"
        assert got[twin_b] == f"q-{REPLACEMENT}"


def test_dry_run_changes_nothing(db, ws):
    v = _value()
    with db.admin_tx() as c:
        fact = graph.add_fact(c, ws, "fact", f"fact {v}")
        c.execute("INSERT INTO control.mistakes (workspace, text) VALUES (%s, %s)", (ws, v))
    counts = run(db, "cli", ws, v, True)
    assert counts == {f"{names.ws_schema(ws)}.facts.text": 1, "control.mistakes.text": 1}
    assert _fact(db, ws, fact) == (f"fact {v}", 1)
    assert _redact_jobs(db, ws) == []
    with db.admin_tx() as c:
        assert _rows_with(c, "control", "mistakes", "text", "text", v, ws) == 1
        audits = c.execute(
            "SELECT count(*) FROM control.audit "
            "WHERE action = 'redact' AND detail->>'namespace' = %s",
            (ws,),
        ).fetchone()[0]
    assert audits == 0


def test_audit_row_holds_counts_only(db, ws):
    v = _tricky()
    with db.admin_tx() as c:
        graph.add_fact(c, ws, "fact", f"fact {v}")
    counts = run(db, "dashboard:owner", ws, v, False)
    with db.admin_tx() as c:
        rows = c.execute(
            "SELECT actor, detail, detail::text FROM control.audit "
            "WHERE action = 'redact' AND detail->>'namespace' = %s",
            (ws,),
        ).fetchall()
    assert len(rows) == 1
    actor, detail, text = rows[0]
    assert actor == "dashboard:owner"
    assert detail == {"namespace": ws, "counts": counts, "dry_run": False}
    assert v not in text and json_needle(v) not in text


def test_unregistered_namespace_not_found(db):
    with pytest.raises(NotFound) as e:
        run(db, "cli", "sr" + uuid.uuid4().hex[:8], _value(), False)
    assert str(e.value) == "namespace not found"


def test_refuses_while_job_running(db, ws):
    v = _value()
    with db.admin_tx() as c:
        fact = graph.add_fact(c, ws, "fact", f"fact {v}")
        c.execute(
            "INSERT INTO control.jobs (workspace, kind, key, status, lease_until) "
            "VALUES (%s, 'embed', %s, 'running', now() + interval '5 minutes')",
            (ws, uuid.uuid4().hex),
        )
    with pytest.raises(Conflict) as e:
        run(db, "cli", ws, v, False)
    assert str(e.value) == "jobs running"
    assert _fact(db, ws, fact) == (f"fact {v}", 1)


def test_queued_job_does_not_block_and_no_change_queues_nothing(db, ws):
    v = _value()
    with db.admin_tx() as c:
        c.execute("INSERT INTO control.mistakes (workspace, text) VALUES (%s, %s)", (ws, v))
        c.execute(
            "INSERT INTO control.jobs (workspace, kind, key, payload) VALUES (%s, 'embed', %s, %s)",
            (ws, uuid.uuid4().hex, Jsonb({"revision_id": None})),
        )
    # Only a mistake changed: no vector dropped, so no embed job is queued.
    assert run(db, "cli", ws, v, False) == {"control.mistakes.text": 1}
    assert _redact_jobs(db, ws) == []


def test_general_refuses_while_any_job_running(fresh_db):
    v = _value()
    with fresh_db.admin_tx() as c:
        fact = graph.add_fact(c, "general", "fact", f"fact {v}")
        c.execute(
            "INSERT INTO control.jobs (workspace, kind, key, status, lease_until) "
            "VALUES ('beta', 'embed', 'k', 'running', now() + interval '5 minutes')"
        )
    with pytest.raises(Conflict):
        run(fresh_db, "cli", "general", v, False)
    assert _fact(fresh_db, "general", fact) == (f"fact {v}", 1)


def test_concurrent_embed_of_old_text_is_discarded(db, ws):
    v, emb = _value(), FakeEmbedder()
    schema = sql.Identifier(names.ws_schema(ws))
    with db.admin_tx() as c:
        fact = graph.add_fact(c, ws, "fact", f"fact {v}")
    with db.ws_tx(ws) as conn:
        items = worker._pending(conn, schema)  # old text, version 1
    assert [i[1] for i in items if i[0] == "fact"] == [fact]
    vecs = worker._embed_all(emb, items)
    run(db, "cli", ws, v, False)
    with db.ws_tx(ws) as conn:
        worker._upsert(conn, schema, items, vecs)
    assert _vectors(db, ws, [fact]) == {}


def test_stale_flags_optional(db, ws):
    v = _value()
    s = names.ws_schema(ws)
    with db.admin_tx() as c:
        c.execute(sql.SQL("DROP TABLE {}.stale_flags").format(sql.Identifier(s)))
        graph.add_fact(c, ws, "fact", f"fact {v}")
    assert run(db, "cli", ws, v, False) == {f"{s}.facts.text": 1}


def test_running_job_with_expired_lease_does_not_block(db, ws):
    # A worker stopped mid-job leaves its job 'running' with a lease that runs out.
    v = _value()
    with db.admin_tx() as c:
        fact = graph.add_fact(c, ws, "fact", f"fact {v}")
        c.execute(
            "INSERT INTO control.jobs (workspace, kind, key, status, lease_until) "
            "VALUES (%s, %s, %s, 'running', now() - interval '1 minute')",
            (ws, "redact-stale-" + uuid.uuid4().hex[:8], uuid.uuid4().hex),  # no worker claims it
        )
    assert run(db, "cli", ws, v, False) == {f"{names.ws_schema(ws)}.facts.text": 1}
    assert _fact(db, ws, fact) == (f"fact {REPLACEMENT}", 2)


def test_jobs_locked_until_commit(db, ws, monkeypatch):
    """A worker polling while redact runs skips the namespace's queued and stale jobs."""
    v, kind = _value(), "redact-lock-" + uuid.uuid4().hex[:8]  # a kind no other test claims
    with db.admin_tx() as c:
        graph.add_fact(c, ws, "fact", f"fact {v}")
        queued = c.execute(
            "INSERT INTO control.jobs (workspace, kind, key, payload) "
            "VALUES (%s, %s, 'q', %s) RETURNING id",
            (ws, kind, Jsonb({"note": v})),
        ).fetchone()[0]
        stale = c.execute(
            "INSERT INTO control.jobs (workspace, kind, key, status, lease_until) "
            "VALUES (%s, %s, 's', 'running', now() - interval '1 minute') RETURNING id",
            (ws, kind),
        ).fetchone()[0]
    claimed_during = []
    inner = redact._redact_column

    def column_then_poll(*a, **k):
        if not claimed_during:
            claimed_during.append(jobs.claim(db, {kind}))  # another connection, as a worker
        return inner(*a, **k)

    monkeypatch.setattr(redact, "_redact_column", column_then_poll)
    counts = run(db, "cli", ws, v, False)
    assert counts["control.jobs.payload"] == 1
    assert claimed_during == [None]
    after = {jobs.claim(db, {kind}).id, jobs.claim(db, {kind}).id}
    assert after == {queued, stale}


def test_alias_that_is_only_the_value_is_dropped(db, ws):
    v = _value()
    s = sql.Identifier(names.ws_schema(ws))
    with db.admin_tx() as c:
        node = graph.add_node(
            c, ws, "instance", "service", "svc-alias-test", aliases=[v, f"x-{v}", "keep"]
        )
    assert run(db, "cli", ws, v, False) == {f"{names.ws_schema(ws)}.nodes.aliases": 2}
    with db.admin_tx() as c:
        aliases = c.execute(
            sql.SQL("SELECT aliases FROM {}.nodes WHERE id = %s").format(s), (node,)
        ).fetchone()[0]
    assert aliases == [f"x-{REPLACEMENT}", "keep"]


def test_name_that_is_only_the_value_gets_id_suffix(db, ws):
    # No collision: a bare "[removed]" name would still join the gate's deny list.
    v = _value()
    s = sql.Identifier(names.ws_schema(ws))
    with db.admin_tx() as c:
        node = graph.add_node(c, ws, "instance", "service", v)
    assert run(db, "cli", ws, v, False) == {f"{names.ws_schema(ws)}.nodes.name": 1}
    with db.admin_tx() as c:
        name = c.execute(
            sql.SQL("SELECT name FROM {}.nodes WHERE id = %s").format(s), (node,)
        ).fetchone()[0]
    assert name == f"{REPLACEMENT}-{node[:8]}"


def test_value_in_json_key_is_reported_and_left(db, ws):
    v = _value()
    s = names.ws_schema(ws)
    rev = _revision(db, ws, "key-session", DAY1)
    with db.admin_tx() as c:
        c.execute(
            sql.SQL("UPDATE {}.revisions SET sections = %s WHERE id = %s").format(
                sql.Identifier(s)
            ),
            (Jsonb({"notes": f"a {v}", "nested": [{f"k-{v}": "x"}]}), rev),
        )
    for dry_run in (True, False):
        in_keys: dict[str, int] = {}
        counts = run(db, "cli", ws, v, dry_run, in_keys)
        assert counts == {f"{s}.revisions.sections": 1}
        assert in_keys == {f"{s}.revisions.sections": 1}
    with db.admin_tx() as c:
        sections = c.execute(
            sql.SQL("SELECT sections FROM {}.revisions WHERE id = %s").format(sql.Identifier(s)),
            (rev,),
        ).fetchone()[0]
    assert sections == {"notes": f"a {REPLACEMENT}", "nested": [{f"k-{v}": "x"}]}
    # Only a key holds it now: nothing to replace, still reported.
    in_keys = {}
    assert run(db, "cli", ws, v, False, in_keys) == {}
    assert in_keys == {f"{s}.revisions.sections": 1}
