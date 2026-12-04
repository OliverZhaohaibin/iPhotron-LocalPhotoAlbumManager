from __future__ import annotations

import os
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip(
    "PySide6", reason="PySide6 is required for People dashboard widget tests", exc_type=ImportError
)
pytest.importorskip("PySide6.QtWidgets", reason="Qt widgets not available", exc_type=ImportError)

from PySide6.QtCore import QEvent, QLocale, QObject, QPoint, Qt, Signal
from PySide6.QtGui import QColor, QImage, QMouseEvent, QPixmap
from PySide6.QtWidgets import QApplication, QDialog, QInputDialog, QLabel, QMenu, QPushButton, QWidget

from iPhoto.application.services.recognition_merge_service import (
    IdentityMergeFailure,
    IdentityMergeOutcome,
    IdentityMergeRefreshPolicy,
    IdentityRef,
)
from iPhoto.application.services.recognition_query_service import RecognitionQueryService
from iPhoto.gui.i18n import TranslationManager
from iPhoto.gui.services.pinned_items_service import PinnedItemsService
from iPhoto.gui.ui.widgets import (
    people_dashboard_cards,
    people_dashboard_dialogs,
    people_dashboard_widget,
)
from iPhoto.gui.ui.widgets.people_dashboard import (
    GroupPeopleDialog,
    MergeConfirmDialog,
    PeopleDashboardWidget,
)
from iPhoto.gui.ui.widgets.people_dashboard_board import IdentityBoard
from iPhoto.gui.ui.widgets.people_dashboard_shared import CANVAS_MARGIN
from iPhoto.library.runtime_controller import LibraryRuntimeController
from iPhoto.library.workers.pet_scan_worker import PetScanWorker
from iPhoto.people.repository import PeopleGroupSummary, PersonSummary
from iPhoto.people.service import PeopleService
from iPhoto.people.status import FaceScanStatus, FaceScanStatusCode
from iPhoto.pets.records import PetSummary
from iPhoto.pets.service import PetService
from iPhoto.pets.status import PetScanStatus, PetScanStatusCode
from iPhoto.settings.manager import SettingsManager


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


@pytest.fixture()
def dashboard_translations(monkeypatch, tmp_path: Path, qapp: QApplication):
    monkeypatch.setattr(QLocale, "system", staticmethod(lambda: QLocale("en_US")))
    settings = SettingsManager(path=tmp_path / "settings.json")
    settings.load()
    translations = TranslationManager(settings)
    translations.set_language("system")
    try:
        yield translations
    finally:
        translations.set_language("system")


def test_cancelled_drag_merge_shows_single_confirmation_and_keeps_preview_order(
    monkeypatch, qapp: QApplication
) -> None:
    widget = PeopleDashboardWidget()
    board = widget._board
    board.resize(800, 500)
    widget._summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z"),
        PersonSummary("person-b", "Bob", "face-b", 2, None, "2024-01-01T00:00:01Z"),
    ]
    widget._populate_cards()

    source, target = board.visible_cards()

    confirm_calls: list[int] = []

    def _confirm(_people_count: int, _parent=None) -> bool:
        confirm_calls.append(1)
        return False

    monkeypatch.setattr(MergeConfirmDialog, "confirm", staticmethod(_confirm))
    order_changed = Mock()
    board.orderChanged.connect(order_changed)

    source.begin_drag()
    source.move(source.pos() + QPoint(100, 0))
    board.update_drag(source)
    assert board.visible_cards() == [target, source]
    board.finish_drag(source)
    source.end_drag()

    assert len(confirm_calls) == 1
    assert board.visible_cards() == [target, source]
    order_changed.assert_not_called()


def test_drag_merge_uses_the_highlighted_target_after_reordering(qapp: QApplication) -> None:
    board = IdentityBoard()
    board.resize(800, 500)
    cards = [
        people_dashboard_cards.PeopleCard(
            board=board,
            summary=PersonSummary(key, key, f"face-{key}", 1, None, "2024-01-01"),
            seed_index=index,
        )
        for index, key in enumerate(("a", "b", "c", "d"))
    ]
    board.set_cards(cards)
    source, _, initial_target, target = cards
    merged = Mock()
    board.mergeRequested.connect(merged)

    source.begin_drag()
    source.move(initial_target.pos() + QPoint(60, 0))
    board.update_drag(source)
    assert board.proximity_pair == (source, target)
    assert not board.merge_frame.isHidden()
    board.finish_drag(source)
    source.end_drag()

    merged.assert_called_once_with(source.identity_key, target.identity_key)


@pytest.mark.parametrize(
    ("source_kind", "target_kind"),
    [
        ("person", "person"),
        ("pet", "pet"),
        ("person", "pet"),
        ("pet", "person"),
    ],
)
def test_drag_preview_and_merge_use_a_120_pixel_radius_for_all_identity_kinds(
    source_kind: str,
    target_kind: str,
    monkeypatch,
    qapp: QApplication,
) -> None:
    widget = PeopleDashboardWidget()
    widget._board.resize(800, 500)

    def make_card(kind: str, entity_id: str, index: int):
        if kind == "person":
            summary = PersonSummary(
                entity_id,
                entity_id,
                f"face-{index}",
                1,
                None,
                f"2024-01-01T00:00:0{index}Z",
            )
            return people_dashboard_cards.PeopleCard(
                board=widget._board,
                summary=summary,
                seed_index=index,
            )
        summary = PetSummary(
            entity_id,
            entity_id,
            f"det-{index}",
            1,
            None,
            f"2024-01-01T00:00:0{index}Z",
        )
        return people_dashboard_cards.PetCard(
            board=widget._board,
            summary=summary,
            seed_index=index,
        )

    source = make_card(source_kind, "source", 0)
    target = make_card(target_kind, "target", 1)
    widget._board.set_cards([source, target])
    emitted: list[tuple[str, str]] = []
    widget._board.mergeRequested.disconnect()
    widget._board.mergeRequested.connect(lambda first, second: emitted.append((first, second)))
    monkeypatch.setattr(widget._board, "animate_to_layout", lambda: None)

    source.begin_drag()
    inside = target.pos() + QPoint(-100, 60)
    source.move(inside)
    widget._board.update_drag(source)
    assert widget._board.proximity_pair == (source, target)

    # A diagonal offset of (96, 72) lands exactly on the merge boundary.
    source.move(target.pos() + QPoint(-96, 72))
    widget._board.update_drag(source)
    assert widget._board.proximity_pair is None
    assert widget._board.merge_frame.isHidden()

    source.move(inside)
    widget._board.update_drag(source)
    assert widget._board.top_cards == [source, target]
    assert widget._board.proximity_pair == (source, target)

    widget._board.finish_drag(source)
    source.end_drag()

    assert emitted == [(f"{source_kind}:source", f"{target_kind}:target")]


def test_person_and_pet_with_same_raw_id_remain_distinct(
    monkeypatch,
    qapp: QApplication,
) -> None:
    widget = PeopleDashboardWidget()
    widget._board.resize(800, 500)
    person = people_dashboard_cards.PeopleCard(
        board=widget._board,
        summary=PersonSummary("same-id", "Alice", "face-a", 1, None, "2024-01-01T00:00:00Z"),
        seed_index=0,
    )
    pet = people_dashboard_cards.PetCard(
        board=widget._board,
        summary=PetSummary("same-id", "Miso", "det-a", 1, None, "2024-01-01T00:00:01Z"),
        seed_index=1,
    )
    widget._board.set_cards([person, pet])
    emitted: list[tuple[str, str]] = []
    widget._board.mergeRequested.disconnect()
    widget._board.mergeRequested.connect(lambda first, second: emitted.append((first, second)))
    monkeypatch.setattr(widget._board, "animate_to_layout", lambda: None)

    pet.begin_drag()
    pet.move(person.pos() + QPoint(100, 60))
    widget._board.update_drag(pet)
    widget._board.finish_drag(pet)
    pet.end_drag()

    assert emitted == [("pet:same-id", "person:same-id")]


