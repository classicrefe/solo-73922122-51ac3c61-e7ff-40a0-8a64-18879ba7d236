"""Pydantic request/response models for the tie API."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

TeamCode = Literal["A", "B"]


def _clean(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("player name must not be blank")
    return value


class SlotIn(BaseModel):
    """Starter (正选) and ordered substitutes (候补) for one position.

    ``slot_no`` is 1 for a singles position; for a doubles match use 1 and 2 to
    denote the two members of the pair.
    """

    model_config = ConfigDict(
        json_schema_extra={
            "example": {"slot_no": 1, "starter": "Alice", "substitutes": ["Amy", "Anna"]}
        }
    )

    slot_no: int = Field(..., ge=1, le=2)
    starter: str = Field(..., min_length=1, max_length=64)
    substitutes: list[str] = Field(default_factory=list, max_length=8)

    @field_validator("starter")
    @classmethod
    def _starter(cls, v: str) -> str:
        return _clean(v)

    @field_validator("substitutes")
    @classmethod
    def _subs(cls, v: list[str]) -> list[str]:
        return [_clean(s) for s in v]


class MatchLineupIn(BaseModel):
    match_no: int = Field(..., ge=1, le=5, description="1..5, played in this order (S, D, S, D, S)")
    slots: list[SlotIn] = Field(..., min_length=1, max_length=2)


class LineupIn(BaseModel):
    """A complete five-match lineup submitted seal."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "matches": [
                    {"match_no": 1, "slots": [{"slot_no": 1, "starter": "Alice", "substitutes": ["Amy"]}]},
                    {
                        "match_no": 2,
                        "slots": [
                            {"slot_no": 1, "starter": "Bob", "substitutes": ["Ben"]},
                            {"slot_no": 2, "starter": "Cara", "substitutes": ["Cid"]},
                        ],
                    },
                    {"match_no": 3, "slots": [{"slot_no": 1, "starter": "Dan", "substitutes": ["Dee"]}]},
                    {
                        "match_no": 4,
                        "slots": [
                            {"slot_no": 1, "starter": "Eve", "substitutes": ["Eli"]},
                            {"slot_no": 2, "starter": "Finn", "substitutes": ["Fay"]},
                        ],
                    },
                    {"match_no": 5, "slots": [{"slot_no": 1, "starter": "Gus", "substitutes": ["Gia"]}]},
                ]
            }
        }
    )

    matches: list[MatchLineupIn] = Field(..., min_length=5, max_length=5)


class WithdrawIn(BaseModel):
    player: str = Field(..., min_length=1, max_length=64)

    @field_validator("player")
    @classmethod
    def _name(cls, v: str) -> str:
        return _clean(v)


class ResultIn(BaseModel):
    """Register or correct a finished match's winner.

    ``expected_version`` is the match's ``result_version`` as returned by the
    latest query.  If another write has changed the result since then, the
    request is rejected and the stored result is left untouched.
    """

    model_config = ConfigDict(
        json_schema_extra={"example": {"winner": "A", "expected_version": 0}}
    )

    winner: TeamCode = Field(..., description="Match winner: A or B")
    expected_version: int = Field(
        ...,
        ge=0,
        description="result_version read from the match; stale values are rejected",
    )


class StartIn(BaseModel):
    match_no: int = Field(..., ge=1, le=5)


class FinishIn(BaseModel):
    match_no: int = Field(..., ge=1, le=5)
