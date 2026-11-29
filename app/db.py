"""Database setup and ORM models for the team badminton tie API.

The service stores a single tie (fixture between two teams).  Every mutation
takes a SQLite ``BEGIN IMMEDIATE`` write lock before reading any state, so
concurrent requests (notably a withdrawal racing a match start) are applied one
after another, each seeing the state committed by the previous one.
"""

import os
from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    create_engine,
    event,
    text,
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

Base = declarative_base()

TIE_ID = 1
# Match order: singles, doubles, singles, doubles, singles.
MATCH_KINDS = ["singles", "doubles", "singles", "doubles", "singles"]
TEAMS = ("A", "B")


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Tie(Base):
    __tablename__ = "ties"

    id = Column(Integer, primary_key=True)
    team_a = Column(String(64), nullable=False)
    team_b = Column(String(64), nullable=False)
    # open (at least one lineup not sealed) -> locked (both sealed).
    status = Column(String(16), nullable=False, default="open")
    sealed_a = Column(Integer, nullable=False, default=0)
    sealed_b = Column(Integer, nullable=False, default=0)
    created_at = Column(String(32), nullable=False)

    matchups = relationship("Matchup", back_populates="tie", cascade="all, delete-orphan")
    players = relationship("Player", back_populates="tie", cascade="all, delete-orphan")


class Player(Base):
    __tablename__ = "players"
    __table_args__ = (UniqueConstraint("tie_id", "team", "name", name="uq_player_team_name"),)

    id = Column(Integer, primary_key=True)
    tie_id = Column(Integer, ForeignKey("ties.id", ondelete="CASCADE"), nullable=False, index=True)
    team = Column(String(1), nullable=False)
    name = Column(String(64), nullable=False)
    # Withdrawn players stay for audit but can never be fielded again.
    withdrawn = Column(Integer, nullable=False, default=0)
    withdrawn_at = Column(String(32), nullable=True)

    tie = relationship("Tie", back_populates="players")


class Matchup(Base):
    __tablename__ = "matchups"
    __table_args__ = (UniqueConstraint("tie_id", "match_no", name="uq_matchup_no"),)

    id = Column(Integer, primary_key=True)
    tie_id = Column(Integer, ForeignKey("ties.id", ondelete="CASCADE"), nullable=False, index=True)
    # 1..5; matches are played in this order.
    match_no = Column(Integer, nullable=False)
    kind = Column(String(16), nullable=False)
    # scheduled -> live -> finished.
    # void = 待裁决: withheld because a shortage could not be filled.
    # paused = 已暂停: the team tie is already decided by registered results, so
    #          this not-yet-started match is no longer played.  If a later
    #          correction makes the winner ambiguous again it returns to
    #          scheduled.
    status = Column(String(16), nullable=False, default="scheduled")
    verdict_note = Column(String(255), nullable=True)
    started_at = Column(String(32), nullable=True)
    finished_at = Column(String(32), nullable=True)
    # Registered winner ("A"/"B").  NULL means the result has not been
    # registered; for outcome calculations such a match is treated as winnable
    # by either team.  Legacy databases may have finished matches with NULL.
    winner_team = Column(String(1), nullable=True)
    # Optimistic concurrency token for the registered result.  Every
    # registration/correction must send the version it read back and the value
    # is incremented on success, so a stale writer is rejected.
    result_version = Column(Integer, nullable=False, default=0, server_default="0")

    tie = relationship("Tie", back_populates="matchups")
    slots = relationship("Slot", back_populates="matchup", cascade="all, delete-orphan")


class Slot(Base):
    """One side (team) of one match.

    ``slot_no`` 1/2 denotes the single player of a singles match or the two
    members of a doubles side.  Declared picks live in ``picks``; the player
    actually fielded is ``fielded_player_id`` so a replacement can be recorded
    without losing the originally submitted order.
    """

    __tablename__ = "slots"
    __table_args__ = (
        UniqueConstraint("matchup_id", "team", "slot_no", name="uq_slot_match_team_pos"),
        CheckConstraint("slot_no IN (1, 2)", name="ck_slot_no"),
    )

    id = Column(Integer, primary_key=True)
    matchup_id = Column(Integer, ForeignKey("matchups.id", ondelete="CASCADE"), nullable=False, index=True)
    team = Column(String(1), nullable=False)
    slot_no = Column(Integer, nullable=False)
    fielded_player_id = Column(Integer, ForeignKey("players.id"), nullable=True)
    vacated_player_id = Column(Integer, ForeignKey("players.id"), nullable=True)
    vacated_at = Column(String(32), nullable=True)
    replaced_at = Column(String(32), nullable=True)

    matchup = relationship("Matchup", back_populates="slots")
    fielded_player = relationship("Player", foreign_keys=[fielded_player_id])
    vacated_player = relationship("Player", foreign_keys=[vacated_player_id])
    picks = relationship(
        "Pick",
        back_populates="slot",
        cascade="all, delete-orphan",
        order_by="Pick.rank",
    )