def test_set_services_binds_people_and_pets_with_one_reload(
    monkeypatch,
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    widget = PeopleDashboardWidget()
    people_service = PeopleService(tmp_path)
    pet_service = SimpleNamespace(library_root=lambda: tmp_path)
    pinned_service = object()
    reloads: list[bool] = []
    monkeypatch.setattr(
        widget,
        "reload",
        lambda *, preserve_content=False: reloads.append(bool(preserve_content)),
    )

    widget.set_services(people_service, pet_service, pinned_service)

    assert widget._service is people_service
    assert widget._pet_service is pet_service
    assert widget._pinned_service is pinned_service
    assert reloads == [False]


def test_warm_snapshot_applies_card_order_and_advances_index_version(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    widget = PeopleDashboardWidget()
    widget.set_services(
        PeopleService(tmp_path),
        SimpleNamespace(library_root=lambda: tmp_path),
        reload=False,
    )

    applied = widget.apply_snapshot(
        library_root=tmp_path,
        summaries=[PersonSummary("alice", "Alice", "face-a", 1, None, "2024-01-01")],
        groups=[],
        pet_summaries=[PetSummary("miso", "Miso", "det-a", 1, None, "2024-01-02")],
        pending=0,
        pet_pending=0,
        index_version=4,
        identity_order=("pet:miso", "person:alice"),
    )

    assert applied is True
    assert widget._index_version == 4
    assert widget._loaded_index_version == 4
    assert [card.identity_key for card in widget._board.visible_cards()] == ["pet:miso", "person:alice"]


def test_incremental_population_commits_first_viewport_before_remaining_cards(
    monkeypatch,
    qapp: QApplication,
) -> None:
    widget = PeopleDashboardWidget()
    widget._summaries = [
        PersonSummary(
            f"person-{index}",
            f"Person {index}",
            f"face-{index}",
            1,
            None,
            f"2024-01-01T00:00:{index:02d}Z",
        )
        for index in range(20)
    ]
    monkeypatch.setattr(PeopleDashboardWidget, "_emit_first_viewport_ready", lambda self: None)
    monkeypatch.setattr(people_dashboard_cards.PeopleCard, "load_cover_artwork", lambda self: None)

    widget._begin_incremental_population()

    assert len(widget._board.visible_cards()) == 12
    assert len(widget._pending_card_specs) == 8
    widget._build_next_card_batch()
    assert len(widget._board.visible_cards()) == 20
    assert widget._pending_card_specs == []


def test_terminal_load_failure_still_commits_first_viewport(
    qapp: QApplication,
) -> None:
    widget = PeopleDashboardWidget()
    ready_generations: list[int] = []
    widget.firstViewportReady.connect(ready_generations.append)

    widget._on_load_failed(
        widget._load_generation,
        widget._index_version,
        RuntimeError("broken people index"),
        False,
    )

    assert ready_generations == [widget._card_build_generation]


def test_drag_merge_removes_source_card_immediately(monkeypatch, qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    widget._summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z"),
        PersonSummary("person-b", "Bob", "face-b", 2, None, "2024-01-01T00:00:01Z"),
    ]
    widget._populate_cards()

    cards = widget._board.visible_cards()
    monkeypatch.setattr(MergeConfirmDialog, "confirm", staticmethod(lambda *_args: True))
    monkeypatch.setattr(
        widget._merge_service,
        "merge",
        lambda source, target: IdentityMergeOutcome(
            True,
            IdentityRef.parse(source),
            IdentityRef.parse(target),
            person_redirects={"person-a": "person-b"},
        ),
    )
    monkeypatch.setattr(widget, "reload", lambda **_kwargs: None)
    monkeypatch.setattr(widget._board, "animate_to_layout", lambda: None)

    widget._board.proximity_pair = (cards[0], cards[1])
    widget._board.finish_drag(cards[0])

    assert [card.person_id for card in widget._board.visible_cards()] == ["person-b"]


@pytest.mark.parametrize("dragged_key", ["pet:shared", "person:shared"])
def test_drag_reorder_persists_mixed_order_through_reload(
    dragged_key: str, monkeypatch, qapp: QApplication, tmp_path: Path
) -> None:
    people = [
        PersonSummary("shared", "Alice", "face-a", 1, None, "2024-01-01", asset_count=1),
        PersonSummary("bob", "Bob", "face-b", 3, None, "2024-01-02", asset_count=3),
    ]
    pets = [
        PetSummary("shared", "Miso", "det-a", 2, None, "2024-01-03", asset_count=2),
    ]

    def bind(widget: PeopleDashboardWidget) -> PeopleService:
        people_service = PeopleService(tmp_path)
        pet_service = PetService(tmp_path)
        monkeypatch.setattr(people_service, "load_dashboard", lambda **_kwargs: (people, [], 0))
        monkeypatch.setattr(pet_service, "load_dashboard", lambda **_kwargs: (pets, 0))
        query = RecognitionQueryService(tmp_path, people_service=people_service, pet_service=pet_service)
        widget.set_services(people_service, pet_service, query_service=query)
        return people_service

    def loaded_order(widget: PeopleDashboardWidget) -> tuple[str, ...]:
        assert widget._load_pool.waitForDone(3000)
        qapp.processEvents()
        return tuple(card.identity_key for card in widget._board.visible_cards())

    widget = PeopleDashboardWidget()
    service = bind(widget)
    try:
        assert loaded_order(widget) == ("person:shared", "pet:shared", "person:bob")
        board = widget._board
        board.resize(800, 500)
        first, second, third = board.visible_cards()
        dragged, target = (first, second) if first.identity_key == dragged_key else (second, first)
        grab_point = dragged.mapToGlobal(dragged.rect().center())
        distance = target.x() - dragged.x()
        merged = Mock()
        board.mergeRequested.connect(merged)

        def send_mouse(event_type, offset, button, buttons):
            point = grab_point + QPoint(offset, 0)
            event = QMouseEvent(
                event_type,
                dragged.mapFromGlobal(point),
                point,
                button,
                buttons,
                Qt.KeyboardModifier.NoModifier,
            )
            qapp.sendEvent(dragged, event)

        left, no_button = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
        send_mouse(QEvent.Type.MouseButtonPress, 0, left, left)
        send_mouse(QEvent.Type.MouseMove, round(distance * 0.4), no_button, left)
        assert board.proximity_pair == (dragged, target)
        assert board.visible_cards() == [first, second, third]

        send_mouse(QEvent.Type.MouseMove, distance, no_button, left)
        assert board.visible_cards() == [second, first, third]
        assert board.proximity_pair is None
        assert board.merge_frame.isHidden()
        send_mouse(QEvent.Type.MouseButtonRelease, distance, left, no_button)

        expected = ("pet:shared", "person:shared", "person:bob")
        merged.assert_not_called()
        assert service.get_identity_card_order() == expected
        widget.reload(preserve_content=True)
        assert loaded_order(widget) == expected
    finally:
        widget.shutdown()
        widget.close()
        service.shutdown()

    reopened = PeopleDashboardWidget()
    service = bind(reopened)
    try:
        assert loaded_order(reopened) == expected
    finally:
        reopened.shutdown()
        reopened.close()
        service.shutdown()


def test_drag_reorder_skips_persist_when_order_is_unchanged(
    monkeypatch, qapp: QApplication
) -> None:
    widget = PeopleDashboardWidget()
    widget._summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z"),
        PersonSummary("person-b", "Bob", "face-b", 2, None, "2024-01-01T00:00:01Z"),
    ]
    widget._populate_cards()

    persist = Mock()
    monkeypatch.setattr(widget._service, "set_identity_card_order", persist)
    monkeypatch.setattr(widget._board, "animate_to_layout", lambda: None)

    cards = widget._board.visible_cards()
    widget._board._drag_start_order = ("person:person-a", "person:person-b")
    widget._board.finish_drag(cards[0])

    persist.assert_not_called()


def test_drag_reorder_persists_group_order(monkeypatch, qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    alice = PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z")
    bob = PersonSummary("person-b", "Bob", "face-b", 2, None, "2024-01-01T00:00:01Z")
    cara = PersonSummary("person-c", "Cara", "face-c", 1, None, "2024-01-01T00:00:02Z")
    widget._groups = [
        PeopleGroupSummary(
            group_id="group-ab",
            name="Alice and Bob",
            member_person_ids=("person-a", "person-b"),
            members=(alice, bob),
            asset_count=1,
            cover_asset_path=None,
            created_at="2024-01-01T00:00:02Z",
        ),
        PeopleGroupSummary(
            group_id="group-bc",
            name="Bob and Cara",
            member_person_ids=("person-b", "person-c"),
            members=(bob, cara),
            asset_count=1,
            cover_asset_path=None,
            created_at="2024-01-01T00:00:03Z",
        ),
    ]
    widget._populate_groups()

    persisted: list[list[str]] = []
    monkeypatch.setattr(
        widget._service, "set_group_order", lambda group_ids: persisted.append(list(group_ids))
    )
    monkeypatch.setattr(widget._groups_board, "animate_to_layout", lambda: None)

    cards = widget._groups_board.visible_cards()
    widget._groups_board.top_cards = [cards[1], cards[0]]
    widget._groups_board._drag_start_order = ("group-ab", "group-bc")
    widget._groups_board.finish_drag(cards[1])

    assert persisted == [["group-bc", "group-ab"]]


def test_people_card_menu_contains_new_group(qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    widget._summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z"),
        PersonSummary("person-b", "Bob", "face-b", 2, None, "2024-01-01T00:00:01Z"),
    ]

    menu = widget._build_card_menu(widget._summaries[0])
    action_texts = [action.text() for action in menu.actions()]
    action_ids = [action.data() for action in menu.actions()]

    assert "New Group" in action_texts
    assert "Hide" in action_texts
    assert action_texts.index("New Group") < action_texts.index("Merge Into...")
    assert "new_group" in action_ids
    assert "toggle_hidden" in action_ids
    assert "merge" in action_ids


def test_people_card_menu_shows_unhide_for_hidden_person(qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    summary = PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z", True)

    menu = widget._build_card_menu(summary)

    assert "Unhide" in [action.text() for action in menu.actions()]


def test_pet_card_menu_keeps_management_actions_and_style(
    monkeypatch, tmp_path: Path, qapp: QApplication
) -> None:
    widget = PeopleDashboardWidget()
    summary = PetSummary("pet-a", "Miso", "det-a", 2, None, "2024-01-01T00:00:00Z")
    widget._pet_summaries = [
        summary,
        replace(summary, pet_id="pet-b", name="Nori", key_detection_id="det-b"),
    ]
    widget._service.set_library_root(tmp_path)
    pinned_service = Mock(spec=PinnedItemsService)
    pinned_service.is_pinned.return_value = False
    widget.set_pinned_service(pinned_service)
    menu_style = "QMenu { background-color: #f5f6fa; }"
    widget.menu_stylesheet = lambda: menu_style
    monkeypatch.setattr(widget, "reload", Mock())
    rename = Mock()
    set_hidden = Mock(return_value=True)
    create_group = Mock()
    confirm_hide = Mock(return_value=True)
    monkeypatch.setattr(widget._pet_service, "rename_pet", rename)
    monkeypatch.setattr(widget._pet_service, "set_pet_hidden", set_hidden)
    monkeypatch.setattr(widget._service, "create_group", create_group)
    monkeypatch.setattr(widget, "_confirm_hide_pet", confirm_hide)
    monkeypatch.setattr(QInputDialog, "getText", Mock(return_value=("Miso II", True)))

    def select_group_members(dialog: GroupPeopleDialog) -> QDialog.DialogCode:
        assert dialog.selected_person_ids() == ["pet:pet-a"]
        dialog._handle_tile_clicked(1, False)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(GroupPeopleDialog, "exec", select_group_members)

    menu = widget._build_pet_menu(summary)
    assert menu.styleSheet() == menu_style
    assert menu.windowFlags() & Qt.WindowType.FramelessWindowHint
    assert [
        None if action.isSeparator() else (action.data(), action.text())
        for action in menu.actions()
    ] == [
        ("rename_pet", "Rename"),
        ("new_group", "New Group"),
        ("toggle_pet_hidden", "Hide"),
        ("toggle_pet_pin", "Pin"),
        None,
        ("merge_pet", "Merge Into..."),
        None,
        ("delete_pet_detection", "Delete Detection"),
    ]
    actions = {action.data(): action for action in menu.actions() if not action.isSeparator()}
    assert all(action.isEnabled() for action in actions.values())
    actions["rename_pet"].trigger()
    actions["new_group"].trigger()
    actions["toggle_pet_hidden"].trigger()
    actions["toggle_pet_pin"].trigger()

    rename.assert_called_once_with("pet-a", "Miso II")
    create_group.assert_called_once_with(["pet:pet-a", "pet:pet-b"])
    confirm_hide.assert_called_once_with(summary)
    pinned_service.pin_pet.assert_called_once_with("pet-a", "Miso", library_root=tmp_path)

    pinned_service.is_pinned.return_value = True
    hidden = replace(summary, is_hidden=True, key_detection_id="")
    widget._pet_summaries[0] = hidden
    hidden_menu = widget._build_pet_menu(hidden)
    hidden_actions = {
        action.data(): action for action in hidden_menu.actions() if not action.isSeparator()
    }
    assert hidden_actions["toggle_pet_hidden"].text() == "Unhide"
    assert hidden_actions["toggle_pet_pin"].text() == "Unpin"
    assert not hidden_actions["merge_pet"].isEnabled()
    assert not hidden_actions["delete_pet_detection"].isEnabled()
    hidden_actions["toggle_pet_hidden"].trigger()
    hidden_actions["toggle_pet_pin"].trigger()
    assert [call.args for call in set_hidden.call_args_list] == [("pet-a", True), ("pet-a", False)]
    assert confirm_hide.call_count == 1
    pinned_service.unpin.assert_called_once_with(kind="pet", item_id="pet-a", library_root=tmp_path)


@pytest.mark.parametrize("confirmed", [False, True], ids=["cancel", "confirm"])
def test_pet_card_delete_targets_only_the_confirmed_key_detection(
    monkeypatch, qapp: QApplication, confirmed: bool
) -> None:
    widget = PeopleDashboardWidget()
    summary = PetSummary("pet-a", "Miso", "det-a", 3, None, "2024-01-01T00:00:00Z")
    widget._pet_summaries = [summary]
    delete = Mock(return_value=True)
    reload = Mock()
    confirm = Mock(return_value=confirmed)
    monkeypatch.setattr(widget._pet_service, "delete_detection", delete)
    monkeypatch.setattr(widget, "reload", reload)
    monkeypatch.setattr(MergeConfirmDialog, "confirm_action", confirm)

    menu = widget._build_pet_menu(summary)
    next(action for action in menu.actions() if action.data() == "delete_pet_detection").trigger()

    confirm.assert_called_once()
    assert confirm.call_args.kwargs["item_count"] == 1
    if confirmed:
        delete.assert_called_once_with("det-a", expected_pet_id="pet-a")
        reload.assert_called_once_with(preserve_content=True)
    else:
        delete.assert_not_called()
        reload.assert_not_called()


def test_reopening_pet_card_menu_uses_the_current_compiled_translation(
    monkeypatch, qapp: QApplication, dashboard_translations: TranslationManager
) -> None:
    widget = PeopleDashboardWidget()
    widget._pet_summaries = [
        PetSummary("pet-a", None, "det-a", 1, None, "2024-01-01T00:00:00Z"),
    ]
    opened_menus: list[QMenu] = []

    class CapturingMenu(QMenu):
        def exec(self, _pos: QPoint) -> None:
            opened_menus.append(self)

    monkeypatch.setattr(people_dashboard_widget, "QMenu", CapturingMenu)

    for language, name_text, delete_text in (
        ("system", "Name This Pet", "Delete Detection"),
        ("zh-CN", "命名此宠物", "删除检测结果"),
        ("de", "Dieses Haustier benennen", "Erkennung löschen"),
        ("system", "Name This Pet", "Delete Detection"),
    ):
        dashboard_translations.set_language(language)
        qapp.processEvents()
        widget._show_card_menu("pet:pet-a", QPoint())
        actions = {action.data(): action.text() for action in opened_menus[-1].actions()}
        assert actions["rename_pet"] == name_text
        assert actions["delete_pet_detection"] == delete_text
    assert len(opened_menus) == 4


@pytest.mark.parametrize(
    ("language", "name_title", "rename_title", "merge_title", "delete_dialog", "hide_dialog"),
    [
        (
            "zh-CN",
            "命名此宠物",
            "重命名宠物",
            "合并宠物",
            (
                "删除此检测结果？",
                "删除此宠物检测结果后，今后重新扫描时将隐藏对应的裁剪图像。",
                "删除检测结果",
                "取消",
            ),
            (
                "隐藏此宠物？",
                "隐藏 Miso & Nori 后，它将从“人物与宠物”视图中消失，直到你选择“显示隐藏人物”或取消隐藏。",
                "隐藏宠物",
                "取消",
            ),
        ),
        (
            "de",
            "Dieses Haustier benennen",
            "Haustier umbenennen",
            "Haustier zusammenführen",
            (
                "Diese Erkennung löschen?",
                "Wenn Sie diese Haustiererkennung löschen, wird der zugehörige Bildausschnitt "
                "auch bei künftigen Scans ausgeblendet.",
                "Erkennung löschen",
                "Abbrechen",
            ),
            (
                "Dieses Haustier ausblenden?",
                "Wenn Sie Miso & Nori ausblenden, verschwindet das Haustier aus der Ansicht "
                "„Personen & Haustiere“, bis Sie „Ausgeblendete Personen anzeigen“ wählen "
                "oder das Haustier wieder einblenden.",
                "Haustier ausblenden",
                "Abbrechen",
            ),
        ),
    ],
    ids=["zh-CN", "de"],
)
def test_pet_card_dialogs_use_compiled_translations(
    monkeypatch,
    dashboard_translations: TranslationManager,
    language: str,
    name_title: str,
    rename_title: str,
    merge_title: str,
    delete_dialog: tuple[str, ...],
    hide_dialog: tuple[str, ...],
) -> None:
    dashboard_translations.set_language(language)
    widget = PeopleDashboardWidget()
    summary = PetSummary("pet-a", "Miso & Nori", "det-a", 1, None, "2024-01-01T00:00:00Z")
    unnamed = replace(summary, pet_id="pet-b", name=None, key_detection_id="det-b")
    widget._pet_summaries = [summary, unnamed]

    get_name = Mock(return_value=("", False))
    monkeypatch.setattr(QInputDialog, "getText", get_name)
    merge_titles: list[str] = []
    confirmations: list[tuple[str, ...]] = []

    def capture_picker(dialog: GroupPeopleDialog) -> QDialog.DialogCode:
        merge_titles.append(dialog.windowTitle())
        return QDialog.DialogCode.Rejected

    def capture_confirmation(dialog: MergeConfirmDialog) -> QDialog.DialogCode:
        labels = [label.text() for label in dialog.findChildren(QLabel)]
        buttons = [button.text() for button in dialog.findChildren(QPushButton)]
        confirmations.append((*labels, *buttons))
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(GroupPeopleDialog, "exec", capture_picker)
    monkeypatch.setattr(MergeConfirmDialog, "exec", capture_confirmation)

    menu = widget._build_pet_menu(summary)
    actions = {action.data(): action for action in menu.actions()}
    actions["rename_pet"].trigger()
    assert get_name.call_args.args[1] == rename_title
    assert get_name.call_args.kwargs["text"] == "Miso & Nori"
    unnamed_menu = widget._build_pet_menu(unnamed)
    next(action for action in unnamed_menu.actions() if action.data() == "rename_pet").trigger()
    assert get_name.call_args.args[1] == name_title

    actions["merge_pet"].trigger()
    actions["delete_pet_detection"].trigger()
    actions["toggle_pet_hidden"].trigger()
    assert merge_titles == [merge_title]
    assert confirmations == [delete_dialog, hide_dialog]


def test_people_card_requests_thumbnail_artwork_immediately(
    monkeypatch, qapp: QApplication, tmp_path: Path
) -> None:
    widget = PeopleDashboardWidget()
    thumbnail_path = tmp_path / "face.jpg"
    widget._summaries = [
        PersonSummary(
            "person-a",
            "Alice",
            "face-a",
            3,
            thumbnail_path,
            "2024-01-01T00:00:00Z",
        )
    ]

    calls: list[tuple[Path, tuple[int, int]]] = []

    def _fake_request(path: Path, size: tuple[int, int]) -> tuple[str, QPixmap]:
        calls.append((path, size))
        pixmap = QPixmap(size[0], size[1])
        pixmap.fill(QColor("#FF0000"))
        return "cache-key", pixmap

    monkeypatch.setattr(people_dashboard_cards, "request_cover_pixmap", _fake_request)
    widget._populate_cards()

    card = widget._board.visible_cards()[0]
    assert not card._cover_pixmap().isNull()
    assert calls == [
        (
            thumbnail_path,
            (
                people_dashboard_cards.CARD_WIDTH * 2,
                people_dashboard_cards.CARD_HEIGHT * 2,
            ),
        )
    ]


def test_group_card_requests_group_cover_before_collage(
    monkeypatch, qapp: QApplication, tmp_path: Path
) -> None:
    widget = PeopleDashboardWidget()
    cover_path = tmp_path / "group.jpg"
    alice = PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z")
    bob = PersonSummary("person-b", "Bob", "face-b", 2, None, "2024-01-01T00:00:01Z")
    widget._groups = [
        PeopleGroupSummary(
            group_id="group-ab",
            name="Alice and Bob",
            member_person_ids=("person-a", "person-b"),
            members=(alice, bob),
            asset_count=1,
            cover_asset_path=cover_path,
            created_at="2024-01-01T00:00:02Z",
        )
    ]

    cover_calls: list[tuple[Path, tuple[int, int]]] = []

    def _fake_request(path: Path, size: tuple[int, int]) -> tuple[str, QPixmap]:
        cover_calls.append((path, size))
        pixmap = QPixmap(size[0], size[1])
        pixmap.fill(QColor("#FF0000"))
        return "group-cover", pixmap

    def _fake_collage(**_kwargs) -> tuple[str, QPixmap | None]:
        raise AssertionError("group cover should be used before collage fallback")

    monkeypatch.setattr(people_dashboard_cards, "request_cover_pixmap", _fake_request)
    monkeypatch.setattr(people_dashboard_cards, "request_rendered_cover_pixmap", _fake_collage)

    widget._populate_groups()

    assert not widget._groups_board.visible_cards()[0]._cover_pixmap().isNull()
    assert cover_calls == [
        (
            cover_path,
            (
                people_dashboard_cards.GROUP_CARD_WIDTH * 2,
                people_dashboard_cards.GROUP_CARD_HEIGHT * 2,
            ),
        )
    ]


def test_unnamed_people_card_has_no_display_placeholder(qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    widget._summaries = [PersonSummary("person-a", None, "face-a", 3, None, "2024-01-01T00:00:00Z")]
    widget._populate_cards()

    card = widget._board.visible_cards()[0]

    assert card.display_name() == ""


def test_people_and_pet_card_badges_use_asset_count(qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    widget._summaries = [
        PersonSummary(
            "person-a",
            "Alice",
            "face-a",
            4,
            None,
            "2024-01-01T00:00:00Z",
            asset_count=2,
        )
    ]
    widget._pet_summaries = [
        PetSummary(
            "pet-a",
            "Miso",
            "det-a",
            5,
            None,
            "2024-01-01T00:00:01Z",
            asset_count=3,
        )
    ]

    widget._populate_cards()

    cards = widget._board.visible_cards()
    assert {card.identity_key: card._badge_count() for card in cards} == {
        "person:person-a": 2,
        "pet:pet-a": 3,
    }


def test_people_card_badge_falls_back_for_legacy_summary_object(qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    legacy_summary = SimpleNamespace(
        person_id="person-a",
        name="Alice",
        key_face_id="face-a",
        face_count=4,
        thumbnail_path=None,
        created_at="2024-01-01T00:00:00Z",
        is_hidden=False,
    )
    card = people_dashboard_cards.PeopleCard(
        board=widget._board,
        summary=legacy_summary,
        seed_index=0,
    )

    assert card._badge_count() == 4


def test_group_people_dialog_defaults_and_shift_selects_range(qapp: QApplication) -> None:
    summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z"),
        PersonSummary("person-b", "Bob", "face-b", 2, None, "2024-01-01T00:00:01Z"),
        PersonSummary("person-c", None, "face-c", 1, None, "2024-01-01T00:00:02Z"),
        PersonSummary("person-d", "Dana", "face-d", 1, None, "2024-01-01T00:00:03Z"),
    ]
    dialog = GroupPeopleDialog(summaries, initial_selected_ids=["person-b"])

    assert dialog.selected_person_ids() == ["person-b"]
    assert dialog.add_button.isEnabled() is False

    dialog._handle_tile_clicked(0, False)
    assert set(dialog.selected_person_ids()) == {"person-a", "person-b"}
    assert dialog.add_button.isEnabled() is True

    dialog._handle_tile_clicked(3, True)
    assert set(dialog.selected_person_ids()) == {
        "person-a",
        "person-b",
        "person-c",
        "person-d",
    }
    dialog.close()


def test_group_people_dialog_supports_single_selection_mode(qapp: QApplication) -> None:
    summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z"),
        PersonSummary("person-b", "Bob", "face-b", 2, None, "2024-01-01T00:00:01Z"),
    ]
    dialog = GroupPeopleDialog(
        summaries,
        title_text="Choose Someone Else",
        prompt_text="Assign this face to",
        confirm_text="Choose",
        min_selection=1,
        max_selection=1,
    )

    assert dialog.add_button.isEnabled() is False

    dialog._handle_tile_clicked(0, False)
    assert dialog.selected_person_ids() == ["person-a"]
    assert dialog.add_button.isEnabled() is True

    dialog._handle_tile_clicked(1, False)
    assert dialog.selected_person_ids() == ["person-b"]

    dialog.close()


def test_group_people_dialog_tile_updates_avatar_when_cover_ready(
    monkeypatch, qapp: QApplication, tmp_path: Path
) -> None:
    cache_key = "face-a-cache-key"

    class _FakeCoverCache(QObject):
        coverReady = Signal(str)

        def __init__(self) -> None:
            super().__init__()
            self._pixmaps: dict[str, QPixmap] = {}

        def cached_pixmap(self, cache_key: str) -> QPixmap | None:
            return self._pixmaps.get(cache_key)

    fake_cache = _FakeCoverCache()
    thumbnail_path = tmp_path / "face.jpg"
    summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, thumbnail_path, "2024-01-01T00:00:00Z"),
    ]

    def _fake_request(path: Path, _size: tuple[int, int]) -> tuple[str, QPixmap | None]:
        assert path == thumbnail_path
        return cache_key, None

    monkeypatch.setattr(people_dashboard_dialogs, "request_cover_pixmap", _fake_request)
    monkeypatch.setattr(people_dashboard_dialogs, "people_cover_cache", lambda: fake_cache)

    dialog = GroupPeopleDialog(summaries, dark_mode=False)
    tile = dialog._tiles[0]
    assert tile._avatar_pixmap() is None
    assert tile._avatar is None

    loaded = QPixmap(64, 64)
    loaded.fill(QColor("#00AA55"))
    fake_cache._pixmaps[cache_key] = loaded
    fake_cache.coverReady.emit(cache_key)
    qapp.processEvents()

    assert tile._avatar is loaded
    dialog.close()


def test_group_people_dialog_supports_light_and_dark_styles(qapp: QApplication) -> None:
    summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z"),
        PersonSummary("person-b", "Bob", "face-b", 2, None, "2024-01-01T00:00:01Z"),
    ]

    light_dialog = GroupPeopleDialog(summaries, dark_mode=False)
    dark_dialog = GroupPeopleDialog(summaries, dark_mode=True)

    assert light_dialog._dark_mode is False
    assert "#F5F6FA" in light_dialog._panel.styleSheet()
    assert "rgba(255, 255, 255, 0.98)" not in light_dialog._panel.styleSheet()
    assert light_dialog._panel.graphicsEffect() is None
    assert light_dialog._SHADOW_MAX_ALPHA == 18
    assert dark_dialog._dark_mode is True
    assert "#171B27" in dark_dialog._panel.styleSheet()
    assert dark_dialog._panel.graphicsEffect() is None

    light_dialog.close()
    dark_dialog.close()


def test_new_group_dialog_resolves_current_window_theme(
    monkeypatch,
    qapp: QApplication,
) -> None:
    class Theme:
        def __init__(self, mode: str) -> None:
            self.mode = mode

        def get_effective_theme_mode(self) -> str:
            return self.mode

    theme = Theme("light")
    shell = QWidget()
    shell.coordinator = SimpleNamespace(_context=SimpleNamespace(theme=theme, settings=None))
    widget = PeopleDashboardWidget(parent=shell)
    summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z"),
        PersonSummary("person-b", "Bob", "face-b", 2, None, "2024-01-01T00:00:01Z"),
    ]
    widget._summaries = summaries
    opened_dialogs: list[GroupPeopleDialog] = []

    class CapturingGroupPeopleDialog(GroupPeopleDialog):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            opened_dialogs.append(self)

        def exec(self) -> int:
            return 0

    monkeypatch.setattr(
        people_dashboard_widget,
        "GroupPeopleDialog",
        CapturingGroupPeopleDialog,
    )

    widget._open_group_dialog("person:person-a")
    light_dialog = opened_dialogs[-1]
    assert light_dialog._dark_mode is False
    assert "#F5F6FA" in light_dialog._panel.styleSheet()

    theme.mode = "dark"
    widget._open_group_dialog("person:person-a")
    dark_dialog = opened_dialogs[-1]
    assert dark_dialog._dark_mode is True
    assert "#171B27" in dark_dialog._panel.styleSheet()

    light_dialog.close()
    dark_dialog.close()
    widget.close()
    shell.close()


