"""Shared strict Pydantic v2 base model and contract exceptions."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

SUPPORTED_SCHEMA_VERSION: Literal[1] = 1


class UnsupportedSchemaVersionError(ValueError):
    """Raised when a contract declares an unsupported or missing schema_version."""

    code: str = "UNSUPPORTED_SCHEMA_VERSION"


class StrictBaseModel(BaseModel):
    """Base contract model enforcing recursive extra='forbid' and strict typing."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