class Pick(Base):
    """A declared player for a slot.  rank 1 = starter (正选), >=2 = substitutes."""

    __tablename__ = "picks"
    __table_args__ = (
        UniqueConstraint("slot_id", "rank", name="uq_pick_slot_rank"),
        UniqueConstraint("slot_id", "player_id", name="uq_pick_slot_player"),
    )

    id = Column(Integer, primary_key=True)
    slot_id = Column(Integer, ForeignKey("slots.id", ondelete="CASCADE"), nullable=False, index=True)
    player_id = Column(Integer, ForeignKey("players.id", ondelete="CASCADE"), nullable=False)
    rank = Column(Integer, nullable=False)

    slot = relationship("Slot", back_populates="picks")
    player = relationship("Player")


class Database:
    """Owns the engine/session factory so tests can use isolated databases."""

    def __init__(self, url: str | None = None):
        self.url = url or os.getenv("DATABASE_URL", "sqlite:///./data/tie.db")
        connect_args = {}
        if self.url.startswith("sqlite"):
            connect_args = {"check_same_thread": False, "timeout": 30}
            # sqlite:///relative/path or sqlite:////absolute/path
            if "sqlite:///" in self.url:
                path = self.url.split("sqlite:///", 1)[1]
                if path and path != ":memory:":
                    directory = os.path.dirname(path)
                    if directory:
                        os.makedirs(directory, exist_ok=True)
        self.engine = create_engine(self.url, connect_args=connect_args)

        if self.url.startswith("sqlite"):

            @event.listens_for(self.engine, "connect")
            def _sqlite_pragmas(dbapi_conn, _record):
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA foreign_keys=ON")
                # WAL lets readers proceed while a write transaction is open.
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA busy_timeout=30000")
                cur.close()

        self.SessionLocal = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)

    @contextmanager
    def session(self):
        s = self.SessionLocal()
        try:
            yield s
        finally:
            s.close()

    @contextmanager
    def write_session(self):
        """Session whose first statement acquires SQLite's RESERVED write lock.

        The lock is taken before any state is read, so a request that loses a
        race always observes the winning request's committed result.
        """
        s = self.SessionLocal()
        try:
            s.execute(text("BEGIN IMMEDIATE"))
            yield s
            s.commit()
        except BaseException:
            s.rollback()
            raise
        finally:
            s.close()

    def init(self) -> None:
        """Create tables, apply lightweight migrations, seed the tie."""
        Base.metadata.create_all(bind=self.engine)
        self._migrate()
        with self.session() as db:
            if db.get(Tie, TIE_ID) is not None:
                return
            tie = Tie(
                id=TIE_ID,
                team_a=os.getenv("TEAM_A", "Team A"),
                team_b=os.getenv("TEAM_B", "Team B"),
                status="open",
                sealed_a=0,
                sealed_b=0,
                created_at=utcnow(),
            )
            db.add(tie)
            db.flush()
            for idx, kind in enumerate(MATCH_KINDS, start=1):
                db.add(Matchup(tie_id=TIE_ID, match_no=idx, kind=kind, status="scheduled"))
            db.commit()

    def _migrate(self) -> None:
        """Add columns introduced after the original schema to old databases.

        Kept deliberately small: the project ships a single SQLite file and only
        needs additive changes.  ``create_all`` never alters existing tables, so
        an old database that predates result registration would otherwise lack
        the winner/version columns.
        """
        with self.engine.begin() as conn:
            existing = {
                row[1] for row in conn.exec_driver_sql("PRAGMA table_info(matchups)")
            }
            if not existing:  # pragma: no cover - create_all always made it
                return
            if "winner_team" not in existing:
                conn.exec_driver_sql("ALTER TABLE matchups ADD COLUMN winner_team VARCHAR(1)")
            if "result_version" not in existing:
                conn.exec_driver_sql(
                    "ALTER TABLE matchups ADD COLUMN result_version INTEGER NOT NULL DEFAULT 0"
                )