def test_group_people_dialog_has_no_background_overlay(qapp: QApplication) -> None:
    summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z"),
        PersonSummary("person-b", "Bob", "face-b", 2, None, "2024-01-01T00:00:01Z"),
    ]
    dialog = GroupPeopleDialog(summaries, dark_mode=False)
    dialog.show()
    qapp.processEvents()

    image = QImage(dialog.size(), QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    dialog.render(image)

    assert image.pixelColor(2, 2).alpha() == 0
    dialog.close()


def test_people_dashboard_popup_theme_uses_window_context(qapp: QApplication) -> None:
    class Theme:
        def __init__(self, mode: str) -> None:
            self.mode = mode

        def get_effective_theme_mode(self) -> str:
            return self.mode

    shell = QWidget()
    shell.coordinator = SimpleNamespace(
        _context=SimpleNamespace(theme=Theme("light"), settings=None)
    )
    widget = PeopleDashboardWidget(parent=shell)

    assert widget._uses_dark_theme() is False
    assert "#111111" in widget._groups_title.styleSheet()
    assert "#111111" in widget._people_title.styleSheet()

    shell.coordinator._context.theme.mode = "dark"
    widget._apply_theme_styles()

    assert widget._uses_dark_theme() is True
    assert "#F5F5F7" in widget._groups_title.styleSheet()
    assert "#F5F5F7" in widget._people_title.styleSheet()

    widget.close()
    shell.close()


def test_merge_confirm_dialog_respects_light_theme_context(qapp: QApplication) -> None:
    class Theme:
        def get_effective_theme_mode(self) -> str:
            return "light"

    shell = QWidget()
    shell.coordinator = SimpleNamespace(_context=SimpleNamespace(theme=Theme(), settings=None))
    widget = PeopleDashboardWidget(parent=shell)
    dialog = MergeConfirmDialog(
        1,
        parent=widget,
        title_text="Hide This Person?",
        body_text="Body",
        confirm_text="Hide Person",
    )

    assert dialog._dark_mode is False
    assert "rgba(255, 255, 255, 0.94)" in dialog._panel.styleSheet()

    dialog.close()
    widget.close()
    shell.close()


def test_groups_section_appears_above_people_and_emits_activation(qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    alice = PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z")
    bob = PersonSummary("person-b", "Bob", "face-b", 2, None, "2024-01-01T00:00:01Z")
    widget._summaries = [alice, bob]
    widget._groups = [
        PeopleGroupSummary(
            group_id="group-ab",
            name="Alice and Bob",
            member_person_ids=("person-a", "person-b"),
            members=(alice, bob),
            asset_count=1,
            cover_asset_path=None,
            created_at="2024-01-01T00:00:02Z",
        )
    ]

    activated: list[str] = []
    widget.groupActivated.connect(activated.append)
    widget._populate_groups()
    widget._populate_cards()

    assert widget._groups_section.isHidden() is False
    assert widget._content_layout.indexOf(widget._groups_section) < widget._content_layout.indexOf(
        widget._people_title
    )

    card = widget._group_cards["group-ab"]
    card.activated.emit(card.group_id)
    assert activated == ["group-ab"]


def test_group_and_people_cards_share_same_left_alignment(qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    alice = PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z")
    bob = PersonSummary("person-b", "Bob", "face-b", 2, None, "2024-01-01T00:00:01Z")
    widget._summaries = [alice, bob]
    widget._groups = [
        PeopleGroupSummary(
            group_id="group-ab",
            name="Alice and Bob",
            member_person_ids=("person-a", "person-b"),
            members=(alice, bob),
            asset_count=1,
            cover_asset_path=None,
            created_at="2024-01-01T00:00:02Z",
        )
    ]

    widget.resize(1200, 900)
    widget._populate_groups()
    widget._populate_cards()
    widget._empty.hide()
    widget._scroll.show()
    widget.show()
    qapp.processEvents()

    group_card = widget._group_cards["group-ab"]
    people_card = widget._board.visible_cards()[0]

    assert group_card.x() == CANVAS_MARGIN
    assert people_card.x() == CANVAS_MARGIN
    widget.close()


def test_status_message_updates_without_reloading_cards(tmp_path: Path, qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    widget._service.set_library_root(tmp_path)
    widget._summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z")
    ]
    widget._populate_cards()

    original_card = widget._board.visible_cards()[0]

    widget.set_status_message(FaceScanStatus(FaceScanStatusCode.SCANNING))

    assert widget._board.visible_cards()[0] is original_card
    assert "People: recognizing photos in the background" in widget._message.text()


def test_people_dashboard_retranslate_refreshes_loaded_text_without_reloading_cards(
    monkeypatch, tmp_path: Path, qapp: QApplication
) -> None:
    widget = PeopleDashboardWidget()
    widget._service.set_library_root(tmp_path)
    widget._summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z")
    ]
    widget._populate_cards()
    original_card = widget._board.visible_cards()[0]

    monkeypatch.setattr(
        people_dashboard_widget,
        "tr",
        lambda _context, source_text, *_args: f"XX:{source_text}",
    )

    widget.retranslate_ui()

    assert widget._title.text() == "XX:People & Pets"
    assert widget._refresh_button.text() == "XX:Refresh"
    assert widget._groups_title.text() == "XX:Groups"
    assert widget._people_title.text() == "XX:People & Pets"
    assert widget._message.text().startswith("XX:Click a person, pet, or group card")
    assert widget._board.visible_cards()[0] is original_card


def test_people_dashboard_retranslate_keeps_unbound_message_after_unbind(
    monkeypatch, tmp_path: Path, qapp: QApplication
) -> None:
    widget = PeopleDashboardWidget()
    widget._current_library_root = tmp_path
    widget._service.set_library_root(tmp_path)
    widget._summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z")
    ]
    widget._populate_cards()
    widget.set_library_root(None)

    monkeypatch.setattr(
        people_dashboard_widget,
        "tr",
        lambda _context, source_text, *_args: f"XX:{source_text}",
    )

    widget.retranslate_ui()

    assert widget._message.text() == "XX:Open a library to see people and pets."
    assert (
        widget._empty.text() == "XX:Open a library to see people and pets."
    )


def test_set_services_uses_injected_library_scoped_services(
    monkeypatch, qapp: QApplication, tmp_path: Path
) -> None:
    widget = PeopleDashboardWidget()
    service = PeopleService(tmp_path, asset_repository=object())
    pet_service = PetService(tmp_path, asset_repository=object())
    query_service = object()
    reloads: list[bool] = []
    monkeypatch.setattr(
        widget,
        "reload",
        lambda *, preserve_content=False: reloads.append(bool(preserve_content)),
    )

    widget.set_services(
        service,
        pet_service,
        query_service=query_service,
    )

    assert widget._service is service
    assert widget._pet_service is pet_service
    assert widget._query_service is query_service
    assert reloads == [False]


def test_people_dashboard_loader_reports_locked_database_without_raising(
    qapp: QApplication, tmp_path: Path
) -> None:
    del qapp

    class _LockedPeopleService:
        def library_root(self) -> Path:
            return tmp_path

        def load_dashboard(self, *, include_hidden: bool = False):
            del include_hidden
            raise sqlite3.OperationalError("database is locked")

    class _PetService:
        def load_dashboard(self, *, include_hidden: bool = False):
            del include_hidden
            return [], 0

    failures: list[tuple[int, int, object, bool]] = []
    signals = people_dashboard_widget._PeopleDashboardLoaderSignals()
    signals.failed.connect(
        lambda generation, index_version, error, retryable: failures.append(
            (generation, index_version, error, retryable)
        )
    )
    worker = people_dashboard_widget._PeopleDashboardLoaderWorker(
        generation=7,
        index_version=3,
        people_service=_LockedPeopleService(),
        pet_service=_PetService(),
        status_message=None,
        show_hidden_people=False,
        signals=signals,
    )

    worker.run()

    assert len(failures) == 1
    assert failures[0][0:2] == (7, 3)
    assert isinstance(failures[0][2], sqlite3.OperationalError)
    assert failures[0][3] is True


def test_people_dashboard_locked_load_schedules_retry(monkeypatch, qapp: QApplication) -> None:
    del qapp
    widget = PeopleDashboardWidget()
    widget._load_generation = 4
    widget._loading = True
    monkeypatch.setattr(widget, "isVisible", lambda: True)

    widget._on_load_failed(4, 2, sqlite3.OperationalError("database is locked"), True)

    assert widget._loading is False
    assert widget._pending_index_refresh is True
    assert widget._refresh_timer.isActive()
    assert widget._message.text() == (
        "People & Pets is updating in the background. This page will retry shortly."
    )
    widget._refresh_timer.stop()


def test_media_restore_requests_immediate_refresh_and_rejects_old_load(monkeypatch, qapp) -> None:
    widget = PeopleDashboardWidget()
    monkeypatch.setattr(widget, "isVisible", lambda: True)
    old_generation = widget._load_generation
    old_index_version = widget._index_version
    current = PersonSummary("A", "Alice", "FA", 1, None, "2024-01-01", asset_count=1)
    widget._summaries = [current]
    widget._loading = True
    widget.request_immediate_index_refresh()
    assert widget._refresh_timer.interval() == 0
    assert widget._loading is False
    widget._on_load_completed(old_generation, old_index_version, True, [], [], [], 0, 0, None)
    assert widget._summaries == [current]
    assert widget._pending_index_refresh
    reload = Mock()
    monkeypatch.setattr(widget, "reload", reload)
    widget._refresh_timer.stop()
    widget._flush_pending_refresh()
    assert widget._refresh_timer.interval() == 500
    reload.assert_called_once_with(preserve_content=True)
    widget.close()


def test_empty_pin_confirmation_defaults_to_keep_without_changing_merge_default(qapp) -> None:
    dialog = MergeConfirmDialog(
        1,
        title_text="Empty",
        body_text="No photos",
        confirm_text="Remove Pin",
        cancel_text="Keep Pin",
        default_to_cancel=True,
    )
    buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
    assert buttons["Keep Pin"].isDefault()
    assert not buttons["Remove Pin"].autoDefault()
    dialog.reject()


@pytest.mark.parametrize("visible", [False, True])
@pytest.mark.parametrize("outcome", ["populated", "empty", "failed"])
def test_index_refresh_rejects_queued_old_dashboard_result(
    monkeypatch, qapp: QApplication, visible: bool, outcome: str
) -> None:
    widget = PeopleDashboardWidget()
    current = PersonSummary("person-a", "Alice", "face-a", 1, None, "2024-01-01")
    stale = replace(current, name="Old name")
    widget._summaries = [current]
    widget._loading = True
    generation, index_version = widget._load_generation, widget._index_version
    reload = Mock()
    populate = Mock()
    show_failure = Mock()
    monkeypatch.setattr(widget, "isVisible", lambda: visible)
    monkeypatch.setattr(widget, "reload", reload)
    monkeypatch.setattr(widget, "_begin_incremental_population", populate)
    monkeypatch.setattr(widget, "_set_load_failure_message", show_failure)
    try:
        widget.schedule_index_refresh()
        if outcome == "failed":
            widget._on_load_failed(generation, index_version, RuntimeError("old failure"), False)
        else:
            widget._on_load_completed(
                generation,
                index_version,
                True,
                [stale] if outcome == "populated" else [],
                [],
                [],
                0,
                0,
                None,
            )

        assert widget._summaries == [current]
        assert widget._loading is False
        assert widget._pending_index_refresh is True
        assert widget._loaded_index_version < widget._index_version
        assert widget._refresh_timer.isActive() == visible
        populate.assert_not_called()
        show_failure.assert_not_called()
        widget._refresh_timer.stop()
        widget._flush_pending_refresh()
        if not visible:
            reload.assert_not_called()
            monkeypatch.setattr(widget, "isVisible", lambda: True)
            widget._flush_pending_refresh()
        reload.assert_called_once_with(preserve_content=True)

        fresh = replace(current, asset_count=2)
        widget._on_load_completed(
            generation, widget._index_version, True, [fresh], [], [], 0, 0, None
        )
        assert widget._summaries == [fresh]
        assert widget._pending_index_refresh is False
        assert widget._loaded_index_version == widget._index_version
        populate.assert_called_once_with()
    finally:
        widget.close()


@pytest.mark.parametrize(
    ("retryable", "chinese_text", "german_text"),
    [
        (
            True,
            "人物与宠物数据正在后台更新，此页面将稍后重试。",
            "„Personen & Haustiere“ wird im Hintergrund aktualisiert. "
            "Die Seite versucht es in Kürze erneut.",
        ),
        (
            False,
            "无法加载人物与宠物。请尝试刷新页面。",
            "„Personen & Haustiere“ konnte nicht geladen werden. Bitte aktualisieren Sie die Seite.",
        ),
    ],
    ids=["busy", "error"],
)
def test_people_pets_load_failure_message_survives_retranslation(
    tmp_path: Path,
    dashboard_translations: TranslationManager,
    retryable: bool,
    chinese_text: str,
    german_text: str,
) -> None:
    widget = PeopleDashboardWidget()
    widget._service.set_library_root(tmp_path)
    dashboard_translations.languageChanged.connect(widget.retranslate_ui)

    widget._on_load_failed(0, 0, RuntimeError("test error"), retryable)

    for language, expected in (("zh-CN", chinese_text), ("de", german_text)):
        dashboard_translations.set_language(language)
        assert widget._message.text() == expected
        assert widget._empty.text() == expected

    widget._on_load_completed(0, 0, True, [], [], [], 0, 0, None)
    assert widget._empty.text() == (
        "Noch keine Personen oder Haustiere zum Anzeigen."
    )


def test_pet_scan_status_retranslates_without_another_scan(
    monkeypatch,
    tmp_path: Path,
    dashboard_translations: TranslationManager,
) -> None:
    monkeypatch.setenv("IPHOTO_PET_SCAN_DISABLED", "1")
    widget = PeopleDashboardWidget()
    widget._service.set_library_root(tmp_path)
    dashboard_translations.languageChanged.connect(widget.retranslate_ui)
    reload = Mock()
    monkeypatch.setattr(widget, "reload", reload)
    worker = PetScanWorker(tmp_path, pet_service=widget._pet_service)
    manager = LibraryRuntimeController()
    manager._current_pet_scanner = worker
    manager._connect_recognition_worker(worker, "pet")
    manager.petScanStatusChanged.connect(widget.set_pet_status_message)
    try:
        dashboard_translations.set_language("de")
        worker.run()
        assert manager.pet_scan_status_message() == PetScanStatus(PetScanStatusCode.DISABLED)
        for language, expected in (
            ("de", "Haustiere: Erkennung ist ausgeschaltet."),
            ("zh-CN", "宠物：识别已关闭。"),
            ("system", "Pets: recognition is turned off."),
        ):
            dashboard_translations.set_language(language)
            assert widget._message.text().endswith(expected)
            assert widget._empty.text().endswith(expected)
        reload.assert_not_called()
    finally:
        widget.shutdown()
        manager.shutdown()


def test_pet_scan_pause_retranslates_and_preserves_reason(
    tmp_path: Path, dashboard_translations: TranslationManager
) -> None:
    widget = PeopleDashboardWidget()
    widget._service.set_library_root(tmp_path)
    dashboard_translations.languageChanged.connect(widget.retranslate_ui)
    reason = "Could not read {asset}.jpg"
    dashboard_translations.set_language("de")
    widget.set_pet_status_message(PetScanStatus(PetScanStatusCode.PAUSED, reason))
    assert widget._empty.text().endswith(
        "Haustiere: Erkennung angehalten. Versuchen Sie es mit „Erneut scannen“ "
        "oder öffnen Sie die Bibliothek erneut."
    )
    assert widget._empty.toolTip() == reason
    assert reason not in widget._empty.text()

    dashboard_translations.set_language("zh-CN")
    assert widget._empty.text().endswith("宠物：识别已暂停。请尝试重新扫描或重新打开图库。")
    assert widget._empty.toolTip() == reason


def test_person_menu_shows_pin_action_when_pinned_service_is_available(
    tmp_path: Path, qapp: QApplication
) -> None:
    settings = SettingsManager(path=tmp_path / "settings.json")
    settings.load()
    pinned_service = PinnedItemsService(settings)
    widget = PeopleDashboardWidget()
    widget._current_library_root = tmp_path
    widget._service.set_library_root(tmp_path)
    widget.set_pinned_service(pinned_service)
    summary = PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z")

    menu = widget._build_card_menu(summary)

    assert "Pin" in [action.text() for action in menu.actions()]


def test_pin_unnamed_person_prompts_for_name_and_persists_pin(
    monkeypatch, tmp_path: Path, qapp: QApplication
) -> None:
    settings = SettingsManager(path=tmp_path / "settings.json")
    settings.load()
    pinned_service = PinnedItemsService(settings)
    widget = PeopleDashboardWidget()
    widget._current_library_root = tmp_path
    widget._service.set_library_root(tmp_path)
    widget.set_pinned_service(pinned_service)
    summary = PersonSummary("person-a", None, "face-a", 3, None, "2024-01-01T00:00:00Z")

    renamed: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        widget._service, "rename_cluster", lambda person_id, name: renamed.append((person_id, name))
    )
    monkeypatch.setattr(widget, "reload", lambda **_kwargs: None)
    get_text = Mock(return_value=("  Alice  ", True))
    monkeypatch.setattr(QInputDialog, "getText", get_text)

    widget._toggle_person_pin(summary)

    get_text.assert_called_once_with(widget, "Name This Person", "Name:", text="")
    assert renamed == [("person-a", "Alice")]
    pinned = pinned_service.items_for_library(tmp_path)
    assert [(item.kind, item.item_id, item.label) for item in pinned] == [
        ("person", "person-a", "Alice")
    ]


