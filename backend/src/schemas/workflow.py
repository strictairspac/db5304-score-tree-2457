from typing import Any

from pydantic import BaseModel, Field


class LoginForm(BaseModel):
    username: str = Field(min_length=1, max_length=40)
    password: str = Field(min_length=1, max_length=128)


class CaseForm(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    payload: dict[str, Any]


class ReviewForm(BaseModel):
    note: str = Field(min_length=1, max_length=500)


class ReconForm(BaseModel):
    title: str = Field(default='', max_length=120)
    base_case_id: int
    target_case_id: int
    segment_width: int = Field(ge=1, le=10_000)
    segment_budget: int | None = Field(default=None, ge=1, le=10_000)
