"""Result registration, outcome enumeration, pause/resume and versioning."""

import os
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db import Database  # noqa: E402
from app.main import create_app  # noqa: E402
from tests.test_api import lineup_a, lineup_b, seal_both  # noqa: E402


@pytest.fixture()
def client():
    tmp = tempfile.mkdtemp()
    database = Database(f"sqlite:///{tmp}/test.db")
    app = create_app(database)
    with TestClient(app) as c:
        yield c


def play_and_finish(client, match_no):
    assert client.post(f"/api/matches/{match_no}/start").status_code == 200
    r = client.post(f"/api/matches/{match_no}/finish")
    assert r.status_code == 200, r.text
    return r.json()


def register(client, match_no, winner, version):
    return client.post(
        f"/api/matches/{match_no}/result",
        json={"winner": winner, "expected_version": version},
    )


def correct(client, match_no, winner, version):
    return client.patch(
        f"/api/matches/{match_no}/result",
        json={"winner": winner, "expected_version": version},
    )


def tie(client):
    return client.get("/api/tie").json()


def test_register_finished_match_and_version_bump(client):
    seal_both(client)
    play_and_finish(client, 1)
    body = tie(client)
    m1 = body["matches"][0]
    assert m1["winner_team"] is None
    assert m1["result_version"] == 0

    r = register(client, 1, "A", 0)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["winner_team"] == "A"
    assert out["result_version"] == 1
    m1 = tie(client)["matches"][0]
    assert m1["winner_team"] == "A" and m1["result_version"] == 1


def test_register_requires_finished_match(client):
    seal_both(client)
    r = register(client, 1, "A", 0)
    assert r.status_code == 409
    # live is still not finished
    client.post("/api/matches/1/start")
    assert register(client, 1, "A", 0).status_code == 409


def test_duplicate_registration_rejected_use_correction(client):
    seal_both(client)
    play_and_finish(client, 1)
    assert register(client, 1, "A", 0).status_code == 200
    # Same result, same version: rejected because a winner is already stored.
    r = register(client, 1, "A", 1)
    assert r.status_code == 409
    r = correct(client, 1, "B", 1)
    assert r.status_code == 200, r.text
    assert r.json()["winner_team"] == "B"
    assert r.json()["result_version"] == 2


def test_stale_version_rejected_and_result_kept(client):
    seal_both(client)
    play_and_finish(client, 1)
    assert register(client, 1, "A", 0).status_code == 200
    # A writer holding version 0 tries to correct -> stale, rejected.
    r = correct(client, 1, "B", 0)
    assert r.status_code == 409
    assert "stale" in r.json()["detail"]
    # The stored result is untouched.
    m1 = tie(client)["matches"][0]
    assert m1["winner_team"] == "A" and m1["result_version"] == 1
    # The up-to-date writer succeeds.
    assert correct(client, 1, "B", 1).status_code == 200


def test_outcomes_enumerated_by_match_number(client):
    seal_both(client)
    body = tie(client)
    decisions = body["tie_decision"]["possible_outcomes"]
    # With no result registered every one of the 2^5 assignments yields an
    # outcome; distinct (winner, third-win match) pairs are returned.
    assert {(d["winner_team"], d["third_win_match"]) for d in decisions} == {
        ("A", 3), ("A", 4), ("A", 5), ("B", 3), ("B", 4), ("B", 5)
    }
    # Unregistered everywhere -> neither winner nor decider confirmed.
    assert body["tie_decision"]["winner_team"] is None
    assert body["tie_decision"]["decider_confirmed"] is False


def test_decider_confirmed_when_only_match_five_can_decide(client):
    seal_both(client)
    # A wins 1 and 3, B wins 2 and 4 -> 2-2, match 5 decides whoever wins it.
    for no, winner in ((1, "A"), (2, "B"), (3, "A"), (4, "B")):
        play_and_finish(client, no)
        assert register(client, no, winner, 0).status_code == 200
    decision = tie(client)["tie_decision"]
    assert decision["winner_team"] is None
    assert decision["winner_confirmed"] is False
    assert decision["third_win_match"] == 5
    assert decision["decider_confirmed"] is True
    assert {(d["winner_team"], d["third_win_match"]) for d in decision["possible_outcomes"]} == {
        ("A", 5), ("B", 5)
    }
    # Match 5 is marked as the (confirmed) decider.
    assert [m["is_decider"] for m in tie(client)["matches"]] == [False, False, False, False, True]