@pytest.mark.parametrize(
    ("prompt_result", "rename_result", "warning"),
    [
        pytest.param(("  Miso  ", True), True, None, id="name-and-pin"),
        pytest.param(("", False), None, None, id="cancel"),
        pytest.param(
            ("   ", True),
            None,
            "A name is required before pinning this pet.",
            id="blank-name",
        ),
        pytest.param(
            ("Miso", True),
            False,
            "Could not save the pet's name. Please try again.",
            id="save-failed",
        ),
    ],
)
def test_pin_unnamed_pet_requires_a_saved_name(
    monkeypatch,
    tmp_path: Path,
    qapp: QApplication,
    prompt_result: tuple[str, bool],
    rename_result: bool | None,
    warning: str | None,
) -> None:
    settings = SettingsManager(path=tmp_path / "settings.json")
    settings.load()
    pins = PinnedItemsService(settings)
    widget = PeopleDashboardWidget()
    widget._service.set_library_root(tmp_path)
    widget.set_pinned_service(pins)
    summary = PetSummary("pet-a", None, "det-a", 2, None, "2024-01-01T00:00:00Z")
    widget._pet_summaries = [summary]
    get_text = Mock(return_value=prompt_result)
    rename_pet = Mock(return_value=rename_result)
    show_warning = Mock()
    reload = Mock()
    monkeypatch.setattr(QInputDialog, "getText", get_text)
    monkeypatch.setattr(widget._pet_service, "rename_pet", rename_pet)
    monkeypatch.setattr(people_dashboard_widget.dialogs, "show_warning", show_warning)
    monkeypatch.setattr(widget, "reload", reload)

    menu = widget._build_pet_menu(summary)
    next(action for action in menu.actions() if action.data() == "toggle_pet_pin").trigger()

    get_text.assert_called_once_with(widget, "Name This Pet", "Name:", text="")
    if rename_result is None:
        rename_pet.assert_not_called()
    else:
        rename_pet.assert_called_once_with("pet-a", "Miso")
    if warning is None:
        show_warning.assert_not_called()
    else:
        show_warning.assert_called_once_with(widget, warning)

    pinned = pins.items_for_library(tmp_path)
    if rename_result:
        assert [(item.kind, item.item_id, item.label) for item in pinned] == [
            ("pet", "pet-a", "Miso")
        ]
        reload.assert_called_once_with(preserve_content=True)
    else:
        assert not pinned
        reload.assert_not_called()


