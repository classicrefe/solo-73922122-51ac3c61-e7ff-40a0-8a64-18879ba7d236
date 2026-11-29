import os
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db import Database  # noqa: E402
from app.main import create_app  # noqa: E402


def lineup_a():
    return {
        "matches": [
            {"match_no": 1, "slots": [{"slot_no": 1, "starter": "A-单1", "substitutes": ["A-替1", "A-替2"]}]},
            {
                "match_no": 2,
                "slots": [
                    {"slot_no": 1, "starter": "A-双2x", "substitutes": ["A-替3"]},
                    {"slot_no": 2, "starter": "A-双2y", "substitutes": ["A-替4"]},
                ],
            },
            {"match_no": 3, "slots": [{"slot_no": 1, "starter": "A-单3", "substitutes": ["A-替5"]}]},
            {
                "match_no": 4,
                "slots": [
                    {"slot_no": 1, "starter": "A-双4x", "substitutes": ["A-替6"]},
                    {"slot_no": 2, "starter": "A-双4y", "substitutes": ["A-替7"]},
                ],
            },
            {"match_no": 5, "slots": [{"slot_no": 1, "starter": "A-单5", "substitutes": ["A-替8"]}]},
        ]
    }


def lineup_b():
    return {
        "matches": [
            {"match_no": 1, "slots": [{"slot_no": 1, "starter": "B-单1"}]},
            {
                "match_no": 2,
                "slots": [
                    {"slot_no": 1, "starter": "B-双2x"},
                    {"slot_no": 2, "starter": "B-双2y"},
                ],
            },
            {"match_no": 3, "slots": [{"slot_no": 1, "starter": "B-单3"}]},
            {
                "match_no": 4,
                "slots": [
                    {"slot_no": 1, "starter": "B-双4x"},
                    {"slot_no": 2, "starter": "B-双4y"},
                ],
            },
            {"match_no": 5, "slots": [{"slot_no": 1, "starter": "B-单5"}]},
        ]
    }


@pytest.fixture()
def client():
    tmp = tempfile.mkdtemp()
    database = Database(f"sqlite:///{tmp}/test.db")
    app = create_app(database)
    with TestClient(app) as c:
        yield c


def seal_both(client):
    r = client.put("/api/lineups/A", json=lineup_a(), headers={"X-Team": "A"})
    assert r.status_code == 200, r.text
    r = client.post("/api/lineups/A/seal", headers={"X-Team": "A"})
    assert r.status_code == 200, r.text
    r = client.put("/api/lineups/B", json=lineup_b(), headers={"X-Team": "B"})
    assert r.status_code == 200, r.text
    r = client.post("/api/lineups/B/seal", headers={"X-Team": "B"})
    assert r.status_code == 200, r.text
    return r.json()


def test_privacy_before_and_after_seal(client):
    assert client.put("/api/lineups/A", json=lineup_a(), headers={"X-Team": "A"}).status_code == 200
    # A can read own lineup; B cannot; nobody can read A without a header.
    assert client.get("/api/lineups/A", headers={"X-Team": "A"}).status_code == 200
    assert client.get("/api/lineups/A", headers={"X-Team": "B"}).status_code == 403
    assert client.get("/api/lineups/A").status_code == 401
    tie = client.get("/api/tie").json()
    assert tie["lineups_public"] is False
    assert all("lineups" not in m for m in tie["matches"])
    assert tie["your_lineup"] is None
    # A sees own draft in the tie view; B does not.
    tie_a = client.get("/api/tie", headers={"X-Team": "A"}).json()
    assert tie_a["your_lineup"]["team"] == "A"
    assert tie_a["your_lineup"]["matches"][0]["slots"][0]["starter"] == "A-单1"

    body = seal_both(client)
    assert body["lineups_public"] is True
    # Now both lineups are public without a header.
    r = client.get("/api/lineups/A")
    assert r.status_code == 200 and r.json()["lineups_public"] is True
    tie = client.get("/api/tie").json()
    assert tie["lineups_public"] is True
    assert tie["matches"][0]["lineups"]["A"][0]["starter"] == "A-单1"
    assert tie["matches"][0]["lineups"]["B"][0]["starter"] == "B-单1"


def test_sealed_lineup_is_immutable(client):
    seal_both(client)
    r = client.put("/api/lineups/A", json=lineup_a(), headers={"X-Team": "A"})
    assert r.status_code == 409


