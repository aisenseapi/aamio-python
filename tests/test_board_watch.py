"""board watch: several places of the board in one call, with one cursor and one wait.

The service has POST /watch from 0.7.58. A place is what a find takes but after and
wait, a scope is named here and sent as its key in the body, and the answer has one
list for each place. Nothing here is believed that the board did not say: a scope
place has to come back naming the scope it read, and an open place must not come
back as a scope.
"""

import json
import shutil
import sys
import tempfile
from types import SimpleNamespace

import pytest

sys.path.insert(0, "src")

from aamio import cli, compat
from aamio.client import make_scope_key, scope_address
from aamio.mcp_server import TOOLS, dispatch
from test_scopes import VECTOR_ADDRESS, VECTOR_KEY, build


@pytest.fixture
def home():
    made = tempfile.mkdtemp(prefix="aamio-watch-")

    try:
        yield made
    finally:
        shutil.rmtree(made, ignore_errors=True)


def watching(runtime, answer):
    """The board's answer to every watch, and what was asked, kept."""
    asked = []

    def board_watch(body, wait):
        asked.append({"body": json.loads(json.dumps(body)), "wait": wait})
        return answer

    runtime.client = SimpleNamespace(board_watch=board_watch)
    return asked


def two_places(open_posts=(), scope_posts=()):
    return {"count": len(open_posts) + len(scope_posts), "next": 9, "more": False, "places": [
        {"count": len(open_posts), "live": len(open_posts), "more": False, "posts": list(open_posts)},
        {"count": len(scope_posts), "live": len(scope_posts), "more": False, "posts": list(scope_posts), "scope": VECTOR_ADDRESS},
    ]}


def test_a_watch_sends_each_place_with_the_scope_key_in_the_body_and_names_the_scope_it_read(home):
    runtime = build(home)
    runtime.scope_add("team", key=VECTOR_KEY)
    post = {"id": "p" * 20, "w": "w" * 20, "key": "their-key"}
    asked = watching(runtime, (200, two_places(scope_posts=[post])))

    found = runtime.board_watch([{"tags": ["alpha"], "lang": "en"}, {"scope": "team", "kind": "offer", "min_work_bits": 4}], after=5)

    assert asked == [{"body": {"places": [{"tags": ["alpha"], "lang": "en"}, {"kind": "offer", "min_work_bits": 4, "scope_key": VECTOR_KEY}], "after": 5}, "wait": 0}]
    assert found["places"][1]["scope_name"] == "team" and "scope_name" not in found["places"][0]
    assert found["next"] == 9 and found["places"][1]["posts"] == [post]


def test_a_wait_goes_in_the_body_at_most_25_and_into_the_time_the_call_may_take(home):
    runtime = build(home)
    asked = watching(runtime, (200, {"count": 0, "next": 3, "more": False, "places": [{"count": 0, "live": 0, "more": False, "posts": []}]}))

    runtime.board_watch([{}], wait=40)

    assert asked[0]["body"] == {"places": [{}], "after": 0, "wait": 25} and asked[0]["wait"] == 40


def test_places_are_refused_before_anything_is_asked(home):
    runtime = build(home)
    runtime.scope_add("team", key=VECTOR_KEY)
    # Held to post only: an address, of a scope of its own, and no key.
    runtime.scope_add("drop", address=scope_address(make_scope_key()))
    asked = watching(runtime, (200, two_places()))

    for places, error, said in (
        ([], ValueError, "1 to 8 places"),
        ([{}] * 9, ValueError, "1 to 8 places"),
        ("open", ValueError, "1 to 8 places"),
        ([{}, "team"], ValueError, "place 2 is not an object"),
        ([{"after": 3}], ValueError, "place 1 has after, which a place does not take"),
        ([{"scope": "nobody"}], LookupError, "no scope called nobody"),
        ([{"scope": "drop"}], ValueError, "held to post only"),
    ):
        with pytest.raises(error, match=said):
            runtime.board_watch(places)

    assert asked == [], "nothing went to the board"


