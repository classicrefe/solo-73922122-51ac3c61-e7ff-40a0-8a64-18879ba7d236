"""FastAPI application: inter-school badminton team tie, one fixture in SQLite.

Open http://localhost:8000/docs for the interactive API and try the whole flow:
submit both lineups, seal them, register a withdrawal, then start matches.
"""

from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Path

from . import service
from .db import Database
from .schemas import LineupIn, ResultIn, WithdrawIn


def create_app(database: Database | None = None) -> FastAPI:
    db = database or Database()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        db.init()
        yield

    app = FastAPI(
        title="校际羽毛球团体赛交单 API",
        version="1.0.0",
        lifespan=lifespan,
        description=(
            "一场对阵，五场三胜制出场顺序：单打、双打、单打、双打、单打。\n\n"
            "- `PUT /api/lineups/{team}` 保存本队草稿；`POST /api/lineups/{team}/seal` 封单。\n"
            "- 双方封单前，只能凭 `X-Team` 请求头查看本队名单；双方封单后名单公开。\n"
            "- 封单后裁判可按场序开打（`/api/matches/{n}/start`）、登记每队至多一人退赛"
            "（`/api/teams/{team}/withdraw`）并自动按规则补位。\n"
            "- 完赛后登记胜方（`POST /api/matches/{n}/result`），可带版本更正"
            "（`PATCH /api/matches/{n}/result`）；`GET /api/tie` 返回各场胜方、成绩版本与"
            "可能的团体赛结局。胜队唯一时未开打的场暂停，改判后又恢复。\n"
            "- `X-Team` 取值为 `A` 或 `B`。"
        ),
    )
    app.state.db = db

    # ------------------------------------------------------------------ deps
    def read_session():
        with db.session() as session:
            yield session

    def write_session():
        with db.write_session() as session:
            yield session

    # scope="function" makes the generator's cleanup (commit/rollback) run
    # *before* the response is sent, so a client that receives 200 can
    # immediately read the committed result.
    WriteDB = Annotated[object, Depends(write_session, scope="function")]
    ReadDB = Annotated[object, Depends(read_session, scope="function")]

    def caller_team(x_team: Annotated[str | None, Header(description="Calling team: A or B")] = None) -> str | None:
        if x_team is None:
            return None
        x_team = x_team.strip().upper()
        if x_team not in ("A", "B"):
            raise HTTPException(status_code=400, detail="X-Team must be A or B")
        return x_team

    def assert_own_team(team: str, caller: str | None, *, public: bool) -> None:
        if public:
            return
        if caller is None:
            raise HTTPException(
                status_code=401,
                detail="X-Team header is required to view a lineup before both lineups are sealed",
            )
        if caller != team:
            raise HTTPException(status_code=403, detail="before both lineups are sealed you may only view your own")

    def assert_writer(team: str, caller: str | None) -> None:
        if caller is None:
            raise HTTPException(status_code=401, detail="X-Team header is required to submit a lineup")
        if caller != team:
            raise HTTPException(status_code=403, detail="you may only submit your own team's lineup")

    # ------------------------------------------------------------------ reads
    @app.get("/health", tags=["admin"], summary="Liveness probe")
    def health():
        return {"status": "ok"}

    @app.get("/api/tie", tags=["tie"], summary="Tie status and (once locked) both lineups")
    def get_tie(session: ReadDB, caller: Annotated[str | None, Depends(caller_team)]):
        return service.tie_view_for(session, caller)

    @app.get("/api/lineups/{team}", tags=["lineups"], summary="Read a team's lineup")
    def get_lineup(
        team: Annotated[str, Path(pattern="^[AB]$")],
        session: ReadDB,
        caller: Annotated[str | None, Depends(caller_team)],
    ):
        tie = service.get_tie(session)
        assert_own_team(team, caller, public=service.is_locked(tie))
        return {
            "team": team,
            "sealed": bool(getattr(tie, f"sealed_{team.lower()}")),
            "lineups_public": service.is_locked(tie),
            "matches": service.team_lineup_view(session, team),
        }

    # --------------------------------------------------------------- sealing
    @app.put("/api/lineups/{team}", tags=["lineups"], summary="Save a lineup draft (validated, not sealed)")
    def put_lineup(
        team: Annotated[str, Path(pattern="^[AB]$")],
        payload: LineupIn,
        session: WriteDB,
        caller: Annotated[str | None, Depends(caller_team)],
    ):
        assert_writer(team, caller)
        service.save_lineup(session, team, payload.matches)
        return {
            "team": team,
            "saved": True,
            "lineups_public": service.is_locked(service.get_tie(session)),
            "matches": service.team_lineup_view(session, team),
        }

    @app.post("/api/lineups/{team}/seal", tags=["lineups"], summary="Seal the lineup (封单，不可再改)")
    def seal_lineup(
        team: Annotated[str, Path(pattern="^[AB]$")],
        session: WriteDB,
        caller: Annotated[str | None, Depends(caller_team)],
        payload: LineupIn | None = None,
    ):
        assert_writer(team, caller)
        if payload is not None:
            service.save_lineup(session, team, payload.matches)
        return service.seal_lineup(session, team)

    # -------------------------------------------------------------- referee
    @app.post("/api/teams/{team}/withdraw", tags=["referee"], summary="Register a player withdrawal + auto-fill")
    def withdraw(
        team: Annotated[str, Path(pattern="^[AB]$")],
        payload: WithdrawIn,
        session: WriteDB,
    ):
        return service.withdraw_player(session, team, payload.player)

    @app.post("/api/matches/{match_no}/start", tags=["referee"], summary="Start a match in match order")
    def start(
        match_no: Annotated[int, Path(ge=1, le=5)],
        session: WriteDB,
    ):
        result = service.start_match(session, match_no)
        result["matches"], result["tie_decision"] = service.matches_with_decision(session)
        return result

    @app.post("/api/matches/{match_no}/finish", tags=["referee"], summary="Mark a live match finished")
    def finish(
        match_no: Annotated[int, Path(ge=1, le=5)],
        session: WriteDB,
    ):
        result = service.finish_match(session, match_no)
        result["matches"], result["tie_decision"] = service.matches_with_decision(session)
        return result

    @app.post(
        "/api/matches/{match_no}/result",
        tags=["referee"],
        summary="Register the winner of a finished match (登记胜方)",
    )
    def register_result(
        match_no: Annotated[int, Path(ge=1, le=5)],
        payload: ResultIn,
        session: WriteDB,
    ):
        return service.register_result(session, match_no, payload.winner, payload.expected_version)

    @app.patch(
        "/api/matches/{match_no}/result",
        tags=["referee"],
        summary="Correct a registered result (更正胜方，含旧库补录)",
    )
    def correct_result(
        match_no: Annotated[int, Path(ge=1, le=5)],
        payload: ResultIn,
        session: WriteDB,
    ):
        return service.correct_result(session, match_no, payload.winner, payload.expected_version)

    @app.post("/api/admin/reset", tags=["admin"], summary="Reset the tie (demo helper)")
    def reset(session: WriteDB):
        service.reset_tie(session)
        return service.tie_view(session, include_lineups=True)

    return app


app = create_app()
