"""Asset reads used by the composed recognition query service."""

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Protocol, runtime_checkable

from iPhoto.domain.recognition_availability import AssetPresence


@runtime_checkable
class ActiveAssetQueryPort(Protocol):
    def get_active_asset_ids(self, asset_ids: Iterable[str]) -> set[str]: ...
    def get_uncertain_asset_ids(self, asset_ids: Iterable[str]) -> set[str]: ...


class RecognitionAssetQueryPort(Protocol):
    def check_asset_presence(self, asset_ids: Iterable[str]) -> AssetPresence: ...
    def subscribe_asset_changes(self, callback: Callable[[], None]) -> None: ...
    def unsubscribe_asset_changes(self, callback: Callable[[], None]) -> None: ...
    def repair_recognition_thumbnail(self, path: Path) -> bool: ...
