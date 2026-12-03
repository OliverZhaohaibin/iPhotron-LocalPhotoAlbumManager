"""Main People dashboard widget."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QRunnable, Qt, QThread, QThreadPool, QTimer, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from iPhoto.application.services.recognition_merge_service import (
    IdentityMergeFailure,
    IdentityMergeOutcome,
    IdentityMergeRefreshPolicy,
    IdentityRef,
)
from iPhoto.gui.i18n import tr
from iPhoto.gui.services.pinned_items_service import PinnedItemsService
from iPhoto.people.repository import PeopleGroupSummary, PersonSummary
from iPhoto.people.status import FaceScanMessage
from iPhoto.pets.records import PetSummary
from iPhoto.pets.status import PetScanMessage

from ..menus.core import MenuActionSpec, MenuContext, populate_menu
from ..menus.style import apply_menu_style
from . import dialogs
from .people_dashboard_board import GroupBoard, IdentityBoard
from .people_dashboard_cards import GroupCard, IdentityCard, PeopleCard, PetCard
from .people_dashboard_dialogs import GroupPeopleDialog, MergeConfirmDialog
from .people_dashboard_shared import (
    _resolve_dashboard_dark_mode,
    configure_people_cover_cache,
)
from .people_dashboard_status import scan_status_details, scan_status_text

logger = logging.getLogger(__name__)
_LOCKED_RETRY_INTERVAL_MS = 1500

if TYPE_CHECKING:
    from iPhoto.people.service import PeopleService
    from iPhoto.pets.service import PetService


def _people_service(library_root: Path | None = None) -> PeopleService:
    from iPhoto.people.service import PeopleService

    return PeopleService(library_root)


def _pet_service(library_root: Path | None = None) -> PetService:
    from iPhoto.pets.service import PetService

    return PetService(library_root)


@dataclass(frozen=True)
class _IdentityChoice:
    person_id: str
    name: str | None
    thumbnail_path: Path | None
    face_count: int
    is_hidden: bool


class _PeopleDashboardLoaderSignals(QObject):
    loaded = Signal(int, int, bool, list, list, list, int, int, object, tuple)
    failed = Signal(int, int, object, bool)


class _PeopleDashboardLoaderWorker(QRunnable):
    def __init__(
        self,
        *,
        generation: int,
        index_version: int,
        people_service: PeopleService,
        pet_service: PetService,
        query_service: object | None = None,
        status_message: FaceScanMessage | None,
        show_hidden_people: bool,
        signals: _PeopleDashboardLoaderSignals,
    ) -> None:
        super().__init__()
        self._generation = generation
        self._index_version = index_version
        self._people_service = people_service
        self._pet_service = pet_service
        self._query_service = query_service
        self._status_message = status_message
        self._show_hidden_people = bool(show_hidden_people)
        self._signals = signals

    def run(self) -> None:
        try:
            self._run()
        except sqlite3.OperationalError as exc:
            locked = "database is locked" in str(exc).lower()
            if locked:
                logger.info("People & Pets dashboard load deferred while SQLite DB is locked")
            else:
                logger.exception("People & Pets dashboard load failed due to SQLite error")
            self._signals.failed.emit(self._generation, self._index_version, exc, locked)
        except Exception as exc:
            logger.exception("People & Pets dashboard load failed")
            self._signals.failed.emit(self._generation, self._index_version, exc, False)

    def _run(self) -> None:
        if self._people_service.library_root() is None:
            self._signals.loaded.emit(
                self._generation,
                self._index_version,
                False,
                [],
                [],
                [],
                0,
                0,
                self._status_message,
                (),
            )
            return
        if self._query_service is not None:
            snapshot = self._query_service.load_dashboard(self._show_hidden_people)
            summaries = list(snapshot.people)
            groups = list(snapshot.groups)
            pet_summaries = list(snapshot.pets)
            pending = snapshot.pending_people
            pet_pending = snapshot.pending_pets
            identity_order = snapshot.identity_order
        else:
            pet_summaries, pet_pending = self._pet_service.load_dashboard(
                include_hidden=self._show_hidden_people
            )
            summaries, groups, pending = self._people_service.load_dashboard(
                include_hidden=self._show_hidden_people
            )
            identity_order = self._people_service.get_identity_card_order()
        self._signals.loaded.emit(
            self._generation,
            self._index_version,
            True,
            summaries,
            groups,
            pet_summaries,
            pending,
            pet_pending,
            self._status_message,
            identity_order,
        )


class _UnboundRecognitionMergeService:
    def merge(self, source: object, target: object) -> IdentityMergeOutcome:
        return IdentityMergeOutcome(
            False,
            IdentityRef.parse(source),
            IdentityRef.parse(target),
            IdentityMergeFailure.RECOVERY_PENDING,
        )


class PeopleDashboardWidget(QWidget):
    clusterActivated = Signal(str)  # noqa: N815
    groupActivated = Signal(str)  # noqa: N815
    petActivated = Signal(str)  # noqa: N815
    firstViewportReady = Signal(int)  # noqa: N815

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._service = _people_service()
        self._pet_service = _pet_service()
        self._merge_service: object = _UnboundRecognitionMergeService()
        self._query_service: object | None = None
        self._pinned_service: PinnedItemsService | None = None
        self._status_message: FaceScanMessage | None = None
        self._pet_status_message: PetScanMessage | None = None
        self._models_installing = False
        self._summaries: list[PersonSummary] = []
        self._groups: list[PeopleGroupSummary] = []
        self._pet_summaries: list[PetSummary] = []
        self._identity_order: tuple[str, ...] = ()
        self._cards: dict[str, PeopleCard] = {}
        self._group_cards: dict[str, GroupCard] = {}
        self._pet_cards: dict[str, PetCard] = {}
        self._load_generation = 0
        self._loading = False
        self._load_failure_retryable: bool | None = None
        self._last_pending_faces = 0
        self._last_pending_pets = 0
        self._index_version = 0
        self._loaded_index_version = -1
        self._pending_index_refresh = False
        self._pending_immediate_refresh = False
        self._current_library_root: Path | None = None
        self._cards_library_root: Path | None = None
        self._show_hidden_people = False
        self._load_signals = _PeopleDashboardLoaderSignals()
        self._load_signals.loaded.connect(self._on_load_completed)
        self._load_signals.failed.connect(self._on_load_failed)
        self._load_pool = QThreadPool(self)
        self._load_pool.setMaxThreadCount(1)
        self._load_pool.setThreadPriority(QThread.Priority.NormalPriority)
        self._card_build_generation = 0
        self._first_viewport_emitted_generation = -1
        self._pending_card_specs: list[
            tuple[int, PeopleGroupSummary | PersonSummary | PetSummary]
        ] = []
        self._card_build_timer = QTimer(self)
        self._card_build_timer.setSingleShot(True)
        self._card_build_timer.setInterval(0)
        self._card_build_timer.timeout.connect(self._build_next_card_batch)
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(500)
        self._refresh_timer.timeout.connect(self._flush_pending_refresh)

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 18)
        root.setSpacing(12)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)

        self._title = QLabel()
        self._title.setStyleSheet("color: #111111; font-size: 18px; font-weight: 700;")

        self._refresh_button = QToolButton()
        self._refresh_button.setAutoRaise(True)
        self._refresh_button.setStyleSheet("""
            QToolButton {
                border: none;
                color: #356CB4;
                font-size: 15px;
                font-weight: 600;
                padding: 6px 10px;
            }
            """)
        self._refresh_button.clicked.connect(self.reload)

        header.addWidget(self._title)
        header.addStretch(1)
        header.addWidget(self._refresh_button)
        root.addLayout(header)

        self._message = QLabel()
        self._message.setWordWrap(True)
        self._message.setStyleSheet("color: #63739A; font-size: 13px;")
        root.addWidget(self._message)

        self._empty = QLabel()
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty.setWordWrap(True)
        self._empty.setStyleSheet("""
            QLabel {
                padding: 32px;
                border: 1px dashed rgba(16, 24, 40, 0.14);
                border-radius: 24px;
                color: #667085;
                background: rgba(255, 255, 255, 0.72);
            }
            """)
        root.addWidget(self._empty)

        self._scroll = QScrollArea()
        self._scroll.setObjectName("PeopleScrollArea")
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setStyleSheet("#PeopleScrollArea { background: transparent; border: none; }")
        self._scroll.verticalScrollBar().valueChanged.connect(self._on_scroll_activity)
        self._scroll.hide()
        root.addWidget(self._scroll, 1)

        self._content = QWidget()
        self._content.setStyleSheet("background: transparent;")
        self._content_layout = QVBoxLayout(self._content)
        self._content_layout.setContentsMargins(0, 0, 0, 0)
        self._content_layout.setSpacing(22)

        self._groups_section = QWidget()
        self._groups_section.setStyleSheet("background: transparent;")
        groups_layout = QVBoxLayout(self._groups_section)
        groups_layout.setContentsMargins(0, 0, 0, 0)
        groups_layout.setSpacing(10)

        self._groups_title = QLabel()
        self._groups_title.setStyleSheet("color: #111111; font-size: 18px; font-weight: 800;")
        groups_layout.addWidget(self._groups_title)

        self._groups_host = QWidget()
        self._groups_host.setStyleSheet("background: transparent;")
        self._groups_layout = QVBoxLayout(self._groups_host)
        self._groups_layout.setContentsMargins(0, 0, 0, 0)
        self._groups_layout.setSpacing(0)
        self._groups_board = GroupBoard()
        self._groups_board.orderChanged.connect(self._persist_group_order)
        self._groups_layout.addWidget(self._groups_board)
        groups_layout.addWidget(self._groups_host)
        self._content_layout.addWidget(self._groups_section)

        self._people_title = QLabel()
        self._people_title.setStyleSheet("color: #111111; font-size: 18px; font-weight: 800;")
        self._content_layout.addWidget(self._people_title)

        self._board = IdentityBoard()
        self._board.mergeRequested.connect(self._merge_cluster_pair)
        self._board.orderChanged.connect(self._persist_identity_order)
        self._content_layout.addWidget(self._board)
        self._content_layout.addStretch(1)
        self._scroll.setWidget(self._content)
        self._show_hidden_people = self._load_show_hidden_people_setting()
        self.retranslate_ui()
        self._apply_theme_styles()

    def set_people_service(self, service: PeopleService | None) -> None:
        self._service = service or _people_service()
        self._merge_service = _UnboundRecognitionMergeService()
        self._current_library_root = self._service.library_root()
        configure_people_cover_cache(self._current_library_root)
        self.reload()

    def set_pet_service(self, service: PetService | None) -> None:
        self._pet_service = service or _pet_service()
        self._merge_service = _UnboundRecognitionMergeService()
        self.reload(preserve_content=bool(self._summaries or self._pet_summaries or self._groups))

    def set_services(
        self,
        people_service: PeopleService | None,
        pet_service: PetService | None,
        pinned_service: PinnedItemsService | None = None,
        *,
        query_service: object | None = None,
        merge_service: object | None = None,
        reload: bool = True,
    ) -> None:
        """Atomically bind the dashboard domain and schedule at most one load."""

        self._service = people_service or _people_service()
        self._pet_service = pet_service or _pet_service()
        self._merge_service = merge_service or _UnboundRecognitionMergeService()
        self._pinned_service = pinned_service
        self._query_service = query_service
        from .people_dashboard_shared import people_cover_cache

        people_cover_cache().set_source_repairer(getattr(query_service, "repair_cover_thumbnail", None))
        self._current_library_root = self._service.library_root()
        configure_people_cover_cache(self._current_library_root)
        if reload:
            has_cards = bool(self._summaries or self._pet_summaries or self._groups)
            self.reload(
                preserve_content=has_cards and self._cards_library_root == self._current_library_root
            )

    def apply_snapshot(
        self,
        *,
        library_root: Path | None,
        summaries: list[PersonSummary],
        groups: list[PeopleGroupSummary],
        pet_summaries: list[PetSummary],
        pending: int,
        pet_pending: int,
        status_message: FaceScanMessage | None = None,
        index_version: int = 0,
        identity_order: tuple[str, ...] = (),
    ) -> bool:
        """Apply a generation-checked immutable dashboard warmup result."""

        if library_root != self._current_library_root:
            return False
        self._load_generation += 1
        self._index_version = max(self._index_version, int(index_version))
        self._on_load_completed(
            self._load_generation,
            int(index_version),
            library_root is not None,
            list(summaries),
            list(groups),
            list(pet_summaries),
            int(pending),
            int(pet_pending),
            status_message,
            identity_order,
        )
        return True

    def set_library_root(self, library_root: Path | None) -> None:
        service_matches_root = self._service.library_root() == library_root
        service_has_asset_boundary = (
            library_root is None or self._service.asset_repository is not None
        )
        if (
            self._current_library_root == library_root
            and service_matches_root
            and service_has_asset_boundary
        ):
            return
        self._current_library_root = library_root
        self._service = _people_service(library_root)
        self._pet_service = _pet_service(library_root)
        self._query_service = None
        configure_people_cover_cache(library_root)
        self.reload()

    def set_pinned_service(self, service: PinnedItemsService | None) -> None:
        self._pinned_service = service

    def set_show_hidden_people(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self._show_hidden_people == enabled:
            return
        self._show_hidden_people = enabled
        self.reload(preserve_content=bool(self._summaries or self._pet_summaries or self._groups))

    def build_cluster_query(self, person_id: str):
        return self._service.build_cluster_query(person_id)

    def build_group_query(self, group_id: str):
        return self._service.build_group_query(group_id)

    def build_pet_query(self, pet_id: str):
        return self._pet_service.build_pet_query(pet_id)

    def set_status_message(self, message: FaceScanMessage | None) -> None:
        self._status_message = message or None
        self._update_status_labels()

    def set_pet_status_message(self, message: PetScanMessage | None) -> None:
        self._pet_status_message = message or None
        self._update_status_labels()

    def set_models_installing(self, installing: bool) -> None:
        self._models_installing = bool(installing)
        self._update_status_labels()

    def retranslate_ui(self) -> None:
        self._title.setText(tr("PeopleDashboard", "People & Pets"))
        self._refresh_button.setText(tr("PeopleDashboard", "Refresh"))
        self._groups_title.setText(tr("PeopleDashboard", "Groups"))
        self._people_title.setText(tr("PeopleDashboard", "People & Pets"))
        self._update_status_labels()

    def request_immediate_index_refresh(self) -> None:
        self._index_version += 1
        self._load_generation += 1
        self._loading = False
        self._pending_index_refresh = True
        self._pending_immediate_refresh = True
        if self.isVisible():
            self._refresh_timer.start(0)

    def schedule_index_refresh(self) -> None:
        self._index_version += 1
        if not self.isVisible():
            self._pending_index_refresh = True
            return
        self._pending_index_refresh = True
        if not self._refresh_timer.isActive():
            self._refresh_timer.start()

    def reload(self, *, preserve_content: bool = False) -> None:
        self._load_generation += 1
        generation = self._load_generation
        index_version = self._index_version
        self._loading = True
        self._load_failure_retryable = None
        library_root = self._service.library_root()
        if library_root is None:
            self._loading = False
            self._last_pending_faces = 0
            self._last_pending_pets = 0
            self._loaded_index_version = index_version
            self._set_unbound_message()
            self._empty.show()
            self._scroll.hide()
            return

        if not preserve_content or not (self._summaries or self._pet_summaries or self._groups):
            self._set_loading_message()
            self._empty.show()
            self._scroll.hide()

        worker = _PeopleDashboardLoaderWorker(
            generation=generation,
            index_version=index_version,
            people_service=self._service,
            pet_service=self._pet_service,
            query_service=self._query_service,
            status_message=self._status_message,
            show_hidden_people=self._show_hidden_people,
            signals=self._load_signals,
        )
        self._load_pool.start(worker)

    def _invalidate_query_cache(self) -> None:
        invalidate = getattr(self._query_service, "invalidate", None)
        if callable(invalidate):
            invalidate()

    def _reload_after_mutation(self, *, preserve_content: bool) -> None:
        self._invalidate_query_cache()
        self.reload(preserve_content=preserve_content)

    def _on_load_completed(
        self,
        generation: int,
        index_version: int,
        is_bound: bool,
        summaries: list[PersonSummary],
        groups: list[PeopleGroupSummary],
        pet_summaries: list[PetSummary],
        pending: int,
        pet_pending: int,
        status_message: FaceScanMessage | None,
        identity_order: tuple[str, ...] = (),
    ) -> None:
        if generation != self._load_generation:
            return
        # An index refresh can overtake a queued result from this loader generation.
        if index_version < self._index_version:
            self._loading = False
            self._pending_index_refresh = True
            if self.isVisible():
                self._schedule_visible_refresh()
            return
        if self._board.is_dragging and self._cards_library_root == self._current_library_root:
            self._loading = False
            self._pending_index_refresh = True
            self._schedule_visible_refresh()
            return
        had_pending_cards = bool(self._pending_card_specs)
        self._card_build_generation += 1
        self._card_build_timer.stop()
        self._pending_card_specs.clear()
        self._loading = False
        self._load_failure_retryable = None
        if not is_bound:
            self._loaded_index_version = index_version
            self._last_pending_faces = 0
            self._last_pending_pets = 0
            self._set_unbound_message()
            self._empty.show()
            self._scroll.hide()
            self._emit_first_viewport_ready()
            return

        next_summaries = list(summaries)
        next_groups = list(groups)
        next_pet_summaries = list(pet_summaries)
        cards_changed = (
            self._cards_library_root != self._current_library_root
            or had_pending_cards
            or next_summaries != self._summaries
            or next_groups != self._groups
            or next_pet_summaries != self._pet_summaries
            or identity_order != self._identity_order
        )
        self._cards_library_root = self._current_library_root
        self._summaries = next_summaries
        self._groups = next_groups
        self._pet_summaries = next_pet_summaries
        self._identity_order = identity_order
        self._last_pending_faces = int(pending)
        self._last_pending_pets = int(pet_pending)
        self._loaded_index_version = index_version
        self._pending_index_refresh = False
        self._pending_immediate_refresh = False

        if self._summaries or self._pet_summaries:
            self._set_populated_message()
            self._empty.hide()
            self._scroll.show()
            if cards_changed:
                self._begin_incremental_population()
            else:
                self._emit_first_viewport_ready()
            return

        # Both scan states arrive independently. A dashboard snapshot must never
        # replay a warning that was cleared while its SQL read was in flight.
        self._set_empty_status_labels()
        self._empty.show()
        self._scroll.hide()
        self._clear_group_cards()
        self._clear_cards()
        self._emit_first_viewport_ready()

        if self._loaded_index_version < self._index_version:
            self._schedule_visible_refresh()

    def _on_load_failed(
        self,
        generation: int,
        index_version: int,
        _error: object,
        retryable: bool,
    ) -> None:
        if generation != self._load_generation:
            return
        if index_version < self._index_version:
            self._loading = False
            self._pending_index_refresh = True
            if self.isVisible():
                self._schedule_visible_refresh()
            return
        self._loading = False
        self._load_failure_retryable = retryable
        self._set_load_failure_message(retryable)
        if retryable:
            self._pending_index_refresh = True
            if not self._summaries and not self._pet_summaries and not self._groups:
                self._empty.show()
                self._scroll.hide()
            if self.isVisible():
                self._refresh_timer.start(_LOCKED_RETRY_INTERVAL_MS)
            return

        self._loaded_index_version = index_version
        if not self._summaries and not self._pet_summaries and not self._groups:
            self._empty.show()
            self._scroll.hide()
        self._emit_first_viewport_ready()

    def _populate_groups(self) -> None:
        self._clear_group_cards()
        if not self._groups:
            self._groups_section.hide()
            return

        self._groups_section.show()
        cards: list[GroupCard] = []
        for index, summary in enumerate(self._groups):
            card = GroupCard(
                board=self._groups_board,
                summary=summary,
                seed_index=index,
            )
            card.activated.connect(self.groupActivated.emit)
            card.menuRequested.connect(self._show_group_menu)
            self._group_cards[summary.group_id] = card
            cards.append(card)
        self._groups_board.set_cards(cards)
        for card in cards:
            card.load_cover_artwork()
        self._groups_host.updateGeometry()

    def _ordered_identity_summaries(self) -> dict[str, PersonSummary | PetSummary]:
        people = {f"person:{summary.person_id}": summary for summary in self._summaries}
        pets = {f"pet:{summary.pet_id}": summary for summary in self._pet_summaries}
        summaries = people | pets
        default_order = sorted(
            summaries,
            key=lambda key: (-summaries[key].asset_count, summaries[key].created_at, key),
        )
        # Keep the relative People order from existing libraries when placing pets among them.
        legacy_people_order = iter(people)
        default_order = [next(legacy_people_order) if key in people else key for key in default_order]

        saved_order = [key for key in self._identity_order if key in summaries]
        saved_keys = set(saved_order)
        saved_slots = iter(saved_order)
        order = [next(saved_slots) if key in saved_keys else key for key in default_order]
        return {key: summaries[key] for key in order}

    def _create_identity_card(self, summary: PersonSummary | PetSummary, index: int) -> IdentityCard:
        card: IdentityCard
        if isinstance(summary, PersonSummary):
            card = PeopleCard(board=self._board, summary=summary, seed_index=index)
            card.activated.connect(self.clusterActivated.emit)
            self._cards[summary.person_id] = card
        else:
            card = PetCard(board=self._board, summary=summary, seed_index=index)
            card.activated.connect(self.petActivated.emit)
            self._pet_cards[summary.pet_id] = card
        card.menuRequested.connect(self._show_card_menu)
        return card

    def _populate_cards(self) -> None:
        self._cards.clear()
        self._pet_cards.clear()
        cards = [
            self._create_identity_card(summary, index)
            for index, summary in enumerate(self._ordered_identity_summaries().values())
        ]
        self._board.set_cards(cards)
        for card in cards:
            card.load_cover_artwork()

    def _begin_incremental_population(self) -> None:
        """Build the visible card batch now and yield between later batches."""

        self._card_build_timer.stop()
        self._pending_card_specs.clear()
        self._clear_group_cards()
        self._clear_cards()
        if self._groups:
            self._groups_section.show()
        else:
            self._groups_section.hide()
        self._pending_card_specs.extend(enumerate(self._groups))
        self._pending_card_specs.extend(enumerate(self._ordered_identity_summaries().values()))
        self._build_next_card_batch()

    def _build_next_card_batch(self) -> None:
        batch = self._pending_card_specs[:12]
        del self._pending_card_specs[:12]
        group_cards: list[GroupCard] = []
        identity_cards: list[IdentityCard] = []
        for index, summary in batch:
            if isinstance(summary, PeopleGroupSummary):
                card = GroupCard(
                    board=self._groups_board,
                    summary=summary,
                    seed_index=index,
                )
                card.activated.connect(self.groupActivated.emit)
                card.menuRequested.connect(self._show_group_menu)
                self._group_cards[summary.group_id] = card
                group_cards.append(card)
            else:
                identity_cards.append(self._create_identity_card(summary, index))
        self._groups_board.append_cards(group_cards)
        self._board.append_cards(identity_cards)
        for card in (*group_cards, *identity_cards):
            card.load_cover_artwork()
        if batch:
            self._emit_first_viewport_ready()
        if self._pending_card_specs:
            self._card_build_timer.start()

    def _emit_first_viewport_ready(self) -> None:
        generation = self._card_build_generation
        if self._first_viewport_emitted_generation == generation:
            return
        self._first_viewport_emitted_generation = generation
        self.firstViewportReady.emit(generation)

    def shutdown(self) -> None:
        self._refresh_timer.stop()
        self._card_build_timer.stop()
        self._load_generation += 1
        self._pending_card_specs.clear()
        self._load_pool.clear()
        self._load_pool.waitForDone(1500)

    def _on_scroll_activity(self) -> None:
        if self._pending_index_refresh and self.isVisible():
            self._schedule_visible_refresh()

    def _clear_cards(self) -> None:
        self._board.clear_cards()
        self._cards.clear()
        self._pet_cards.clear()

    def _clear_group_cards(self) -> None:
        self._groups_board.clear_cards()
        self._group_cards.clear()

    def _summary_for_person(self, person_id: str) -> PersonSummary | None:
        return next((item for item in self._summaries if item.person_id == person_id), None)

    def _summary_for_pet(self, pet_id: str) -> PetSummary | None:
        return next((item for item in self._pet_summaries if item.pet_id == pet_id), None)

    def _show_card_menu(self, identity_key: str, global_pos) -> None:
        identity = IdentityRef.parse(identity_key)
        if identity is None:
            return
        if identity.kind == "person":
            summary = self._summary_for_person(identity.entity_id)
            if summary is None:
                return
            menu = self._build_card_menu(summary)
        else:
            summary = self._summary_for_pet(identity.entity_id)
            if summary is None:
                return
            menu = self._build_pet_menu(summary)
        menu.exec(global_pos)

    def _show_group_menu(self, group_id: str, global_pos) -> None:
        summary = self._group_summary_for_group(group_id)
        if summary is None:
            return

        menu = self._build_group_menu(summary)
        menu.exec(global_pos)

    def _build_card_menu(self, summary: PersonSummary) -> QMenu:
        menu = QMenu(self)
        apply_menu_style(menu, self)
        merge_enabled = any(
            choice.person_id != f"person:{summary.person_id}"
            for choice in self._merge_choices("person", summary.person_id)
        )
        context = MenuContext(
            surface="people_dashboard",
            selection_kind="empty",
            entity_kind="person",
            entity_id=summary.person_id,
        )
        populate_menu(
            menu,
            context=context,
            action_specs=[
                MenuActionSpec(
                    action_id="rename_person",
                    label=(
                        tr("PeopleDashboard", "Rename")
                        if summary.name
                        else tr("PeopleDashboard", "Name This Person")
                    ),
                    on_trigger=lambda _ctx: self._rename_person(summary),
                ),
                MenuActionSpec(
                    action_id="new_group",
                    label=tr("PeopleDashboard", "New Group"),
                    on_trigger=lambda _ctx: self._open_group_dialog(f"person:{summary.person_id}"),
                ),
                MenuActionSpec(
                    action_id="toggle_hidden",
                    label=(
                        tr("PeopleDashboard", "Unhide")
                        if summary.is_hidden
                        else tr("PeopleDashboard", "Hide")
                    ),
                    on_trigger=lambda _ctx: self._toggle_person_hidden(summary),
                ),
                MenuActionSpec(
                    action_id="toggle_pin",
                    label=(
                        tr("PeopleDashboard", "Unpin")
                        if self._is_person_pinned(summary.person_id)
                        else tr("PeopleDashboard", "Pin")
                    ),
                    on_trigger=lambda _ctx: self._toggle_person_pin(summary),
                    is_enabled=lambda _ctx: self._pin_actions_available(),
                ),
                MenuActionSpec(
                    action_id="merge",
                    label=tr("PeopleDashboard", "Merge Into..."),
                    on_trigger=lambda _ctx: self._merge_person(summary),
                    is_enabled=lambda _ctx: merge_enabled,
                    separator_before=True,
                ),
            ],
            anchor=self,
        )
        return menu

    def _build_pet_menu(self, summary: PetSummary) -> QMenu:
        menu = QMenu(self)
        apply_menu_style(menu, self)
        merge_enabled = any(
            choice.person_id != f"pet:{summary.pet_id}"
            for choice in self._merge_choices("pet", summary.pet_id)
        )
        context = MenuContext(
            surface="people_dashboard",
            selection_kind="empty",
            entity_kind="pet",
            entity_id=summary.pet_id,
        )
        populate_menu(
            menu,
            context=context,
            action_specs=[
                MenuActionSpec(
                    action_id="rename_pet",
                    label=(
                        tr("PeopleDashboard", "Rename")
                        if summary.name
                        else tr("PeopleDashboard", "Name This Pet")
                    ),
                    on_trigger=lambda _ctx: self._rename_pet(summary),
                ),
                MenuActionSpec(
                    action_id="new_group",
                    label=tr("PeopleDashboard", "New Group"),
                    on_trigger=lambda _ctx: self._open_group_dialog(f"pet:{summary.pet_id}"),
                ),
                MenuActionSpec(
                    action_id="toggle_pet_hidden",
                    label=(
                        tr("PeopleDashboard", "Unhide")
                        if summary.is_hidden
                        else tr("PeopleDashboard", "Hide")
                    ),
                    on_trigger=lambda _ctx: self._toggle_pet_hidden(summary),
                ),
                MenuActionSpec(
                    action_id="toggle_pet_pin",
                    label=(
                        tr("PeopleDashboard", "Unpin")
                        if self._is_pet_pinned(summary.pet_id)
                        else tr("PeopleDashboard", "Pin")
                    ),
                    on_trigger=lambda _ctx: self._toggle_pet_pin(summary),
                    is_enabled=lambda _ctx: self._pin_actions_available(),
                ),
                MenuActionSpec(
                    action_id="merge_pet",
                    label=tr("PeopleDashboard", "Merge Into..."),
                    on_trigger=lambda _ctx: self._merge_pet(summary),
                    is_enabled=lambda _ctx: merge_enabled,
                    separator_before=True,
                ),
                MenuActionSpec(
                    action_id="delete_pet_detection",
                    label=tr("PeopleDashboard", "Delete Detection"),
                    on_trigger=lambda _ctx: self._delete_pet_detection(summary),
                    is_enabled=lambda _ctx: bool(summary.key_detection_id),
                    separator_before=True,
                ),
            ],
            anchor=self,
        )
        return menu

    def _build_group_menu(self, summary: PeopleGroupSummary) -> QMenu:
        menu = QMenu(self)
        apply_menu_style(menu, self)
        context = MenuContext(
            surface="people_dashboard",
            selection_kind="empty",
            entity_kind="group",
            entity_id=summary.group_id,
        )
        populate_menu(
            menu,
            context=context,
            action_specs=[
                MenuActionSpec(
                    action_id="toggle_group_pin",
                    label=(
                        tr("PeopleDashboard", "Unpin")
                        if self._is_group_pinned(summary.group_id)
                        else tr("PeopleDashboard", "Pin")
                    ),
                    on_trigger=lambda _ctx: self._toggle_group_pin(summary),
                    is_enabled=lambda _ctx: self._pin_actions_available(),
                ),
                MenuActionSpec(
                    action_id="disband_group",
                    label=tr("PeopleDashboard", "Disband Group"),
                    on_trigger=lambda _ctx: self._disband_group(summary),
                    separator_before=True,
                ),
            ],
            anchor=self,
        )
        return menu

    def _rename_person(self, summary: PersonSummary) -> None:
        title = (
            tr("PeopleDashboard", "Rename Person")
            if summary.name
            else tr("PeopleDashboard", "Name This Person")
        )
        text, accepted = QInputDialog.getText(
            self,
            title,
            tr("PeopleDashboard", "Name:"),
            text=summary.name or "",
        )
        if not accepted:
            return
        self._service.rename_cluster(summary.person_id, text.strip() or None)
        self._reload_after_mutation(preserve_content=bool(self._summaries))

    def _rename_pet(self, summary: PetSummary) -> None:
        title = (
            tr("PeopleDashboard", "Rename Pet")
            if summary.name
            else tr("PeopleDashboard", "Name This Pet")
        )
        text, accepted = QInputDialog.getText(
            self,
            title,
            tr("PeopleDashboard", "Name:"),
            text=summary.name or "",
        )
        if not accepted:
            return
        self._pet_service.rename_pet(summary.pet_id, text.strip() or None)
        self._reload_after_mutation(
            preserve_content=bool(self._summaries or self._pet_summaries)
        )

    def _toggle_pet_hidden(self, summary: PetSummary) -> None:
        next_hidden = not summary.is_hidden
        if next_hidden and not self._confirm_hide_pet(summary):
            return
        changed = self._pet_service.set_pet_hidden(summary.pet_id, next_hidden)
        if changed:
            self._reload_after_mutation(
                preserve_content=bool(self._summaries or self._pet_summaries or self._groups)
            )

    def _merge_pet(self, summary: PetSummary) -> None:
        choices = self._merge_choices("pet", summary.pet_id)
        self._open_merge_dialog(
            f"pet:{summary.pet_id}",
            choices,
            title_text=tr("PeopleDashboard", "Merge Pet"),
        )

    def _delete_pet_detection(self, summary: PetSummary) -> None:
        if not summary.key_detection_id:
            return
        if not MergeConfirmDialog.confirm_action(
            item_count=1,
            parent=self,
            title_text=tr("PeopleDashboard", "Delete This Detection?"),
            body_text=tr(
                "PeopleDashboard",
                "Deleting this pet detection will hide this matched crop after future rescans.",
            ),
            confirm_text=tr("PeopleDashboard", "Delete Detection"),
        ):
            return
        if self._pet_service.delete_detection(
            summary.key_detection_id, expected_pet_id=summary.pet_id
        ):
            self._reload_after_mutation(
                preserve_content=bool(self._summaries or self._pet_summaries)
            )

    def _toggle_person_pin(self, summary: PersonSummary) -> None:
        if self._pinned_service is None:
            return
        library_root = self._service.library_root()
        if library_root is None:
            return
        if self._is_person_pinned(summary.person_id):
            self._pinned_service.unpin(
                kind="person",
                item_id=summary.person_id,
                library_root=library_root,
            )
            return

        block_reason = self._service.pin_block_reason(summary.person_id)
        if block_reason:
            dialogs.show_warning(self, block_reason)
            return

        label = str(summary.name or "").strip()
        renamed = False
        if not label:
            label = self._prompt_required_pin_name(
                title=tr("PeopleDashboard", "Name This Person"),
                current_name=summary.name,
                empty_name_message=tr(
                    "PeopleDashboard", "A name is required before pinning this person."
                ),
            )
            if not label:
                return
            self._service.rename_cluster(summary.person_id, label)
            renamed = True

        self._pinned_service.pin_person(
            summary.person_id,
            label,
            library_root=library_root,
        )
        if renamed:
            self._reload_after_mutation(preserve_content=bool(self._summaries))

    def _toggle_person_hidden(self, summary: PersonSummary) -> None:
        next_hidden = not summary.is_hidden
        if next_hidden and not self._confirm_hide_person(summary):
            return
        changed = self._service.set_cluster_hidden(summary.person_id, next_hidden)
        if changed:
            self._reload_after_mutation(
                preserve_content=bool(self._summaries or self._groups)
            )

    def _toggle_pet_pin(self, summary: PetSummary) -> None:
        if self._pinned_service is None:
            return
        library_root = self._service.library_root()
        if library_root is None:
            return
        if self._is_pet_pinned(summary.pet_id):
            self._pinned_service.unpin(
                kind="pet",
                item_id=summary.pet_id,
                library_root=library_root,
            )
            return

        label = (summary.name or "").strip()
        renamed = False
        if not label:
            name = self._prompt_required_pin_name(
                title=tr("PeopleDashboard", "Name This Pet"),
                current_name=summary.name,
                empty_name_message=tr(
                    "PeopleDashboard", "A name is required before pinning this pet."
                ),
            )
            if not name:
                return
            if not self._pet_service.rename_pet(summary.pet_id, name):
                dialogs.show_warning(
                    self,
                    tr("PeopleDashboard", "Could not save the pet's name. Please try again."),
                )
                return
            label = name
            renamed = True

        self._pinned_service.pin_pet(
            summary.pet_id,
            label,
            library_root=library_root,
        )
        if renamed:
            self._reload_after_mutation(
                preserve_content=bool(self._summaries or self._pet_summaries)
            )

    def _toggle_group_pin(self, summary: PeopleGroupSummary) -> None:
        if self._pinned_service is None:
            return
        library_root = self._service.library_root()
        if library_root is None:
            return
        if self._is_group_pinned(summary.group_id):
            self._pinned_service.unpin(
                kind="group",
                item_id=summary.group_id,
                library_root=library_root,
            )
            return

        label = str(summary.name or "").strip()
        if not label:
            label = self._pinned_service.next_group_label(library_root)
        self._pinned_service.pin_group(
            summary.group_id,
            label,
            library_root=library_root,
        )

    def _disband_group(self, summary: PeopleGroupSummary) -> None:
        if self._is_group_pinned(summary.group_id):
            dialogs.show_warning(
                self,
                tr("PeopleDashboard", "Pinned groups can't be disbanded until they are unpinned."),
            )
            return
        if not self._confirm_disband_group(summary):
            return
        if self._service.delete_group(summary.group_id):
            self._reload_after_mutation(
                preserve_content=bool(self._summaries or self._groups)
            )

    def _merge_person(self, summary: PersonSummary) -> None:
        choices = self._merge_choices("person", summary.person_id)

        self._open_merge_dialog(
            f"person:{summary.person_id}",
            choices,
            title_text=tr("PeopleDashboard", "Merge Person"),
        )

    def _merge_choices(
        self,
        source_kind: str,
        source_id: str,
    ) -> list[_IdentityChoice]:
        source_identity = f"{source_kind}:{source_id}"
        source_hidden = self._identity_hidden(source_identity)
        return [
            choice
            for choice in self._group_dialog_choices()
            if choice.person_id != source_identity and choice.is_hidden == source_hidden
        ]

    def _open_merge_dialog(
        self,
        source_identity: str,
        choices: list[_IdentityChoice],
        *,
        title_text: str,
    ) -> None:
        if not choices:
            if len(self._summaries) + len(self._pet_summaries) > 1:
                self._show_hidden_merge_warning()
            return
        dialog = GroupPeopleDialog(
            choices,  # type: ignore[arg-type]
            title_text=title_text,
            prompt_text=tr("PeopleDashboard", "Merge into"),
            confirm_text=tr("PeopleDashboard", "Choose"),
            min_selection=1,
            max_selection=1,
            parent=self,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        selected_ids = dialog.selected_person_ids()
        if not selected_ids:
            return
        self._confirm_merge(source_identity, selected_ids[0])

    def _open_group_dialog(self, initial_person_id: str) -> None:
        choices = self._group_dialog_choices()
        if len(choices) < 2:
            return
        dialog = GroupPeopleDialog(
            choices,  # type: ignore[arg-type]
            initial_selected_ids=[initial_person_id],
            parent=self,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        group = self._service.create_group(dialog.selected_person_ids())
        if group is not None:
            self._reload_after_mutation(preserve_content=bool(self._summaries))

    def _group_dialog_choices(self) -> list[_IdentityChoice]:
        choices: list[_IdentityChoice] = []
        for summary in self._summaries:
            choices.append(
                _IdentityChoice(
                    person_id=f"person:{summary.person_id}",
                    name=summary.name or tr("PeopleDashboard", "Unnamed"),
                    thumbnail_path=summary.thumbnail_path,
                    face_count=summary.face_count,
                    is_hidden=summary.is_hidden,
                )
            )
        for summary in self._pet_summaries:
            choices.append(
                _IdentityChoice(
                    person_id=f"pet:{summary.pet_id}",
                    name=self._pet_label(summary),
                    thumbnail_path=summary.thumbnail_path,
                    face_count=summary.detection_count,
                    is_hidden=summary.is_hidden,
                )
            )
        return choices

    def _merge_cluster_pair(self, source_identity: str, target_identity: str) -> None:
        self._confirm_merge(source_identity, target_identity)

    def _confirm_merge(self, source_person_id: str, target_person_id: str) -> bool:
        source_identity = self._normalize_identity(source_person_id)
        target_identity = self._normalize_identity(target_person_id)
        if (
            source_identity is None
            or target_identity is None
            or source_identity == target_identity
        ):
            return False

        source_hidden = self._identity_hidden(source_identity)
        target_hidden = self._identity_hidden(target_identity)
        if source_hidden is None or target_hidden is None:
            return False
        if source_hidden != target_hidden:
            self._show_hidden_merge_warning()
            return False
        if not MergeConfirmDialog.confirm(2, self):
            return False

        try:
            outcome = self._merge_service.merge(source_identity, target_identity)
        except (sqlite3.Error, OSError):
            logger.exception("Identity merge failed: %s -> %s", source_identity, target_identity)
            dialogs.show_warning(
                self,
                tr(
                    "PeopleDashboard",
                    "The identities could not be merged. No photos were deleted.",
                ),
                title=tr("PeopleDashboard", "Merge Failed"),
            )
            return False
        merged = outcome.merged
        if merged:
            self._remap_pinned_identity(
                source_identity,
                target_identity,
                group_redirects=outcome.group_redirects,
            )
        elif outcome.failure == IdentityMergeFailure.HIDDEN_STATE_MISMATCH:
            self._show_hidden_merge_warning()
        elif outcome.failure == IdentityMergeFailure.RECOVERY_PENDING:
            dialogs.show_information(
                self,
                tr(
                    "PeopleDashboard",
                    "Recognition data is still recovering. Please try again shortly.",
                ),
                title=tr("PeopleDashboard", "Recognition Busy"),
            )
        elif outcome.failure == IdentityMergeFailure.SAME_ASSET_CONFLICT:
            dialogs.show_information(
                self,
                tr(
                    "PeopleDashboard",
                    (
                        "A pet identity cannot contain two detections from the same photo. "
                        "Delete a duplicate detection instead of merging it."
                    ),
                ),
                title=tr("PeopleDashboard", "Cannot Merge Pets"),
            )
        else:
            dialogs.show_warning(
                self,
                tr(
                    "PeopleDashboard",
                    (
                        "The identities could not be merged. "
                        "They may have changed since this view was loaded."
                    ),
                ),
                title=tr("PeopleDashboard", "Merge Failed"),
            )
        if merged:
            self._remove_merged_source_card(source_identity, target_identity)
            if outcome.refresh_policy == IdentityMergeRefreshPolicy.IMMEDIATE:
                self._reload_after_mutation(
                    preserve_content=bool(
                        self._summaries or self._pet_summaries or self._groups
                    )
                )
            else:
                self._invalidate_query_cache()
        return merged

    def _remove_merged_source_card(self, source_identity: str, target_identity: str) -> None:
        kind, entity_id = source_identity.split(":", 1)
        if kind == "person":
            self._summaries = [
                summary for summary in self._summaries if summary.person_id != entity_id
            ]
        else:
            self._pet_summaries = [
                summary for summary in self._pet_summaries if summary.pet_id != entity_id
            ]
        if target_identity in self._identity_order:
            self._identity_order = tuple(key for key in self._identity_order if key != source_identity)
        else:
            self._identity_order = tuple(
                target_identity if key == source_identity else key for key in self._identity_order
            )
        if self._pending_card_specs:
            self._begin_incremental_population()
        else:
            self._populate_cards()

    def _normalize_identity(self, identity: str) -> str | None:
        parsed = IdentityRef.parse(identity)
        return parsed.key if parsed is not None else None

    def _identity_hidden(self, identity: str) -> bool | None:
        normalized = self._normalize_identity(identity)
        if normalized is None:
            return None
        kind, entity_id = normalized.split(":", 1)
        if kind == "person":
            summary = self._summary_for_person(entity_id)
        else:
            summary = self._summary_for_pet(entity_id)
        return bool(summary.is_hidden) if summary is not None else None

    def _remap_pinned_identity(
        self,
        source_identity: str,
        target_identity: str,
        *,
        group_redirects: dict[str, str | None],
    ) -> None:
        if self._pinned_service is None:
            return
        library_root = self._service.library_root()
        if library_root is None:
            return
        source_kind, source_id = source_identity.split(":", 1)
        target_kind, target_id = target_identity.split(":", 1)
        source_item = next(
            (
                item
                for item in self._pinned_service.items_for_library(library_root)
                if item.kind == source_kind and item.item_id == source_id
            ),
            None,
        )
        if source_item is not None:
            self._pinned_service.unpin(
                kind=source_kind,
                item_id=source_id,
                library_root=library_root,
            )
            if target_kind == "person":
                self._pinned_service.pin_person(
                    target_id,
                    source_item.label or self._identity_label(target_identity),
                    library_root=library_root,
                )
            else:
                self._pinned_service.pin_pet(
                    target_id,
                    source_item.label or self._identity_label(target_identity),
                    library_root=library_root,
                )
        self._pinned_service.prune_missing_people_entities(
            library_root,
            group_redirects=group_redirects,
        )

    def _identity_label(self, identity: str) -> str:
        normalized = self._normalize_identity(identity)
        if normalized is None:
            return tr("PeopleDashboard", "Unnamed")
        kind, entity_id = normalized.split(":", 1)
        if kind == "person":
            summary = self._summary_for_person(entity_id)
            return (
                (summary.name or "").strip()
                if summary is not None
                else tr("PeopleDashboard", "Unnamed")
            )
        summary = self._summary_for_pet(entity_id)
        return self._pet_label(summary) if summary is not None else tr("PeopleDashboard", "Unnamed")

    def _confirm_hide_person(self, summary: PersonSummary) -> bool:
        name = (summary.name or "").strip() or tr("PeopleDashboard", "this person")
        return MergeConfirmDialog.confirm_action(
            item_count=1,
            parent=self,
            title_text=tr("PeopleDashboard", "Hide This Person?"),
            body_text=tr(
                "PeopleDashboard",
                "Hiding {name} will remove them from the People view until you choose "
                "Show Hidden People or unhide them.",
            ).format(name=name),
            confirm_text=tr("PeopleDashboard", "Hide Person"),
        )

    def _confirm_hide_pet(self, summary: PetSummary) -> bool:
        name = self._pet_label(summary)
        return MergeConfirmDialog.confirm_action(
            item_count=1,
            parent=self,
            title_text=tr("PeopleDashboard", "Hide This Pet?"),
            body_text=tr(
                "PeopleDashboard",
                "Hiding {name} will remove this pet from the People & Pets view until "
                "you choose Show Hidden People or unhide it.",
            ).format(name=name),
            confirm_text=tr("PeopleDashboard", "Hide Pet"),
        )

    def _confirm_disband_group(self, summary: PeopleGroupSummary) -> bool:
        label = summary.name.strip() or tr("PeopleDashboard", "this group")
        return MergeConfirmDialog.confirm_action(
            item_count=max(2, len(summary.member_entities) or len(summary.member_person_ids)),
            parent=self,
            title_text=tr("PeopleDashboard", "Disband This Group?"),
            body_text=tr(
                "PeopleDashboard",
                "Disbanding {label} will remove the group but keep all of its people and photos.",
            ).format(label=label),
            confirm_text=tr("PeopleDashboard", "Disband Group"),
        )

    def _persist_identity_order(self, ordered_keys: list[str]) -> None:
        if self._cards_library_root != self._current_library_root:
            return

        current = self._ordered_identity_summaries()
        order = [key for key in ordered_keys if key in current]
        shown = set(order)
        # Cards still waiting for incremental population retain their order.
        order.extend(key for key in current if key not in shown)
        try:
            saved_order = self._service.set_identity_card_order(tuple(order))
        except (sqlite3.Error, OSError):
            logger.exception("Could not save the People & Pets card order")
            saved_order = None
        if saved_order is None:
            self._begin_incremental_population()
            return

        self._identity_order = saved_order
        if self._loading:
            self._reload_after_mutation(preserve_content=True)
        else:
            self._invalidate_query_cache()

    def _persist_group_order(self, ordered_group_ids: list[str]) -> None:
        current_ids = {summary.group_id for summary in self._groups}
        filtered = [group_id for group_id in ordered_group_ids if group_id in current_ids]
        if len(filtered) != len(self._groups):
            filtered.extend(
                summary.group_id
                for summary in self._groups
                if summary.group_id not in set(filtered)
            )
        if filtered:
            self._service.set_group_order(filtered)
            self._invalidate_query_cache()

    def _group_summary_for_group(self, group_id: str) -> PeopleGroupSummary | None:
        return next((item for item in self._groups if item.group_id == group_id), None)

    def _is_person_pinned(self, person_id: str) -> bool:
        if self._pinned_service is None:
            return False
        return self._pinned_service.is_pinned(
            kind="person",
            item_id=person_id,
            library_root=self._service.library_root(),
        )

    def _is_pet_pinned(self, pet_id: str) -> bool:
        if self._pinned_service is None:
            return False
        return self._pinned_service.is_pinned(
            kind="pet",
            item_id=pet_id,
            library_root=self._service.library_root(),
        )

    def _is_group_pinned(self, group_id: str) -> bool:
        if self._pinned_service is None:
            return False
        return self._pinned_service.is_pinned(
            kind="group",
            item_id=group_id,
            library_root=self._service.library_root(),
        )

    def _pin_actions_available(self) -> bool:
        return self._pinned_service is not None and self._service.library_root() is not None

    def _prompt_required_pin_name(
        self, *, title: str, current_name: str | None, empty_name_message: str
    ) -> str | None:
        text, accepted = QInputDialog.getText(
            self,
            title,
            tr("PeopleDashboard", "Name:"),
            text=current_name or "",
        )
        if not accepted:
            return None
        normalized = text.strip()
        if normalized:
            return normalized
        dialogs.show_warning(self, empty_name_message)
        return None

    def _update_status_labels(self) -> None:
        if self._loading:
            if (
                (self._summaries or self._pet_summaries or self._groups)
                and not self._scroll.isHidden()
            ):
                self._set_populated_message()
            else:
                self._set_loading_message()
            return
        if self._load_failure_retryable is not None:
            self._set_load_failure_message(self._load_failure_retryable)
            return
        if self._service.library_root() is None:
            self._set_unbound_message()
            return
        if self._summaries or self._pet_summaries:
            self._set_populated_message()
            return
        self._set_empty_status_labels()

    def _recognition_status_text(self) -> str:
        messages = []
        if self._models_installing:
            messages.append(
                tr(
                    "PeopleDashboard",
                    "Preparing People & Pets models… Recognition will resume automatically.",
                )
            )
        for kind, status, pending in (
            ("face", self._status_message, self._last_pending_faces),
            ("pet", self._pet_status_message, self._last_pending_pets),
        ):
            text = scan_status_text(
                kind,
                status,
                pending=pending,
                models_installing=self._models_installing,
            )
            if text:
                messages.append(text)
        details = "\n".join(
            filter(
                None,
                (
                    scan_status_details(
                        self._status_message, models_installing=self._models_installing
                    ),
                    scan_status_details(
                        self._pet_status_message, models_installing=self._models_installing
                    ),
                ),
            )
        )
        self._message.setToolTip(details)
        self._empty.setToolTip(details)
        return "\n".join(messages)

    def _set_empty_status_labels(self) -> None:
        status = self._recognition_status_text()
        text = self._empty_clusters_message()
        if status:
            text += "\n\n" + status
        self._message.setText(text)
        self._message.hide()
        self._empty.setText(text)

    def _set_unbound_message(self) -> None:
        text = tr("PeopleDashboard", "Open a library to see people and pets.")
        self._message.setText(text)
        self._message.hide()
        self._empty.setText(text)
        self._message.setToolTip("")
        self._empty.setToolTip("")

    def _set_loading_message(self) -> None:
        text = tr("PeopleDashboard", "Loading People & Pets dashboard…")
        self._message.setText(text)
        self._message.hide()
        self._empty.setText(text)
        self._message.setToolTip("")
        self._empty.setToolTip("")

    def _set_load_failure_message(self, retryable: bool) -> None:
        if retryable:
            text = tr(
                "PeopleDashboard",
                "People & Pets is updating in the background. This page will retry shortly.",
            )
        else:
            text = tr(
                "PeopleDashboard",
                "People & Pets could not be loaded. Please try refreshing the page.",
            )
        self._message.setText(text)
        has_cards = bool(self._summaries or self._pet_summaries or self._groups)
        self._message.setVisible(has_cards and not self._scroll.isHidden())
        self._empty.setText(text)
        self._message.setToolTip("")
        self._empty.setToolTip("")

    def _set_populated_message(self) -> None:
        self._message.setText(
            self._recognition_status_text()
            or tr(
                "PeopleDashboard",
                "Click a person, pet, or group card to open matching assets.",
            )
        )
        self._message.show()

    def _empty_clusters_message(self) -> str:
        return tr("PeopleDashboard", "No people or pets to show yet.")

    def _show_hidden_merge_warning(self) -> None:
        dialogs.show_warning(
            self,
            tr(
                "PeopleDashboard",
                "Make both cards visible or both hidden before merging them.",
            ),
            title=tr("PeopleDashboard", "Cannot Merge Cards"),
        )

    def _schedule_visible_refresh(self) -> None:
        if self._refresh_timer.isActive():
            return
        self._refresh_timer.start()

    def _flush_pending_refresh(self) -> None:
        self._refresh_timer.setInterval(500)
        if not self._pending_index_refresh:
            return
        if not self.isVisible():
            return
        if self._loading or self._board.is_dragging:
            self._schedule_visible_refresh()
            return
        self.reload(preserve_content=bool(self._summaries or self._pet_summaries or self._groups))

    def _pet_label(self, summary: PetSummary) -> str:
        name = (summary.name or "").strip()
        if name:
            return name
        return tr("PeopleDashboard", "Unnamed")

    def _apply_theme_styles(self) -> None:
        dark_mode = self._uses_dark_theme()
        title_color = "#F5F5F7" if dark_mode else "#111111"
        section_color = "#F5F5F7" if dark_mode else "#111111"
        message_color = "#B7C2DD" if dark_mode else "#63739A"
        refresh_color = "#65A3FF" if dark_mode else "#356CB4"
        empty_text = "#C8D0E4" if dark_mode else "#667085"
        empty_border = "rgba(245, 245, 247, 0.16)" if dark_mode else "rgba(16, 24, 40, 0.14)"
        empty_bg = "rgba(255, 255, 255, 0.06)" if dark_mode else "rgba(255, 255, 255, 0.72)"

        self._title.setStyleSheet(f"color: {title_color}; font-size: 18px; font-weight: 700;")
        for label in (self._groups_title, self._people_title):
            label.setStyleSheet(f"color: {section_color}; font-size: 18px; font-weight: 800;")
        self._message.setStyleSheet(f"color: {message_color}; font-size: 13px;")
        self._refresh_button.setStyleSheet(f"""
            QToolButton {{
                border: none;
                color: {refresh_color};
                font-size: 15px;
                font-weight: 600;
                padding: 6px 10px;
            }}
            """)
        self._empty.setStyleSheet(f"""
            QLabel {{
                padding: 32px;
                border: 1px dashed {empty_border};
                border-radius: 24px;
                color: {empty_text};
                background: {empty_bg};
            }}
            """)

    def _uses_dark_theme(self) -> bool:
        return _resolve_dashboard_dark_mode(self)

    def _load_show_hidden_people_setting(self) -> bool:
        window = self.window()
        coordinator = getattr(window, "coordinator", None)
        context = getattr(coordinator, "_context", None)
        settings = getattr(context, "settings", None)
        if settings is None or not hasattr(settings, "get"):
            return False
        stored = settings.get("ui.show_hidden_people", False)
        if isinstance(stored, str):
            return stored.strip().lower() in {"1", "true", "yes", "on"}
        return bool(stored)

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if hasattr(self, "_people_title"):
            self._apply_theme_styles()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._pending_index_refresh or self._loaded_index_version < self._index_version:
            if self._pending_immediate_refresh:
                self._refresh_timer.start(0)
            else:
                self._schedule_visible_refresh()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._refresh_timer.stop()
