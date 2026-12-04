"""Values shared by recognition availability queries and their adapters."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal


@dataclass(frozen=True, slots=True)
class AssetPresence:
    asset_ids: tuple[str, ...] = ()
    unknown: bool = False
    revision: int = 0


@dataclass(frozen=True, slots=True)
class RecognitionRestoreStatus:
    asset_id: str
    face: bool = False
    pet: bool = False


@dataclass(frozen=True, slots=True)
class IdentityAvailability:
    library_root: Path
    identity_key: str
    state: Literal["available", "empty", "unknown"]
    asset_ids: tuple[str, ...] = ()
    asset_revision: int = 0
    recognition_revision: int = 0