def test_hidden_person_pin_shows_warning_and_does_not_persist(
    monkeypatch, tmp_path: Path, qapp: QApplication
) -> None:
    settings = SettingsManager(path=tmp_path / "settings.json")
    settings.load()
    pinned_service = PinnedItemsService(settings)
    widget = PeopleDashboardWidget()
    widget._current_library_root = tmp_path
    widget._service.set_library_root(tmp_path)
    widget.set_pinned_service(pinned_service)
    summary = PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z")

    warnings: list[str] = []
    monkeypatch.setattr(
        widget._service, "pin_block_reason", lambda _person_id: "Pinned is blocked."
    )
    monkeypatch.setattr(
        people_dashboard_widget.dialogs,
        "show_warning",
        lambda _parent, message, title="iPhoto": warnings.append(message),
    )

    widget._toggle_person_pin(summary)

    assert warnings == ["Pinned is blocked."]
    assert pinned_service.items_for_library(tmp_path) == []


def test_group_menu_contains_disband_action(qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    summary = PeopleGroupSummary(
        group_id="group-a",
        name="Alice and Bob",
        member_person_ids=("person-a", "person-b"),
        members=(),
        asset_count=1,
        cover_asset_path=None,
        created_at="2024-01-01T00:00:00Z",
    )

    menu = widget._build_group_menu(summary)

    assert "Disband Group" in [action.text() for action in menu.actions()]


def test_merge_person_blocks_different_hidden_state(qapp: QApplication, monkeypatch) -> None:
    widget = PeopleDashboardWidget()
    widget._summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z", True),
        PersonSummary("person-b", "Bob", "face-b", 2, None, "2024-01-01T00:00:01Z", False),
    ]

    choices = widget._merge_choices("person", "person-a")

    assert choices == []
    warning = Mock()
    confirm = Mock()
    monkeypatch.setattr(people_dashboard_widget.dialogs, "show_warning", warning)
    monkeypatch.setattr(MergeConfirmDialog, "confirm", confirm)
    assert not widget._confirm_merge("person:person-a", "person:person-b")
    warning.assert_called_once()
    assert warning.call_args.kwargs["title"] == "Cannot Merge Cards"
    confirm.assert_not_called()