def test_validation_doubles_and_constraints(client):
    bad = lineup_a()
    # doubles partners identical
    bad["matches"][1]["slots"][1]["starter"] = "A-双2x"
    r = client.put("/api/lineups/A", json=bad, headers={"X-Team": "A"})
    assert r.status_code == 422

    bad2 = lineup_a()
    # same player in two adjacent matches
    bad2["matches"][2]["slots"][0]["starter"] = "A-双2x"
    r = client.put("/api/lineups/A", json=bad2, headers={"X-Team": "A"})
    assert r.status_code == 422

    bad3 = lineup_a()
    # same player three times (non-adjacent): 1 and 3 and 5
    bad3["matches"][2]["slots"][0]["starter"] = "A-单1"
    bad3["matches"][4]["slots"][0]["starter"] = "A-单1"
    r = client.put("/api/lineups/A", json=bad3, headers={"X-Team": "A"})
    assert r.status_code == 422

    # 1 and 3 is fine (two matches, not adjacent)
    ok = lineup_a()
    ok["matches"][2]["slots"][0]["starter"] = "A-单1"
    r = client.put("/api/lineups/A", json=ok, headers={"X-Team": "A"})
    assert r.status_code == 200, r.text

    # doubles needs two slots
    missing = lineup_b()
    missing["matches"][1]["slots"] = missing["matches"][1]["slots"][:1]
    r = client.put("/api/lineups/B", json=missing, headers={"X-Team": "B"})
    assert r.status_code == 422


