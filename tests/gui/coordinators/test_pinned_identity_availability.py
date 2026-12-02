from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from iPhoto.domain.models.query import AssetQuery
from iPhoto.domain.recognition_availability import IdentityAvailability
from iPhoto.gui.coordinators.navigation_coordinator import NavigationCoordinator
from iPhoto.gui.services.pinned_items_service import PinnedSidebarItem
from iPhoto.gui.ui.widgets.people_dashboard_dialogs import MergeConfirmDialog


@pytest.fixture
def navigation(tmp_path, monkeypatch, qapp):
    queries = SimpleNamespace(revision=1, validate_identity_availability=Mock())
    context = SimpleNamespace(
        library=SimpleNamespace(root=lambda: tmp_path),
        library_session=SimpleNamespace(library_root=tmp_path, recognition_queries=queries),
    )
    gallery = MagicMock()
    pins = MagicMock()
    coordinator = NavigationCoordinator(
        sidebar=MagicMock(),
        router=MagicMock(),
        gallery_vm=gallery,
        context=context,
        facade=MagicMock(),
        pinned_items_service=pins,
    )
    jobs = []
    monkeypatch.setattr(coordinator._pin_check_pool, "start", jobs.append)
    monkeypatch.setattr(coordinator._identity_refresh_pool, "start", jobs.append)
    warning = Mock()
    monkeypatch.setattr(
        "iPhoto.gui.coordinators.navigation_coordinator.dialogs.show_warning", warning
    )
    yield coordinator, queries, gallery, pins, jobs, warning, context
    coordinator._pin_check_pool.waitForDone(1000)
    coordinator._identity_refresh_pool.waitForDone(1000)


def result(root, state, *, ids=(), revision=1):
    return IdentityAvailability(root, "person:A", state, ids, 1, revision)


def test_keep_empty_pin_opens_empty_gallery_and_prompts_on_every_click(
    navigation, tmp_path, monkeypatch
):
    coordinator, queries, gallery, pins, jobs, warning, _ = navigation
    queries.validate_identity_availability.return_value = result(tmp_path, "empty")
    confirm = Mock(return_value=False)
    monkeypatch.setattr(MergeConfirmDialog, "confirm_action", confirm)
    item = PinnedSidebarItem("person", "A", "Alice")

    for _ in range(2):
        coordinator.open_pinned_item(item)
        assert jobs
        jobs.pop(0).run()
        jobs.pop(0).run()

    assert confirm.call_count == 2
    assert confirm.call_args.kwargs["default_to_cancel"] is True
    gallery.open_pinned_people_query.assert_called_with(
        AssetQuery(asset_ids=[]), kind="person", entity_id="A"
    )
    pins.unpin.assert_not_called()
    pins.prune_missing_entity.assert_not_called()
    warning.assert_not_called()


@pytest.mark.parametrize("restored_during_dialog", [False, True])
def test_remove_pin_revalidates_after_confirmation(
    navigation, tmp_path, monkeypatch, restored_during_dialog
):
    coordinator, queries, gallery, pins, jobs, warning, _ = navigation
    queries.validate_identity_availability.side_effect = [
        result(tmp_path, "empty"),
        result(tmp_path, "available", ids=("restored",))
        if restored_during_dialog
        else result(tmp_path, "empty"),
    ]
    monkeypatch.setattr(MergeConfirmDialog, "confirm_action", Mock(return_value=True))
    coordinator.open_pinned_item(PinnedSidebarItem("person", "A", "Alice"))
    jobs.pop(0).run()
    pins.unpin.assert_not_called()
    jobs.pop(0).run()
    if restored_during_dialog:
        pins.unpin.assert_not_called()
        gallery.open_pinned_people_query.assert_called_once_with(
            AssetQuery(asset_ids=["restored"]), kind="person", entity_id="A"
        )
    else:
        pins.unpin.assert_called_once_with(kind="person", item_id="A", library_root=tmp_path)
        gallery.open_pinned_people_query.assert_not_called()
    warning.assert_not_called()


def test_unavailable_library_does_not_prompt_or_remove_pin(navigation, tmp_path, monkeypatch):
    coordinator, queries, gallery, pins, jobs, warning, _ = navigation
    queries.validate_identity_availability.return_value = result(tmp_path, "unknown")
    confirm = Mock()
    monkeypatch.setattr(MergeConfirmDialog, "confirm_action", confirm)
    coordinator.open_pinned_item(PinnedSidebarItem("pet", "P", "Miso"))
    jobs.pop(0).run()
    confirm.assert_not_called()
    gallery.open_pinned_people_query.assert_not_called()
    pins.unpin.assert_not_called()
    warning.assert_called_once()


def test_pin_check_rejects_replaced_library_session(navigation, tmp_path, monkeypatch):
    coordinator, queries, gallery, pins, jobs, warning, context = navigation
    queries.validate_identity_availability.return_value = result(tmp_path, "empty")
    confirm = Mock()
    monkeypatch.setattr(MergeConfirmDialog, "confirm_action", confirm)
    coordinator.open_pinned_item(PinnedSidebarItem("person", "A", "Alice"))
    context.library_session = SimpleNamespace(library_root=tmp_path, recognition_queries=object())
    jobs.pop(0).run()
    confirm.assert_not_called()
    pins.unpin.assert_not_called()
    gallery.open_pinned_people_query.assert_not_called()
    warning.assert_not_called()


def test_active_empty_pin_refreshes_without_prompt_when_media_returns(
    navigation, tmp_path, monkeypatch
):
    coordinator, queries, gallery, pins, jobs, warning, _ = navigation
    queries.validate_identity_availability.return_value = result(
        tmp_path, "available", ids=("restored",)
    )
    gallery.active_identity_selection.return_value = ("person", "A")
    confirm = Mock()
    monkeypatch.setattr(MergeConfirmDialog, "confirm_action", confirm)
    coordinator.refresh_active_identity(queries)
    jobs.pop(0).run()
    gallery.refresh_identity_selection.assert_called_once_with(AssetQuery(asset_ids=["restored"]))
    gallery.open_pinned_people_query.assert_not_called()
    confirm.assert_not_called()
    pins.unpin.assert_not_called()
    warning.assert_not_called()
