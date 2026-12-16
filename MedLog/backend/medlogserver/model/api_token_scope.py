"""The stored scope of a managed API token (`user_auth.scope`): a preset, optionally limited to
selected studies. What a preset allows is decided in `access/resolver.py`."""

from dataclasses import dataclass
from enum import StrEnum
import json
from typing import FrozenSet, Optional
import uuid


class TokenPreset(StrEnum):
    FULL = "full"
    READ = "read"
    EXPORT = "export"


@dataclass(frozen=True)
class TokenScope:
    """`studies=None` means all studies, including future ones (stored as `["*"]`)."""

    preset: TokenPreset = TokenPreset.FULL
    studies: Optional[FrozenSet[uuid.UUID]] = None

    @classmethod
    def from_json(cls, data: Optional[dict]) -> Optional["TokenScope"]:
        """Parse the stored token scope. `None` or an empty value means no restriction."""
        if not data:
            return None
        preset = TokenPreset(data.get("preset", TokenPreset.FULL))
        studies_raw = data.get("studies", ["*"])
        if studies_raw is None or "*" in studies_raw:
            studies = None
        else:
            studies = frozenset(uuid.UUID(str(value)) for value in studies_raw)
        return cls(preset=preset, studies=studies)

    def to_json(self) -> dict:
        return {
            "preset": str(self.preset),
            "studies": ["*"]
            if self.studies is None
            else sorted(str(value) for value in self.studies),
        }

    @classmethod
    def from_stored(cls, stored: Optional[str]) -> Optional["TokenScope"]:
        """Parse the `user_auth.scope` column. `None` means no restriction. Raises
        `ValueError` for a value that is not a token scope."""
        if not stored:
            return None
        try:
            return cls.from_json(json.loads(stored))
        except (TypeError, AttributeError) as error:
            # a JSON value of the wrong shape, e.g. a list
            raise ValueError(f"not a token scope: {stored!r}") from error

    def to_stored(self) -> str:
        return json.dumps(self.to_json())

    def to_audit_details(self) -> dict:
        """`study_ids` is `None` for all studies."""
        return {
            "preset": str(self.preset),
            "study_ids": None
            if self.studies is None
            else sorted(str(value) for value in self.studies),
        }

    def is_unrestricted(self) -> bool:
        return self.preset == TokenPreset.FULL and self.studies is None
