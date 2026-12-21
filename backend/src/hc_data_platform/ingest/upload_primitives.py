"""Shared pure-contract multipart upload types and validators."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

MAX_MULTIPART_PARTS = 10_000

PartNumber = Annotated[int, Field(ge=1, le=MAX_MULTIPART_PARTS)]
Etag = Annotated[str, StringConstraints(min_length=1, max_length=512)]
PartUrl = Annotated[str, StringConstraints(min_length=1, max_length=8192)]


class CompletedPart(BaseModel):
    part_number: PartNumber
    etag: Etag


class PartAuthorization(BaseModel):
    part_number: PartNumber
    url: str
    expires_at: datetime


def validate_part_numbers(
    numbers: Sequence[int], *, field_name: str = "part_numbers"
) -> None:
    """Enforce strictly ascending unique 1..10_000 multipart part numbers."""

    if list(numbers) != sorted(numbers) or len(numbers) != len(set(numbers)):
        raise ValueError(f"{field_name} must be unique and ascending")
    if any(not 1 <= value <= MAX_MULTIPART_PARTS for value in numbers):
        raise ValueError(f"{field_name} must be between 1 and {MAX_MULTIPART_PARTS}")
