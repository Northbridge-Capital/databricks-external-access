"""The base of every value object the package returns."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class FrozenModel(BaseModel):
    """An immutable value object that rejects unknown fields, so a misspelled key fails."""

    model_config = ConfigDict(frozen=True, extra="forbid")