def test_merge_person_reuses_group_people_dialog(monkeypatch, qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    widget._summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z"),
        PersonSummary("person-b", "Bob", "face-b", 2, None, "2024-01-01T00:00:01Z"),
    ]

    dialog_calls: list[dict[str, object]] = []
    confirmed: list[tuple[str, str]] = []

    class _FakeDialog:
        def __init__(self, summaries, **kwargs) -> None:
            dialog_calls.append({"summaries": summaries, "kwargs": kwargs})

        def exec(self) -> int:
            return 1

        def selected_person_ids(self) -> list[str]:
            return ["person:person-b"]

    monkeypatch.setattr(people_dashboard_widget, "GroupPeopleDialog", _FakeDialog)
    monkeypatch.setattr(
        widget,
        "_confirm_merge",
        lambda source_person_id, target_person_id: (
            confirmed.append((source_person_id, target_person_id)) or True
        ),
    )

    menu = widget._build_card_menu(widget._summaries[0])
    next(action for action in menu.actions() if action.data() == "merge").trigger()

    assert len(dialog_calls) == 1
    assert [summary.person_id for summary in dialog_calls[0]["summaries"]] == ["person:person-b"]
    assert dialog_calls[0]["kwargs"]["title_text"] == "Merge Person"
    assert dialog_calls[0]["kwargs"]["prompt_text"] == "Merge into"
    assert dialog_calls[0]["kwargs"]["confirm_text"] == "Choose"
    assert dialog_calls[0]["kwargs"]["min_selection"] == 1
    assert dialog_calls[0]["kwargs"]["max_selection"] == 1
    assert confirmed == [("person:person-a", "person:person-b")]


