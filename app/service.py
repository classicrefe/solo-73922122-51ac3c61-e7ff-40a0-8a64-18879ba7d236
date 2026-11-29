"""Business rules for the inter-school badminton team tie.

Rules implemented here:

* Both teams submit exactly five match lineups (S, D, S, D, S).  Each position
  has a starter (正选) and an ordered list of substitutes (候补).  Submission
  seals that team's lineup; once both teams are sealed the tie is locked and
  both lineups become public.
* No player may appear in more than two matches of the tie, and a player may
  not appear in two adjacent matches (by match order).  A doubles pair must be
  two different players.  These rules are checked on the actual (fielded)
  lineups, both when sealed and whenever a substitute is promoted.
* After locking, the referee registers at most one withdrawal per team and
  starts matches in match order.  A withdrawal only vacates the withdrawing
  team's not-yet-started slots: lineups of matches already started and
  positions that did not lose a player stay unchanged.
* Replacement must fill *all* of the team's vacancies in one operation.
  Vacancies are processed by match order then slot order; within a slot,
  substitutes are tried by preference order, and a substitute is only chosen
  if the remaining vacancies can still be filled (backtracking).
* If the vacancies cannot all be filled, every match with an unfilled vacancy
  is marked ``void`` (待裁决) and may not be started until adjudicated.

All mutating operations run inside ``BEGIN IMMEDIATE`` transactions, so a
withdrawal and a match start that race are applied in commit order: the later
one always evaluates the state left by the earlier one.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import select

from .db import TIE_ID, Matchup, Pick, Player, Slot, Tie

MATCH_KINDS = {1: "singles", 2: "doubles", 3: "singles", 4: "doubles", 5: "singles"}
SLOTS_PER_MATCH = {1: 1, 2: 2, 3: 1, 4: 2, 5: 1}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_tie(db) -> Tie:
    tie = db.get(Tie, TIE_ID)
    if tie is None:  # pragma: no cover - init always seeds it
        raise HTTPException(status_code=500, detail="tie not initialised")
    return tie


def is_locked(tie: Tie) -> bool:
    return tie.status == "locked"


def _player(db, tie_id: int, team: str, name: str) -> Player | None:
    return db.scalar(
        select(Player).where(Player.tie_id == tie_id, Player.team == team, Player.name == name)
    )


def _matchups(db) -> list[Matchup]:
    return list(
        db.scalars(select(Matchup).where(Matchup.tie_id == TIE_ID).order_by(Matchup.match_no))
    )


list_matchups = _matchups


def _all_slots(db, team: str | None = None) -> list[Slot]:
    stmt = (
        select(Slot)
        .join(Matchup, Slot.matchup_id == Matchup.id)
        .where(Matchup.tie_id == TIE_ID)
        .order_by(Matchup.match_no, Slot.team, Slot.slot_no)
    )
    if team is not None:
        stmt = stmt.where(Slot.team == team)
    return list(db.scalars(stmt))


def _starter_name(slot: Slot) -> str | None:
    for p in slot.picks:
        if p.rank == 1:
            return p.player.name
    return None


def slot_view(slot: Slot) -> dict:
    return {
        "slot_no": slot.slot_no,
        "starter": _starter_name(slot),
        "substitutes": [p.player.name for p in slot.picks if p.rank >= 2],
        "fielded": slot.fielded_player.name if slot.fielded_player else None,
        "withdrawn_player": slot.vacated_player.name if slot.vacated_player else None,
    }


def team_lineup_view(db, team: str) -> list[dict]:
    by_match: dict[int, list[Slot]] = {}
    for slot in _all_slots(db, team):
        by_match.setdefault(slot.matchup.match_no, []).append(slot)
    return [
        {
            "match_no": m.match_no,
            "kind": m.kind,
            "status": m.status,
            "slots": [slot_view(s) for s in sorted(by_match.get(m.match_no, []), key=lambda s: s.slot_no)],
        }
        for m in _matchups(db)
    ]


def match_view(match: Matchup, include_lineups: bool) -> dict:
    data = {
        "match_no": match.match_no,
        "kind": match.kind,
        "status": match.status,
        "verdict_note": match.verdict_note,
        "started_at": match.started_at,
        "finished_at": match.finished_at,
    }
    if include_lineups:
        data["lineups"] = {
            team: [
                slot_view(s)
                for s in sorted(
                    (s for s in match.slots if s.team == team), key=lambda s: s.slot_no
                )
            ]
            for team in ("A", "B")
        }
    return data


def tie_view(db, include_lineups: bool) -> dict:
    tie = get_tie(db)
    locked = is_locked(tie)
    return {
        "team_a": tie.team_a,
        "team_b": tie.team_b,
        "status": tie.status,
        "sealed": {"A": bool(tie.sealed_a), "B": bool(tie.sealed_b)},
        "lineups_public": locked,
        "matches": [match_view(m, include_lineups and locked) for m in _matchups(db)],
        "your_lineup": None,
    }


def tie_view_for(db, caller: str | None) -> dict:
    """Tie view; before locking, the caller may additionally see their own lineup."""
    view = tie_view(db, include_lineups=True)
    if caller is not None and not view["lineups_public"]:
        view["your_lineup"] = {
            "team": caller,
            "sealed": view["sealed"][caller],
            "matches": team_lineup_view(db, caller),
        }
    return view


# ---------------------------------------------------------------------------
# sealing
# ---------------------------------------------------------------------------

def _validate_lineup(matches_in) -> dict[int, dict[int, list[str]]]:
    """Validate a submitted full lineup and normalise it.

    Returns ``{match_no: {slot_no: [starter, *substitutes]}}``.
    """
    by_no = {}
    for m in matches_in:
        if m.match_no in by_no:
            raise HTTPException(status_code=422, detail=f"match_no {m.match_no} listed more than once")
        if m.match_no not in MATCH_KINDS:
            raise HTTPException(status_code=422, detail=f"match_no must be 1..5, got {m.match_no}")
        by_no[m.match_no] = m

    missing = sorted(set(MATCH_KINDS) - set(by_no))
    if missing:
        raise HTTPException(status_code=422, detail=f"lineup incomplete, missing matches {missing}")

    normalised: dict[int, dict[int, list[str]]] = {}
    for match_no in sorted(MATCH_KINDS):
        m = by_no[match_no]
        expected = SLOTS_PER_MATCH[match_no]
        if len(m.slots) != expected:
            raise HTTPException(
                status_code=422,
                detail=f"match {match_no} ({MATCH_KINDS[match_no]}) needs {expected} slot(s), got {len(m.slots)}",
            )
        slot_map = {}
        for s in m.slots:
            if s.slot_no in slot_map:
                raise HTTPException(
                    status_code=422, detail=f"match {match_no} slot {s.slot_no} listed more than once"
                )
            if not (1 <= s.slot_no <= expected):
                raise HTTPException(
                    status_code=422,
                    detail=f"match {match_no} slot_no must be 1..{expected}, got {s.slot_no}",
                )
            names = [s.starter, *s.substitutes]
            if any(not n for n in names):
                raise HTTPException(status_code=422, detail=f"match {match_no} slot {s.slot_no}: blank player name")
            if len(set(names)) != len(names):
                raise HTTPException(
                    status_code=422,
                    detail=f"match {match_no} slot {s.slot_no}: a player is listed twice",
                )
            slot_map[s.slot_no] = names
        normalised[match_no] = slot_map

    # Doubles partners must be distinct.
    for match_no, slot_map in normalised.items():
        if MATCH_KINDS[match_no] == "doubles":
            pair = [slot_map[slot_no][0] for slot_no in (1, 2)]
            if pair[0] == pair[1]:
                raise HTTPException(
                    status_code=422,
                    detail=f"match {match_no}: doubles partners must be two different players",
                )

    # Per-player: at most 2 matches, no adjacent matches (starters only, since
    # substitutes only matter when they are actually fielded).
    appearances: dict[str, list[int]] = {}
    for match_no, slot_map in normalised.items():
        for slot_no, names in slot_map.items():
            appearances.setdefault(names[0], []).append(match_no)
    for name, nos in appearances.items():
        nos_sorted = sorted(nos)
        if len(nos_sorted) > 2:
            raise HTTPException(
                status_code=422,
                detail=f"player {name!r} would appear in {len(nos_sorted)} matches; at most 2 allowed",
            )
        for a, b in zip(nos_sorted, nos_sorted[1:]):
            if b == a + 1:
                raise HTTPException(
                    status_code=422,
                    detail=f"player {name!r} would play adjacent matches {a} and {b}",
                )

    return normalised


def save_lineup(db, team: str, matches_in) -> None:
    """Store a validated lineup draft for a team without sealing it."""
    tie = get_tie(db)
    if is_locked(tie):
        raise HTTPException(status_code=409, detail="lineups are already locked")
    if getattr(tie, f"sealed_{team.lower()}"):
        raise HTTPException(status_code=409, detail=f"team {team} lineup is already sealed")

    normalised = _validate_lineup(matches_in)
    _store_lineup(db, team, normalised)


def _store_lineup(db, team: str, normalised: dict[int, dict[int, list[str]]]) -> None:
    # Replace any previously stored (unsealed) draft.
    for match in _matchups(db):
        for slot in list(match.slots):
            if slot.team == team:
                db.delete(slot)
    db.flush()

    matches_by_no = {m.match_no: m for m in _matchups(db)}
    for match_no, slot_map in normalised.items():
        match = matches_by_no[match_no]
        for slot_no, names in slot_map.items():
            slot = Slot(matchup_id=match.id, team=team, slot_no=slot_no)
            db.add(slot)
            db.flush()
            for rank, name in enumerate(names, start=1):
                player = _player(db, TIE_ID, team, name)
                if player is None:
                    player = Player(tie_id=TIE_ID, team=team, name=name, withdrawn=0)
                    db.add(player)
                    db.flush()
                db.add(Pick(slot_id=slot.id, player_id=player.id, rank=rank))
            slot.fielded_player_id = _player(db, TIE_ID, team, names[0]).id
    db.flush()


def _from_db_draft(db, team: str):
    """Rebuild the DB draft in the same shape `_validate_lineup` consumes."""
    drafts = []
    for entry in team_lineup_view(db, team):
        drafts.append(
            SimpleNamespace(
                match_no=entry["match_no"],
                slots=[
                    SimpleNamespace(
                        slot_no=s["slot_no"],
                        starter=s["starter"],
                        substitutes=s["substitutes"],
                    )
                    for s in entry["slots"]
                ],
            )
        )
    return drafts


def seal_lineup(db, team: str) -> dict:
    tie = get_tie(db)
    if is_locked(tie):
        raise HTTPException(status_code=409, detail="lineups are already locked")
    if getattr(tie, f"sealed_{team.lower()}"):
        raise HTTPException(status_code=409, detail=f"team {team} lineup is already sealed")

    # Sealing requires a complete, valid draft for all five matches.
    stored = team_lineup_view(db, team)
    if any(not entry["slots"] for entry in stored):
        raise HTTPException(
            status_code=409, detail=f"team {team} has no complete lineup draft to seal; submit one first"
        )
    # Re-validate the stored draft in case it predates rule changes.
    _validate_lineup(_from_db_draft(db, team))

    setattr(tie, f"sealed_{team.lower()}", 1)
    if tie.sealed_a and tie.sealed_b:
        tie.status = "locked"
    db.flush()

    return {
        "team": team,
        "sealed": True,
        "lineups_public": is_locked(tie),
        "matches": team_lineup_view(db, team),
    }


# ---------------------------------------------------------------------------
# withdrawal + replacement
# ---------------------------------------------------------------------------

def _fielded_state(db, team: str):
    """Return (fielded player ids per match, player -> set of match numbers)."""
    match_players: dict[int, set[int]] = {}
    appearances: dict[int, set[int]] = {}
    for slot in _all_slots(db, team):
        match_no = slot.matchup.match_no
        match_players.setdefault(match_no, set())
        if slot.fielded_player_id is not None:
            match_players[match_no].add(slot.fielded_player_id)
            appearances.setdefault(slot.fielded_player_id, set()).add(match_no)
    return match_players, appearances


def _plan_replacement(db, team: str, vacancies: list[Slot]) -> dict[int, int] | None:
    """Backtracking search for a complete replacement plan.

    ``vacancies`` are ordered by (match_no, slot_no).  For each vacancy the
    substitutes are tried in declared rank order, and a candidate is only kept
    if the remaining vacancies can still all be filled.  The first complete
    plan found therefore uses the highest-ranked feasible substitute for the
    earliest vacancy, and so on.

    Returns ``{slot.id: player_id}`` for every vacancy, or ``None``.
    """
    if not vacancies:
        return {}

    match_players, appearances = _fielded_state(db, team)

    candidates: list[list[int]] = []
    for slot in vacancies:
        candidates.append(
            [
                p.player_id
                for p in sorted(slot.picks, key=lambda p: p.rank)
                if p.rank >= 2 and not p.player.withdrawn
            ]
        )

    plan: dict[int, int] = {}

    def fits(player_id: int, match_no: int) -> bool:
        if player_id in match_players.get(match_no, set()):
            return False  # already fielded elsewhere in this same match
        played = appearances.get(player_id, set())
        if len(played) >= 2:
            return False
        if (match_no - 1) in played or (match_no + 1) in played:
            return False
        return True

    def search(index: int) -> bool:
        if index == len(vacancies):
            return True
        slot = vacancies[index]
        match_no = slot.matchup.match_no
        for player_id in candidates[index]:
            if not fits(player_id, match_no):
                continue
            appearances.setdefault(player_id, set()).add(match_no)
            match_players.setdefault(match_no, set()).add(player_id)
            plan[slot.id] = player_id
            if search(index + 1):
                return True
            del plan[slot.id]
            match_players[match_no].discard(player_id)
            appearances[player_id].discard(match_no)
            if not appearances[player_id]:
                del appearances[player_id]
        return False

    return plan if search(0) else None


def withdraw_player(db, team: str, name: str) -> dict:
    tie = get_tie(db)
    if not is_locked(tie):
        raise HTTPException(status_code=409, detail="withdrawals can only be registered after both lineups are sealed")
    team_name = tie.team_a if team == "A" else tie.team_b

    already = db.scalar(
        select(Player).where(Player.tie_id == TIE_ID, Player.team == team, Player.withdrawn == 1)
    )
    if already is not None:
        raise HTTPException(
            status_code=409,
            detail=f"team {team} already registered a withdrawal ({already.name}); at most one per team",
        )

    player = _player(db, TIE_ID, team, name)
    if player is None:
        raise HTTPException(status_code=404, detail=f"player {name!r} not found in team {team} lineup")

    player.withdrawn = 1
    player.withdrawn_at = _now()
    db.flush()

    # A started match keeps its lineup.  Only not-yet-started slots where this
    # player is the fielded player lose their occupant.
    vacancies: list[Slot] = []
    for slot in _all_slots(db, team):
        if slot.matchup.status != "scheduled":
            continue
        if slot.fielded_player_id != player.id:
            continue
        slot.fielded_player_id = None
        slot.vacated_player_id = player.id
        slot.vacated_at = _now()
        vacancies.append(slot)
    db.flush()

    vacancies.sort(key=lambda s: (s.matchup.match_no, s.slot_no))
    plan = _plan_replacement(db, team, vacancies) if vacancies else {}

    filled = []
    voided: list[int] = []
    if plan is None:
        affected = sorted({s.matchup.match_no for s in vacancies})
        for match in _matchups(db):
            if match.match_no in affected:
                match.status = "void"
                match.verdict_note = (
                    f"team {team} cannot fill all vacancies after {name}'s withdrawal; match withheld (待裁决)"
                )
                voided.append(match.match_no)
    else:
        now = _now()
        for slot in vacancies:
            slot.fielded_player_id = plan[slot.id]
            slot.replaced_at = now
            filled.append(
                {
                    "match_no": slot.matchup.match_no,
                    "slot_no": slot.slot_no,
                    "player": db.get(Player, plan[slot.id]).name,
                }
            )
    db.flush()

    return {
        "team": team,
        "team_name": team_name,
        "withdrawn": name,
        "vacancies": [
            {"match_no": s.matchup.match_no, "slot_no": s.slot_no} for s in vacancies
        ],
        "filled": filled,
        "voided_matches": voided,
        "matches": [match_view(m, True) for m in _matchups(db)],
    }


# ---------------------------------------------------------------------------
# play
# ---------------------------------------------------------------------------

def _validate_fielded(db, match: Matchup) -> None:
    """Defensive check that the match can actually be played."""
    for team in ("A", "B"):
        slots = [s for s in match.slots if s.team == team]
        expected = SLOTS_PER_MATCH[match.match_no]
        if len(slots) != expected:
            raise HTTPException(status_code=409, detail=f"team {team} lineup for match {match.match_no} is incomplete")
        fielded = [s.fielded_player_id for s in slots]
        if any(p is None for p in fielded):
            raise HTTPException(
                status_code=409, detail=f"team {team} still has an unfilled vacancy in match {match.match_no}"
            )
        if len(set(fielded)) != len(fielded):
            raise HTTPException(
                status_code=409, detail=f"team {team} has a duplicate player in match {match.match_no}"
            )

    # Constraints over all fielded players of the tie (matches 1..5).
    for team in ("A", "B"):
        appearances: dict[int, list[int]] = {}
        for slot in _all_slots(db, team):
            if slot.fielded_player_id is not None:
                appearances.setdefault(slot.fielded_player_id, []).append(slot.matchup.match_no)
        for player_id, nos in appearances.items():
            nos = sorted(set(nos))
            player = db.get(Player, player_id)
            if len(nos) > 2:
                raise HTTPException(
                    status_code=409,
                    detail=f"{player.name} would appear in {len(nos)} matches (max 2)",
                )
            for a, b in zip(nos, nos[1:]):
                if b == a + 1:
                    raise HTTPException(
                        status_code=409,
                        detail=f"{player.name} would play adjacent matches {a} and {b}",
                    )


def start_match(db, match_no: int) -> dict:
    tie = get_tie(db)
    if not is_locked(tie):
        raise HTTPException(status_code=409, detail="cannot start play before both lineups are sealed")

    match = db.scalar(select(Matchup).where(Matchup.tie_id == TIE_ID, Matchup.match_no == match_no))
    if match is None:
        raise HTTPException(status_code=404, detail=f"match {match_no} not found")
    if match.status == "live":
        raise HTTPException(status_code=409, detail=f"match {match_no} is already live")
    if match.status == "finished":
        raise HTTPException(status_code=409, detail=f"match {match_no} is already finished")
    if match.status == "void":
        raise HTTPException(
            status_code=409,
            detail=f"match {match_no} is withheld (待裁决) because a lineup shortage could not be filled",
        )

    earlier = [
        m
        for m in _matchups(db)
        if m.match_no < match_no and m.status in ("scheduled", "void")
    ]
    if earlier:
        blocked = earlier[0]
        reason = "待裁决 (withheld)" if blocked.status == "void" else "not started yet"
        raise HTTPException(
            status_code=409,
            detail=f"matches must start in order; match {blocked.match_no} is {reason}",
        )

    _validate_fielded(db, match)

    match.status = "live"
    match.started_at = _now()
    # Once play starts the lineups are final: both teams' lineups are sealed,
    # so nothing else can change a fielded player except a registered
    # withdrawal, which start_match has just been checked against.
    db.flush()
    return {"match_no": match_no, "status": match.status, "started_at": match.started_at}


def finish_match(db, match_no: int) -> dict:
    match = db.scalar(select(Matchup).where(Matchup.tie_id == TIE_ID, Matchup.match_no == match_no))
    if match is None:
        raise HTTPException(status_code=404, detail=f"match {match_no} not found")
    if match.status != "live":
        raise HTTPException(status_code=409, detail=f"match {match_no} is not live")
    match.status = "finished"
    match.finished_at = _now()
    db.flush()
    return {"match_no": match_no, "status": match.status, "finished_at": match.finished_at}


# ---------------------------------------------------------------------------
# demo reset
# ---------------------------------------------------------------------------

def reset_tie(db) -> None:
    """Remove everything except the tie row and reseed the five matches."""
    import os

    tie = get_tie(db)
    for match in _matchups(db):
        db.delete(match)
    db.flush()
    for player in db.scalars(select(Player).where(Player.tie_id == TIE_ID)):
        db.delete(player)
    db.flush()
    tie.team_a = os.getenv("TEAM_A", "Team A")
    tie.team_b = os.getenv("TEAM_B", "Team B")
    tie.status = "open"
    tie.sealed_a = 0
    tie.sealed_b = 0
    for no, kind in MATCH_KINDS.items():
        db.add(Matchup(tie_id=TIE_ID, match_no=no, kind=kind, status="scheduled"))
    db.flush()
