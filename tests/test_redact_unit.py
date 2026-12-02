import json

from treant.redact import (
    MIN_LEN,
    REPLACEMENT,
    changed_tables,
    json_keys_hold,
    json_needle,
    replace_aliases,
    replace_array,
    replace_json,
    replace_text,
)

S = "zz-fake-redact-0a1b2c3d"


def test_constants():
    assert REPLACEMENT == "[removed]"
    assert MIN_LEN == 8


def test_replace_text_counts_all_occurrences():
    assert replace_text("a S b S", "S") == ("a [removed] b [removed]", 2)


def test_replace_json_nested_strings_only():
    value = {
        "a": [{"b": ["x " + S, 7, None, True, 1.5]}, S],
        S: "keep key " + S,
        "n": 42,
    }
    new, count = replace_json(value, S)
    assert count == 3
    assert new == {
        "a": [{"b": ["x [removed]", 7, None, True, 1.5]}, "[removed]"],
        S: "keep key [removed]",
        "n": 42,
    }
    assert S in value["a"][0]["b"][0]  # input not mutated


def test_replace_json_needle_with_quote_backslash_newline():
    needle = 'zz-fake-redact-"q"\\b\nc'
    value = {"k": ["pre " + needle + " post"]}
    new, count = replace_json(value, needle)
    assert count == 1
    assert new == {"k": ["pre [removed] post"]}
    json.loads(json.dumps(new))


def test_json_needle_escapes():
    assert json_needle('a"b\\c\nd') == 'a\\"b\\\\c\\nd'
    assert json_needle("é-" + S) == "é-" + S


def test_replace_array():
    assert replace_array(["x", S, "y " + S + S], S) == (
        ["x", "[removed]", "y [removed][removed]"],
        3,
    )


def test_no_match_returns_same_object_and_zero():
    value = {"a": ["b", {"c": "d"}]}
    new, count = replace_json(value, S)
    assert new is value and count == 0
    items = ["a", "b"]
    new_items, count = replace_array(items, S)
    assert new_items is items and count == 0
    assert replace_text("abc", S) == ("abc", 0)


def test_replace_aliases_drops_aliases_that_become_only_the_replacement():
    items = ["x", S, "y " + S + S, S + S]
    assert replace_aliases(items, S) == (["x", "y [removed][removed]", "[removed][removed]"], 5)
    assert items == ["x", S, "y " + S + S, S + S]  # input not mutated


def test_replace_aliases_no_match_returns_same_object_and_zero():
    items = ["a", "[removed]"]
    new_items, count = replace_aliases(items, S)
    assert new_items is items and count == 0


def test_changed_tables_adds_embeddings_when_vectors_were_dropped():
    assert changed_tables({"ws_alpha.facts.text": 1}) == ["ws_alpha.embeddings", "ws_alpha.facts"]
    assert changed_tables({"ws_alpha.journal_entries.text": 1}) == [
        "ws_alpha.embeddings",
        "ws_alpha.journal_entries",
    ]
    assert changed_tables({"general.nodes.aliases": 1, "control.general_queue.item": 2}) == [
        "control.general_queue",
        "general.embeddings",
        "general.nodes",
    ]
    # No fact, node or journal entry changed: no vector was dropped.
    assert changed_tables({"ws_alpha.versions.data": 1, "control.jobs.payload": 1}) == [
        "control.jobs",
        "ws_alpha.versions",
    ]


def test_json_keys_hold_any_depth():
    assert json_keys_hold({"a": [{"x" + S: 1}]}, S)
    assert json_keys_hold({S: 1}, S)
    assert not json_keys_hold({"a": S, "b": [S, {"c": S}]}, S)
    assert not json_keys_hold([S, "x"], S)
    assert not json_keys_hold(S, S)