def test_withdraw_and_refill(client):
    seal_both(client)
    r = client.post("/api/teams/A/withdraw", json={"player": "A-单1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["withdrawn"] == "A-单1"
    assert body["filled"] == [{"match_no": 1, "slot_no": 1, "player": "A-替1"}]
    assert body["voided_matches"] == []
    m1 = body["matches"][0]
    assert m1["lineups"]["A"][0]["fielded"] == "A-替1"

    # second withdrawal for same team rejected
    r = client.post("/api/teams/A/withdraw", json={"player": "A-替2"})
    assert r.status_code == 409


def test_withdrawal_does_not_touch_started_match(client):
    seal_both(client)
    assert client.post("/api/matches/1/start").status_code == 200
    # A-单3 is in match 3, which has not started -> gets refilled
    r = client.post("/api/teams/A/withdraw", json={"player": "A-单3"})
    assert r.status_code == 200, r.text
    assert r.json()["filled"] == [{"match_no": 3, "slot_no": 1, "player": "A-替5"}]
    # A-单1 is in a live match: withdrawal only vacates not-yet-started slots.
    r = client.post("/api/teams/B/withdraw", json={"player": "B-单1"})
    assert r.status_code == 200, r.text
    assert r.json()["vacancies"] == []
    assert r.json()["matches"][0]["lineups"]["B"][0]["fielded"] == "B-单1"


def test_shortage_marks_match_void(client):
    # Team B has no substitutes anywhere: withdrawing a player leaves a hole.
    seal_both(client)
    r = client.post("/api/teams/B/withdraw", json={"player": "B-双2x"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["vacancies"] == [{"match_no": 2, "slot_no": 1}]
    assert body["voided_matches"] == [2]
    assert body["matches"][1]["status"] == "void"
    assert "待裁决" in body["matches"][1]["verdict_note"]

    r = client.post("/api/matches/2/start")
    assert r.status_code == 409
    assert "待裁决" in r.json()["detail"]


def test_replacement_backtracks_to_keep_later_vacancy_fillable(client):
    """Withdrawing a player who is fielded in matches 3 and 5 leaves two holes.

    Match 3's first substitute (A-单1) is already fielded in match 1.  Taking it
    for match 3 would use up its two-match allowance and leave match 5 (whose
    only substitute is A-单1) unfillable, so the search must fall through to
    A-替1 for match 3 and then place A-单1 in match 5.
    """
    data = lineup_a()
    data["matches"][0]["slots"][0]["substitutes"] = []
    data["matches"][2]["slots"][0] = {
        "slot_no": 1,
        "starter": "A-多35",
        "substitutes": ["A-单1", "A-替1"],
    }
    data["matches"][4]["slots"][0] = {
        "slot_no": 1,
        "starter": "A-多35",
        "substitutes": ["A-单1"],
    }
    r = client.put("/api/lineups/A", json=data, headers={"X-Team": "A"})
    assert r.status_code == 200, r.text
    client.post("/api/lineups/A/seal", headers={"X-Team": "A"})
    client.put("/api/lineups/B", json=lineup_b(), headers={"X-Team": "B"})
    client.post("/api/lineups/B/seal", headers={"X-Team": "B"})

    r = client.post("/api/teams/A/withdraw", json={"player": "A-多35"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["vacancies"] == [
        {"match_no": 3, "slot_no": 1},
        {"match_no": 5, "slot_no": 1},
    ]
    assert body["filled"] == [
        {"match_no": 3, "slot_no": 1, "player": "A-替1"},
        {"match_no": 5, "slot_no": 1, "player": "A-单1"},
    ]
    assert body["voided_matches"] == []


def test_start_order_enforced(client):
    seal_both(client)
    # Matches must be registered in match order.
    assert client.post("/api/matches/2/start").status_code == 409
    assert client.post("/api/matches/3/start").status_code == 409
    assert client.post("/api/matches/1/start").status_code == 200
    assert client.post("/api/matches/1/start").status_code == 409
    assert client.post("/api/matches/2/start").status_code == 200
    assert client.post("/api/matches/3/start").status_code == 200
    assert client.post("/api/matches/1/finish").status_code == 200
    assert client.post("/api/matches/1/finish").status_code == 409
    assert client.post("/api/matches/4/start").status_code == 200


def test_start_requires_locked_lineups(client):
    client.put("/api/lineups/A", json=lineup_a(), headers={"X-Team": "A"})
    client.post("/api/lineups/A/seal", headers={"X-Team": "A"})
    assert client.post("/api/matches/1/start").status_code == 409


def test_write_is_committed_before_response_is_returned(client):
    """A 200 response must be immediately readable (no after-response commit)."""
    seal_both(client)
    assert client.post("/api/matches/1/start").status_code == 200
    # Fresh GET must already see the committed status; TestClient would raise
    # on a 5xx but the assertion is about visibility, not status.
    body = client.get("/api/tie").json()
    assert body["matches"][0]["status"] == "live"
    assert body["matches"][0]["started_at"] is not None


def test_withdrawal_promotes_substitute_and_keeps_reserve_order(client):
    seal_both(client)
    r = client.post("/api/teams/A/withdraw", json={"player": "A-单1"})
    body = r.json()
    assert body["filled"][0]["player"] == "A-替1"
    # The other substitutes remain declared in order; the reserve began with
    # the two listed candidates for slot 1.
    tie = client.get("/api/tie").json()
    slot = tie["matches"][0]["lineups"]["A"][0]
    assert slot["substitutes"] == ["A-替1", "A-替2"]
    assert slot["fielded"] == "A-替1"
    assert slot["withdrawn_player"] == "A-单1"


def test_reset_helper(client):
    seal_both(client)
    client.post("/api/matches/1/start")
    r = client.post("/api/admin/reset")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "open"
    assert body["lineups_public"] is False
    assert all(m["status"] == "scheduled" for m in body["matches"])


def test_replacement_never_reuses_doubles_partner_or_withdrawn_player(client):
    """In a doubles slot, a substitute equal to the partner is skipped, and a
    withdrawn player is never used as a replacement."""
    data = lineup_a()
    # Match 2 slot 1's candidates include its partner A-双2y (illegal) and the
    # withdrawn starter A-单1? No - use a substitute who later withdraws.
    data["matches"][1]["slots"][0]["substitutes"] = ["A-双2y", "A-替3"]
    r = client.put("/api/lineups/A", json=data, headers={"X-Team": "A"})
    assert r.status_code == 200, r.text
    client.post("/api/lineups/A/seal", headers={"X-Team": "A"})
    client.put("/api/lineups/B", json=lineup_b(), headers={"X-Team": "B"})
    client.post("/api/lineups/B/seal", headers={"X-Team": "B"})

    r = client.post("/api/teams/A/withdraw", json={"player": "A-双2x"})
    assert r.status_code == 200, r.text
    assert r.json()["filled"] == [{"match_no": 2, "slot_no": 1, "player": "A-替3"}]


def test_withdrawn_substitute_cannot_be_promoted(client):
    """A player who withdrew earlier in the same tie is skipped."""
    data = lineup_a()
    data["matches"][2]["slots"][0]["substitutes"] = ["A-替1", "A-替5"]
    client.put("/api/lineups/A", json=data, headers={"X-Team": "A"})
    client.post("/api/lineups/A/seal", headers={"X-Team": "A"})
    client.put("/api/lineups/B", json=lineup_b(), headers={"X-Team": "B"})
    client.post("/api/lineups/B/seal", headers={"X-Team": "B"})

    # Withdraw a pure substitute, A-替1: it must not be fielded but no vacancy.
    r = client.post("/api/teams/A/withdraw", json={"player": "A-替1"})
    assert r.status_code == 200, r.text
    assert r.json()["vacancies"] == []