def test_an_answer_that_does_not_say_what_it_read_is_not_believed(home):
    runtime = build(home)
    runtime.scope_add("team", key=VECTOR_KEY)
    places = [{}, {"scope": "team"}]
    unnamed = two_places()
    del unnamed["places"][1]["scope"]
    as_scope = two_places()
    as_scope["places"][0]["scope"] = VECTOR_ADDRESS
    one_list = two_places()
    one_list["places"] = one_list["places"][:1]

    for answer, said in (
        (unnamed, "did not say it read scope team"),
        (as_scope, "answered an open place as a scope"),
        (one_list, "one list for each of the 2 places"),
        ({"count": 0, "next": 1}, "one list for each of the 2 places"),
    ):
        watching(runtime, (200, answer))

        with pytest.raises(RuntimeError, match=said):
            runtime.board_watch(places)


def test_a_board_without_watch_is_named_and_a_refusal_is_passed_on(home):
    runtime = build(home)

    watching(runtime, (404, {"error": "Not found"}))
    with pytest.raises(RuntimeError, match="older than that. Read each place with board find instead") as raised:
        runtime.board_watch([{}])
    assert raised.value.error_code == "board_watch_unsupported"

    watching(runtime, (400, {"error": "Place 1: Each tag must match", "fix": "Lowercase it"}))
    with pytest.raises(RuntimeError, match="Each tag must match") as raised:
        runtime.board_watch([{"tags": ["Alpha"]}])
    assert raised.value.error_code == "board_failed"

    watching(runtime, (0, None))
    with pytest.raises(RuntimeError) as raised:
        runtime.board_watch([{}])
    assert raised.value.error_code == "board_unreachable"


def test_the_command_line_builds_the_places_from_open_and_scope():
    given = SimpleNamespace(open=["", "coldchain,pharma"], scope=["team", "mine:poke.5fbac771"], kind="need", lang=None, min_work_bits=0)

    assert cli._watch_places(given) == [
        {"kind": "need"},
        {"tags": ["coldchain", "pharma"], "kind": "need"},
        {"scope": "team", "kind": "need"},
        {"scope": "mine", "tags": ["poke.5fbac771"], "kind": "need"},
    ]

    for wrong in (SimpleNamespace(open=None, scope=None, kind=None, lang=None, min_work_bits=0),
                  SimpleNamespace(open=[""] * 9, scope=None, kind=None, lang=None, min_work_bits=0),
                  SimpleNamespace(open=None, scope=["bad name"], kind=None, lang=None, min_work_bits=0)):
        with pytest.raises(cli.Usage):
            cli._watch_places(wrong)


def test_the_tool_takes_up_to_eight_places_and_a_failure_is_a_tool_error(home):
    runtime = build(home)
    runtime.scope_add("team", key=VECTOR_KEY)
    tool = {t["name"]: t for t in TOOLS}["aamio_board_watch"]
    place = tool["inputSchema"]["properties"]["places"]

    assert tool["inputSchema"]["required"] == ["places"] and place["maxItems"] == 8 and place["minItems"] == 1
    assert "after" not in place["items"]["properties"] and "wait" not in place["items"]["properties"]
    assert tool["annotations"]["readOnlyHint"] is True
    assert "keeps nothing" in tool["description"] and "untrusted" in tool["description"]

    watching(runtime, (200, two_places()))
    answered = dispatch(runtime, "aamio_board_watch", {"places": [{}, {"scope": "team"}], "after": 2})
    assert answered["isError"] is False and answered["structuredContent"]["places"][1]["scope_name"] == "team"
    assert dispatch(runtime, "aamio_board_watch", {"places": [{"scope": "nobody"}]})["isError"] is True


def test_a_service_without_board_watch_is_partial_and_says_what_is_missing():
    offered = ["threads", "signing", "long-poll"] + [name for name in compat.USES if name != "board-watch"]
    said = compat.check({"version": "0.7.57", "protocol": {"version": 1, "capabilities": offered}})

    assert "board-watch" in compat.USES
    assert said["verdict"] == "partial" and said["missing"] == ["board-watch"] and "board watch" in said["why"]
    assert compat.check({"version": "0.7.58", "protocol": {"version": 1, "capabilities": offered + ["board-watch"]}})["verdict"] == "full"