def test_cross_identity_merge_invalidates_query_cache_before_reload(
    monkeypatch, qapp: QApplication
) -> None:
    widget = PeopleDashboardWidget()
    widget._summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z")
    ]
    widget._pet_summaries = [PetSummary("pet-a", "Miso", "det-a", 1, None, "2024-01-01T00:00:01Z")]
    widget._query_service = Mock()
    merge_result = IdentityMergeOutcome(
        True,
        IdentityRef("person", "person-a"),
        IdentityRef("pet", "pet-a"),
        refresh_policy=IdentityMergeRefreshPolicy.IMMEDIATE,
    )
    monkeypatch.setattr(
        widget._merge_service,
        "merge",
        Mock(return_value=merge_result),
    )
    monkeypatch.setattr(MergeConfirmDialog, "confirm", staticmethod(lambda *_args: True))
    monkeypatch.setattr(widget, "_remap_pinned_identity", Mock())
    monkeypatch.setattr(widget, "reload", Mock())

    assert widget._confirm_merge("person:person-a", "pet:pet-a") is True

    widget._merge_service.merge.assert_called_once_with(
        "person:person-a",
        "pet:pet-a",
    )
    widget._query_service.invalidate.assert_called_once_with()
    widget.reload.assert_called_once_with(preserve_content=True)


def test_merge_recovery_pending_uses_distinct_information_message(
    monkeypatch,
    qapp: QApplication,
) -> None:
    widget = PeopleDashboardWidget()
    widget._summaries = [
        PersonSummary("person-a", "Alice", "face-a", 1, None, "2024-01-01T00:00:00Z")
    ]
    widget._pet_summaries = [PetSummary("pet-a", "Miso", "det-a", 1, None, "2024-01-01T00:00:01Z")]
    outcome = IdentityMergeOutcome(
        False,
        IdentityRef("person", "person-a"),
        IdentityRef("pet", "pet-a"),
        IdentityMergeFailure.RECOVERY_PENDING,
    )
    monkeypatch.setattr(widget._merge_service, "merge", Mock(return_value=outcome))
    monkeypatch.setattr(MergeConfirmDialog, "confirm", staticmethod(lambda *_args: True))
    messages: list[tuple[str, str]] = []
    monkeypatch.setattr(
        people_dashboard_widget.dialogs,
        "show_information",
        lambda _parent, message, title="iPhoto": messages.append((title, message)),
    )

    assert widget._confirm_merge("person:person-a", "pet:pet-a") is False
    assert messages == [
        (
            "Recognition Busy",
            "Recognition data is still recovering. Please try again shortly.",
        )
    ]


def test_merge_person_dialog_includes_same_hidden_people_and_pets(
    monkeypatch, qapp: QApplication
) -> None:
    widget = PeopleDashboardWidget()
    widget._summaries = [
        PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z"),
        PersonSummary("person-b", "Bob", "face-b", 2, None, "2024-01-01T00:00:01Z"),
    ]
    widget._pet_summaries = [
        PetSummary("pet-a", "Miso", "det-a", 1, None, "2024-01-01T00:00:02Z"),
    ]

    dialog_calls: list[list[str]] = []

    class _FakeDialog:
        def __init__(self, summaries, **_kwargs) -> None:
            dialog_calls.append([summary.person_id for summary in summaries])

        def exec(self) -> int:
            return 0

    monkeypatch.setattr(people_dashboard_widget, "GroupPeopleDialog", _FakeDialog)

    widget._merge_person(widget._summaries[0])

    assert dialog_calls == [["person:person-b", "pet:pet-a"]]