def test_winner_confirmed_pauses_remaining_matches(client):
    seal_both(client)
    # A wins 1, 2, 3 -> 3-0, tie decided even though 4 and 5 are unplayed.
    for no in (1, 2, 3):
        play_and_finish(client, no)
        assert register(client, no, "A", 0).status_code == 200

    body = tie(client)
    decision = body["tie_decision"]
    assert decision["winner_team"] == "A"
    assert decision["winner_name"] == body["team_a"]
    assert decision["winner_confirmed"] is True
    assert decision["third_win_match"] == 3
    assert decision["decider_confirmed"] is True
    # Matches 4 and 5 were never started and are now paused.
    assert body["matches"][3]["status"] == "paused"
    assert body["matches"][4]["status"] == "paused"
    assert [m["is_decider"] for m in body["matches"]] == [False, False, True, False, False]
    r = client.post("/api/matches/4/start")
    assert r.status_code == 409
    assert "paused" in r.json()["detail"]


def test_correction_reopens_paused_matches(client):
    seal_both(client)
    for no in (1, 2, 3):
        play_and_finish(client, no)
        assert register(client, no, "A", 0).status_code == 200
    assert tie(client)["matches"][3]["status"] == "paused"

    # Correct match 3 from A to B -> 2-1, no longer decided.
    assert correct(client, 3, "B", 1).status_code == 200
    body = tie(client)
    assert body["tie_decision"]["winner_team"] is None
    assert body["matches"][3]["status"] == "scheduled"
    assert body["matches"][4]["status"] == "scheduled"
    # Play can resume in normal order.
    assert client.post("/api/matches/4/start").status_code == 200


def test_correction_can_restore_paused_after_bad_version(client):
    seal_both(client)
    for no in (1, 2, 3):
        play_and_finish(client, no)
        assert register(client, no, "A", 0).status_code == 200
    # Stale correction is rejected; matches stay paused.
    assert correct(client, 3, "B", 0).status_code == 409
    assert tie(client)["matches"][3]["status"] == "paused"
    # The old result remains.
    assert tie(client)["matches"][2]["winner_team"] == "A"


def test_legacy_finished_match_without_winner_can_be_backfilled(client):
    """A finished row with no registered winner behaves as winnable by either
    team and can be back-filled with the correction endpoint."""
    seal_both(client)
    play_and_finish(client, 1)
    # Simulate a legacy row that has no winner column value.
    db = client.app.state.db
    with db.write_session() as s:
        from app import service

        m = service._match_by_no(s, 1)
        m.winner_team = None
        m.result_version = 0
    before = tie(client)["matches"][0]
    assert before["status"] == "finished" and before["winner_team"] is None
    # It counts as winnable by either team: match 1 is not fixed to any side,
    # so exactly the same wildcard outcomes appear as with no results at all.
    assert {(d["winner_team"], d["third_win_match"]) for d in tie(client)["tie_decision"]["possible_outcomes"]} == {
        ("A", 3), ("A", 4), ("A", 5), ("B", 3), ("B", 4), ("B", 5)
    }

    r = correct(client, 1, "B", 0)
    assert r.status_code == 200, r.text
    assert r.json()["winner_team"] == "B"
    assert r.json()["result_version"] == 1


def test_winner_registered_after_pause_does_not_touch_started_match(client):
    """已开打的场照常完赛与登记胜方，即使其它未开打场已被暂停。"""
    seal_both(client)
    # A wins matches 1, 2, 3 -> tie decided, matches 4 and 5 paused.  Match 4
    # was never started and stays paused; a match already live (none here)
    # would still be finishable.  Start 4 before the decision to prove a live
    # match is not blocked by a later pause of the *other* unplayed matches.
    play_and_finish(client, 1)
    play_and_finish(client, 2)
    # Start match 3 and leave it live, then register 1 and 2 for A.
    assert client.post("/api/matches/3/start").status_code == 200
    assert register(client, 1, "A", 0).status_code == 200
    assert register(client, 2, "A", 0).status_code == 200
    # Only two wins so far -> nothing paused yet.
    body = tie(client)
    assert body["tie_decision"]["winner_team"] is None
    assert body["matches"][3]["status"] == "scheduled"

    # Match 3 is already live, so it can finish and register normally.
    assert client.post("/api/matches/3/finish").status_code == 200
    assert register(client, 3, "A", 0).status_code == 200
    body = tie(client)
    assert body["matches"][2]["status"] == "finished"
    assert body["matches"][2]["winner_team"] == "A"
    assert body["tie_decision"]["winner_team"] == "A"
    # The not-yet-started matches 4 and 5 are paused.
    assert body["matches"][3]["status"] == "paused"
    assert body["matches"][4]["status"] == "paused"


def test_reset_clears_results_and_versions(client):
    seal_both(client)
    play_and_finish(client, 1)
    register(client, 1, "A", 0)
    body = client.post("/api/admin/reset").json()
    assert all(m["winner_team"] is None and m["result_version"] == 0 for m in body["matches"])
    assert all(m["status"] == "scheduled" for m in body["matches"])
    assert body["tie_decision"]["winner_team"] is None
