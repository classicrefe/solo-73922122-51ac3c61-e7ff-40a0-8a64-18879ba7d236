"""Race tests: a withdrawal and a match start that run at the same time.

Each write transaction starts with ``BEGIN IMMEDIATE`` before reading anything,
so the request that commits second always evaluates the state committed by the
first.  These tests hold the write lock from a helper thread to force the
interleaving deterministically.
"""

import os
import sys
import tempfile
import threading

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import service  # noqa: E402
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


def test_withdrawal_commits_first_then_start_sees_void(client):
    """Withdrawal voids match 2; a start that was waiting then gets 409 待裁决."""
    seal_both(client)
    db = client.app.state.db

    entered = threading.Event()
    release = threading.Event()
    outcome: dict = {}

    def withdraw_first():
        with db.write_session() as s:
            service.withdraw_player(s, "B", "B-双2x")
            entered.set()
            release.wait(10)

    def start_second():
        entered.wait(10)
        try:
            with db.write_session() as s:
                service.start_match(s, 2)
            outcome["status"] = "started"
        except HTTPException as exc:
            outcome["status"] = exc.status_code

    t1 = threading.Thread(target=withdraw_first)
    t2 = threading.Thread(target=start_second)
    t1.start()
    t2.start()
    entered.wait(10)
    release.set()
    t1.join(10)
    t2.join(10)
    assert not t1.is_alive() and not t2.is_alive()

    # The start was applied after the withdrawal and must honour the void.
    assert outcome["status"] == 409
    body = client.get("/api/tie").json()
    assert body["matches"][1]["status"] == "void"


def test_start_commits_first_then_withdrawal_keeps_live_lineup(client):
    """Match 2 goes live first; the later withdrawal must not vacate it."""
    seal_both(client)
    db = client.app.state.db
    assert client.post("/api/matches/1/start").status_code == 200

    entered = threading.Event()
    release = threading.Event()
    outcome: dict = {}

    def start_first():
        with db.write_session() as s:
            service.start_match(s, 2)
            entered.set()
            release.wait(10)

    def withdraw_second():
        entered.wait(10)
        with db.write_session() as s:
            outcome["result"] = service.withdraw_player(s, "B", "B-双2x")

    t1 = threading.Thread(target=start_first)
    t2 = threading.Thread(target=withdraw_second)
    t1.start()
    t2.start()
    entered.wait(10)
    release.set()
    t1.join(10)
    t2.join(10)
    assert not t1.is_alive() and not t2.is_alive()

    # B-双2x is only fielded in match 2, which is now live: no vacancy created.
    assert outcome["result"]["vacancies"] == []
    assert outcome["result"]["voided_matches"] == []
    body = client.get("/api/tie").json()
    assert body["matches"][1]["status"] == "live"
    assert body["matches"][1]["lineups"]["B"][0]["fielded"] == "B-双2x"


def test_parallel_seals_never_exceed_one_withdrawal_per_team(client):
    """Two withdrawals for the same team racing: exactly one wins."""
    seal_both(client)
    db = client.app.state.db
    results = []
    lock = threading.Lock()

    def attempt(name):
        try:
            with db.write_session() as s:
                service.withdraw_player(s, "A", name)
            with lock:
                results.append(("ok", name))
        except HTTPException as exc:
            with lock:
                results.append((exc.status_code, name))

    threads = [threading.Thread(target=attempt, args=(n,)) for n in ("A-单1", "A-单3")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)

    statuses = sorted(("ok" if r[0] == "ok" else "conflict") for r in results)
    assert statuses == ["conflict", "ok"]
    # Exactly one player is marked withdrawn for team A.
    assert sum(1 for p in _players(db, "A") if p.withdrawn) == 1


def _players(db, team):
    with db.session() as s:
        from sqlalchemy import select

        from app.db import Player

        return list(s.scalars(select(Player).where(Player.team == team)))