def test_merge_pet_dialog_includes_all_same_hidden_pets(monkeypatch, qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    widget._pet_summaries = [
        PetSummary("pet-a", "Miso", "det-a", 1, None, "2024-01-01T00:00:00Z"),
        PetSummary("pet-b", "Nori", "det-b", 1, None, "2024-01-01T00:00:01Z"),
    ]

    dialog_calls: list[list[str]] = []

    class _FakeDialog:
        def __init__(self, summaries, **_kwargs) -> None:
            dialog_calls.append([summary.person_id for summary in summaries])

        def exec(self) -> int:
            return 0

    monkeypatch.setattr(people_dashboard_widget, "GroupPeopleDialog", _FakeDialog)

    widget._merge_pet(widget._pet_summaries[0])

    assert dialog_calls == [["pet:pet-b"]]


def test_right_click_pet_to_pet_uses_typed_merge_service_once(
    monkeypatch,
    qapp: QApplication,
) -> None:
    widget = PeopleDashboardWidget()
    widget._pet_summaries = [
        PetSummary("pet-a", "Miso", "det-a", 1, None, "2024-01-01T00:00:00Z"),
        PetSummary("pet-b", "Nori", "det-b", 1, None, "2024-01-01T00:00:01Z"),
    ]
    widget._populate_cards()

    class _FakeDialog:
        def __init__(self, _summaries, **_kwargs) -> None:
            pass

        def exec(self) -> int:
            return 1

        def selected_person_ids(self) -> list[str]:
            return ["pet:pet-b"]

    merge = Mock(
        return_value=IdentityMergeOutcome(
            True,
            IdentityRef("pet", "pet-a"),
            IdentityRef("pet", "pet-b"),
            refresh_policy=IdentityMergeRefreshPolicy.SNAPSHOT,
            pet_redirects={"pet-a": "pet-b"},
        )
    )
    monkeypatch.setattr(people_dashboard_widget, "GroupPeopleDialog", _FakeDialog)
    monkeypatch.setattr(MergeConfirmDialog, "confirm", staticmethod(lambda *_args: True))
    monkeypatch.setattr(widget._merge_service, "merge", merge)
    monkeypatch.setattr(widget, "reload", Mock())

    menu = widget._build_pet_menu(widget._pet_summaries[0])
    next(action for action in menu.actions() if action.data() == "merge_pet").trigger()

    merge.assert_called_once_with("pet:pet-a", "pet:pet-b")
    widget.reload.assert_not_called()
    assert [card.identity_key for card in widget._board.visible_cards()] == ["pet:pet-b"]


def test_merge_pet_choices_exclude_different_hidden_state(qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    widget._pet_summaries = [
        PetSummary("pet-a", "Miso", "det-a", 1, None, "2024-01-01T00:00:00Z", True),
        PetSummary("pet-b", "Nori", "det-b", 1, None, "2024-01-01T00:00:01Z", False),
    ]

    choices = widget._merge_choices("pet", "pet-a")

    assert choices == []


@pytest.mark.parametrize(
    ("name", "species", "expected"),
    [
        (None, "cat", ""),
        (None, "dog", ""),
        (None, None, ""),
        ("Miso", "cat", "Miso"),
    ],
)
def test_pet_card_has_no_unconfirmed_placeholder_label(
    qapp: QApplication,
    name: str | None,
    species: str | None,
    expected: str,
) -> None:
    widget = PeopleDashboardWidget()
    card = people_dashboard_cards.PetCard(
        board=widget._board,
        summary=PetSummary(
            "pet-a",
            name,
            "det-a",
            1,
            None,
            "2024-01-01T00:00:00Z",
            profile_state="unstable",
            species_label=species,
        ),
        seed_index=0,
    )

    assert card.display_name() == expected


def test_pet_card_profile_state_does_not_change_rendering(qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()

    def _render_card(profile_state: str) -> QImage:
        card = people_dashboard_cards.PetCard(
            board=widget._board,
            summary=PetSummary(
                "pet-a",
                None,
                "det-a",
                3,
                None,
                "2024-01-01T00:00:00Z",
                asset_count=3,
                profile_state=profile_state,
                species_label="cat",
            ),
            seed_index=0,
        )
        artwork = QPixmap(card.size())
        artwork.fill(QColor("#708090"))
        card._artwork = artwork

        card.show()
        qapp.processEvents()
        image = card.grab().toImage()
        card.close()
        return image

    stable_image = _render_card("stable")
    unstable_image = _render_card("unstable")

    assert (
        stable_image.pixelColor(stable_image.width() // 2, stable_image.height() // 2).alpha() > 0
    )
    assert stable_image == unstable_image


def test_toggle_person_hidden_updates_service_and_reloads(monkeypatch, qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    widget._query_service = Mock()
    summary = PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z")

    toggles: list[tuple[str, bool]] = []
    reloads: list[bool] = []
    monkeypatch.setattr(
        widget._service,
        "set_cluster_hidden",
        lambda person_id, hidden: toggles.append((person_id, hidden)) or True,
    )
    monkeypatch.setattr(
        MergeConfirmDialog,
        "confirm_action",
        classmethod(lambda cls, **_kwargs: True),
    )
    monkeypatch.setattr(
        widget,
        "reload",
        lambda *, preserve_content=False: reloads.append(bool(preserve_content)),
    )

    widget._toggle_person_hidden(summary)

    assert toggles == [("person-a", True)]
    widget._query_service.invalidate.assert_called_once_with()
    assert reloads == [False]


def test_toggle_person_hidden_uses_confirmation_popup(monkeypatch, qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    summary = PersonSummary("person-a", "Alice", "face-a", 3, None, "2024-01-01T00:00:00Z")

    confirms: list[tuple[str, str, str]] = []
    toggles: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        MergeConfirmDialog,
        "confirm_action",
        classmethod(
            lambda cls, *, item_count, parent=None, title_text, body_text, confirm_text: (
                confirms.append((title_text, body_text, confirm_text)) or True
            )
        ),
    )
    monkeypatch.setattr(
        widget._service,
        "set_cluster_hidden",
        lambda person_id, hidden: toggles.append((person_id, hidden)) or True,
    )
    monkeypatch.setattr(widget, "reload", lambda **_kwargs: None)

    widget._toggle_person_hidden(summary)

    assert confirms == [
        (
            "Hide This Person?",
            "Hiding Alice will remove them from the People view until you choose Show Hidden People or unhide them.",
            "Hide Person",
        )
    ]
    assert toggles == [("person-a", True)]


def test_disband_group_uses_confirmation_popup_and_deletes(monkeypatch, qapp: QApplication) -> None:
    widget = PeopleDashboardWidget()
    summary = PeopleGroupSummary(
        group_id="group-a",
        name="Alice and Bob",
        member_person_ids=("person-a", "person-b"),
        members=(),
        asset_count=1,
        cover_asset_path=None,
        created_at="2024-01-01T00:00:00Z",
    )

    confirms: list[tuple[str, str, str]] = []
    deletions: list[str] = []
    reloads: list[bool] = []
    monkeypatch.setattr(widget, "_is_group_pinned", lambda _group_id: False)
    monkeypatch.setattr(
        MergeConfirmDialog,
        "confirm_action",
        classmethod(
            lambda cls, *, item_count, parent=None, title_text, body_text, confirm_text: (
                confirms.append((title_text, body_text, confirm_text)) or True
            )
        ),
    )
    monkeypatch.setattr(
        widget._service,
        "delete_group",
        lambda group_id: deletions.append(group_id) or True,
    )
    monkeypatch.setattr(
        widget,
        "reload",
        lambda *, preserve_content=False: reloads.append(bool(preserve_content)),
    )

    menu = widget._build_group_menu(summary)
    next(action for action in menu.actions() if action.data() == "disband_group").trigger()

    assert confirms == [
        (
            "Disband This Group?",
            "Disbanding Alice and Bob will remove the group but keep all of its people and photos.",
            "Disband Group",
        )
    ]
    assert deletions == ["group-a"]
    assert reloads == [False]


def test_pinned_group_disband_shows_warning_and_does_not_delete(
    monkeypatch, tmp_path: Path, qapp: QApplication
) -> None:
    settings = SettingsManager(path=tmp_path / "settings.json")
    settings.load()
    pinned_service = PinnedItemsService(settings)
    widget = PeopleDashboardWidget()
    widget._current_library_root = tmp_path
    widget._service.set_library_root(tmp_path)
    widget.set_pinned_service(pinned_service)
    pinned_service.pin_group("group-a", "Group 1", library_root=tmp_path)
    summary = PeopleGroupSummary(
        group_id="group-a",
        name="Alice and Bob",
        member_person_ids=("person-a", "person-b"),
        members=(),
        asset_count=1,
        cover_asset_path=None,
        created_at="2024-01-01T00:00:00Z",
    )

    warnings: list[str] = []
    deletions: list[str] = []
    monkeypatch.setattr(
        people_dashboard_widget.dialogs,
        "show_warning",
        lambda _parent, message, title="iPhoto": warnings.append(message),
    )
    monkeypatch.setattr(
        widget._service,
        "delete_group",
        lambda group_id: deletions.append(group_id) or True,
    )

    widget._disband_group(summary)

    assert warnings == ["Pinned groups can't be disbanded until they are unpinned."]
    assert deletions == []


def test_pin_unnamed_group_uses_generated_sidebar_label(tmp_path: Path, qapp: QApplication) -> None:
    settings = SettingsManager(path=tmp_path / "settings.json")
    settings.load()
    pinned_service = PinnedItemsService(settings)
    widget = PeopleDashboardWidget()
    widget._current_library_root = tmp_path
    widget._service.set_library_root(tmp_path)
    widget.set_pinned_service(pinned_service)
    summary = PeopleGroupSummary(
        group_id="group-a",
        name="",
        member_person_ids=("person-a", "person-b"),
        members=(),
        asset_count=1,
        cover_asset_path=None,
        created_at="2024-01-01T00:00:00Z",
    )

    widget._toggle_group_pin(summary)

    pinned = pinned_service.items_for_library(tmp_path)
    assert len(pinned) == 1
    assert pinned[0].kind == "group"
    assert pinned[0].label == "Group 1"


def test_empty_dashboard_keeps_both_recognition_states_visible(tmp_path, qapp):
    widget = PeopleDashboardWidget()
    widget._service.set_library_root(tmp_path)
    widget._last_pending_faces = 18
    widget.set_pet_status_message(PetScanStatus(PetScanStatusCode.DISABLED))

    assert "People: waiting to start recognition." in widget._empty.text()
    assert "Pets: recognition is turned off." in widget._empty.text()
    assert "background" not in widget._empty.text()
    assert widget._message.isHidden()
    widget.shutdown()


@pytest.mark.parametrize("current", [None, FaceScanStatus(FaceScanStatusCode.SCANNING)])
def test_old_dashboard_snapshot_cannot_restore_a_cleared_scan_warning(tmp_path, qapp, current):
    widget = PeopleDashboardWidget()
    widget._service.set_library_root(tmp_path)
    widget.set_status_message(current)
    stale = FaceScanStatus(FaceScanStatusCode.MODELS_REQUIRED, "old model warning")

    widget._on_load_completed(0, 0, True, [], [], [], 18, 0, stale)

    assert "need attention" not in widget._empty.text()
    assert widget._status_message == current
    if current is None:
        assert "waiting to start" in widget._empty.text()
    else:
        assert "recognizing photos" in widget._empty.text()
    widget.shutdown()


def test_model_recovery_replaces_install_advice_without_masking_people_progress(tmp_path, qapp):
    widget = PeopleDashboardWidget()
    widget._service.set_library_root(tmp_path)
    widget.set_status_message(FaceScanStatus(FaceScanStatusCode.SCANNING))
    detail = "Pet scanning unavailable: missing model at C:/models. Install the extension."
    widget.set_pet_status_message(PetScanStatus(PetScanStatusCode.MODELS_REQUIRED, detail))
    assert detail in widget._empty.toolTip()
    widget.set_models_installing(True)

    text = widget._empty.text()
    assert "Preparing People & Pets models" in text
    assert "People: recognizing photos" in text
    assert "need attention" not in text
    assert detail not in text
    assert detail not in widget._empty.toolTip()

    widget.set_models_installing(False)
    assert "Pets: recognition models need attention" in widget._empty.text()
    assert "People: recognizing photos" in widget._empty.text()
    assert detail in widget._empty.toolTip()
    widget.shutdown()


def test_recognition_error_stays_visible_when_other_cards_exist(tmp_path, qapp):
    widget = PeopleDashboardWidget()
    widget._service.set_library_root(tmp_path)
    widget._summaries = [PersonSummary("alice", "Alice", "face-a", 2, None, "2024-01-01")]
    widget._populate_cards()
    card = widget._board.visible_cards()[0]
    detail = "Install the optional ONNX recognition runtime"

    widget.set_pet_status_message(PetScanStatus(PetScanStatusCode.RUNTIME_UNAVAILABLE, detail))

    assert "Pets: recognition cannot run right now" in widget._message.text()
    assert detail not in widget._message.text()
    assert detail in widget._message.toolTip()
    assert widget._board.visible_cards()[0] is card
    widget.shutdown()


def test_live_status_updates_while_a_dashboard_read_preserves_cards(tmp_path, qapp):
    widget = PeopleDashboardWidget()
    widget._service.set_library_root(tmp_path)
    person = PersonSummary("alice", "Alice", "face-a", 2, None, "2024-01-01")
    widget._on_load_completed(0, 0, True, [person], [], [], 0, 0, None)
    card = widget._board.visible_cards()[0]
    widget._loading = True

    widget.set_status_message(FaceScanStatus(FaceScanStatusCode.RUNTIME_UNAVAILABLE, "old failure"))
    assert "cannot run right now" in widget._message.text()
    widget.set_status_message(FaceScanStatus(FaceScanStatusCode.PREPARING))

    assert "preparing recognition" in widget._message.text()
    assert "cannot run right now" not in widget._message.text()
    assert widget._message.toolTip() == ""
    assert widget._board.visible_cards()[0] is card
    widget.shutdown()


@pytest.mark.parametrize("retryable", [True, False])
def test_empty_load_error_is_not_duplicated_in_the_header(tmp_path, qapp, retryable):
    widget = PeopleDashboardWidget()
    widget._service.set_library_root(tmp_path)
    widget._empty.setToolTip("old model error")

    widget._on_load_failed(0, 0, RuntimeError("read failed"), retryable)

    assert widget._message.isHidden()
    assert not widget._empty.isHidden()
    assert widget._empty.toolTip() == ""
    widget.shutdown()


def test_empty_completed_dashboard_does_not_request_another_scan(tmp_path, qapp):
    widget = PeopleDashboardWidget()
    widget._service.set_library_root(tmp_path)
    widget.set_status_message(FaceScanStatus(FaceScanStatusCode.COMPLETED))
    widget.set_pet_status_message(PetScanStatus(PetScanStatusCode.COMPLETED))

    assert widget._empty.text() == "No people or pets to show yet."
    assert widget._message.isHidden()
    widget.shutdown()


def test_unstructured_status_does_not_guess_a_failure_state(tmp_path, qapp):
    widget = PeopleDashboardWidget()
    widget._service.set_library_root(tmp_path)
    widget.set_status_message("Starting a custom recognition worker")

    assert "point to this message" in widget._empty.text()
    assert "paused" not in widget._empty.text()
    assert "unavailable" not in widget._empty.text()
    assert widget._empty.toolTip() == "Starting a custom recognition worker"
    widget.shutdown()


@pytest.mark.parametrize("code", list(FaceScanStatusCode))
def test_every_scan_state_retranslates_without_reloading_cards(
    tmp_path, dashboard_translations, monkeypatch, code,
):
    widget = PeopleDashboardWidget()
    widget._service.set_library_root(tmp_path)
    dashboard_translations.languageChanged.connect(widget.retranslate_ui)
    reload = Mock()
    monkeypatch.setattr(widget, "reload", reload)
    detail = "Install diagnostic at C:/model files"
    widget.set_status_message(FaceScanStatus(code, detail))

    for language in ("zh-CN", "de"):
        dashboard_translations.set_language(language)
        text = widget._empty.text()
        assert "No people or pets to show yet." not in text
        assert "People:" not in text
        assert detail not in text
        assert widget._empty.toolTip() == detail
    reload.assert_not_called()
    widget.shutdown()
