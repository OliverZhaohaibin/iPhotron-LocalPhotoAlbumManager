"""Floating window that displays EXIF metadata for the selected asset."""

from __future__ import annotations

import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QRectF, QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QKeyEvent, QMouseEvent, QPainter, QPainterPath, QPalette, QPixmap, QShowEvent
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from iPhoto.gui.i18n import formatters, tr
from iPhoto.people.repository import AssetFaceAnnotation, PersonSummary
from iPhoto.utils.image_loader import load_qpixmap
from ....application.ports import MapRuntimePort

from ..icons import load_icon
from ..menus.core import MenuActionSpec, MenuContext, populate_menu
from ..menus.style import apply_menu_style
from .info_location_map import InfoLocationMapView
from .flow_layout import FlowLayout
from .main_window_metrics import TITLE_BAR_HEIGHT, WINDOW_CONTROL_BUTTON_SIZE, WINDOW_CONTROL_GLYPH_SIZE
from .people_dashboard_dialogs import GroupPeopleDialog

# Matches a lens string that is already a self-contained spec with *both* a
# focal-length component ("23mm", "24-70mm") *and* an aperture component
# ("f/2", "f/3.5").  A bare lens-model name like "XF23mmF2 R WR" or an iPhone
# string like "back camera 4.2mm f/1.6" both qualify, but so does a formatted
# LensInfo spec like "23mm f/2".  When the full pattern matches we skip
# appending the separate focal/aperture EXIF fields to avoid duplication.
# Note: requires an explicit "f/" prefix so that "XF23mmF2" alone does NOT
# trigger the early return — the "F2" token there is not preceded by "f/".
_LENS_SPEC_RE = re.compile(
    r"\d+(?:[.\-]\d+)?mm"   # focal length part, e.g. "23mm" or "24-70mm"
    r".*?"                   # any characters in between
    r"\bf/\d+(?:\.\d+)?",   # aperture part, e.g. "f/2" or "f/3.5"
    re.IGNORECASE,
)

_PLUS_CIRCLE_ICON_PATH = Path(__file__).resolve().parents[1] / "icon" / "plus.circle.svg"
_FACE_AVATAR_DIAMETER = 48
_AVATAR_PIXMAP_CACHE_MAX = 128
_AVATAR_PIXMAP_CACHE: dict[tuple[str, int, int, int], QPixmap] = {}


def _parse_svg_dimension(value: str) -> float:
    match = re.search(r"([0-9]+(?:\.[0-9]+)?)", value)
    return float(match.group(1)) if match is not None else 0.0


def _measure_svg_path_bounds(svg_path: Path) -> tuple[float, float, float, float]:
    try:
        text = svg_path.read_text(encoding="utf-8")
    except OSError:
        return (0.0, 0.0, 0.0, 0.0)
    path_match = re.search(r"d='([^']+)'", text, re.DOTALL)
    if path_match is None:
        return (0.0, 0.0, 0.0, 0.0)
    numbers = [float(value) for value in re.findall(r"-?\d+(?:\.\d+)?", path_match.group(1))]
    if len(numbers) < 2:
        return (0.0, 0.0, 0.0, 0.0)
    xs = numbers[0::2]
    ys = numbers[1::2]
    return (min(xs), min(ys), max(xs), max(ys))


def _face_add_button_metrics() -> tuple[QSize, QSize]:
    try:
        text = _PLUS_CIRCLE_ICON_PATH.read_text(encoding="utf-8")
    except OSError:
        fallback = QSize(_FACE_AVATAR_DIAMETER, _FACE_AVATAR_DIAMETER)
        return fallback, fallback
    width_match = re.search(r"width='([^']+)'", text)
    height_match = re.search(r"height='([^']+)'", text)
    svg_width = _parse_svg_dimension(width_match.group(1)) if width_match is not None else 0.0
    svg_height = _parse_svg_dimension(height_match.group(1)) if height_match is not None else 0.0
    min_x, min_y, max_x, max_y = _measure_svg_path_bounds(_PLUS_CIRCLE_ICON_PATH)
    outer_width = max(1.0, max_x - min_x)
    outer_height = max(1.0, max_y - min_y)
    if svg_width <= 0.0 or svg_height <= 0.0:
        fallback = QSize(_FACE_AVATAR_DIAMETER, _FACE_AVATAR_DIAMETER)
        return fallback, fallback
    scale = max(_FACE_AVATAR_DIAMETER / outer_width, _FACE_AVATAR_DIAMETER / outer_height)
    icon_size = QSize(
        max(_FACE_AVATAR_DIAMETER, int(round(svg_width * scale))),
        max(_FACE_AVATAR_DIAMETER, int(round(svg_height * scale))),
    )
    button_side = max(icon_size.width(), icon_size.height())
    return icon_size, QSize(button_side, button_side)


_FACE_ADD_ICON_SIZE, _FACE_ADD_BUTTON_SIZE = _face_add_button_metrics()


def _style_popup_input_dialog(dialog: QInputDialog, parent: QWidget | None) -> None:
    palette = parent.palette() if parent is not None else QPalette()
    bg = palette.color(QPalette.ColorRole.Window).name()
    text_col = palette.color(QPalette.ColorRole.WindowText).name()
    base = palette.color(QPalette.ColorRole.Base).name()
    text_input = palette.color(QPalette.ColorRole.Text).name()
    button = palette.color(QPalette.ColorRole.Button).name()
    button_text = palette.color(QPalette.ColorRole.ButtonText).name()
    dialog.setStyleSheet(
        f"""
        QInputDialog {{
            background-color: {bg};
            color: {text_col};
        }}
        QLabel {{
            color: {text_col};
        }}
        QLineEdit, QComboBox, QListView {{
            background-color: {base};
            color: {text_input};
            border: 1px solid {text_col};
            padding: 4px;
        }}
        QPushButton {{
            background-color: {button};
            color: {button_text};
            border: 1px solid {text_col};
            padding: 6px 16px;
            min-width: 60px;
        }}
        QPushButton:hover {{
            background-color: {base};
        }}
        """
    )


def _uses_dark_theme(widget: QWidget | None) -> bool:
    host = widget.window() if widget is not None and widget.window() is not None else widget
    coordinator = getattr(host, "coordinator", None)
    context = getattr(coordinator, "_context", None)
    theme_manager = getattr(context, "theme", None)
    if theme_manager is not None and hasattr(theme_manager, "get_effective_theme_mode"):
        return theme_manager.get_effective_theme_mode() == "dark"

    settings = getattr(context, "settings", None)
    if settings is not None and hasattr(settings, "get"):
        theme_setting = settings.get("ui.theme", "system")
        if theme_setting == "dark":
            return True
        if theme_setting == "light":
            return False

    app = QGuiApplication.instance()
    if app is not None and app.styleHints().colorScheme() == Qt.ColorScheme.Dark:
        return True

    palette_source = host.palette() if host is not None else QPalette()
    return palette_source.color(QPalette.ColorRole.Window).lightness() < 128


class _FaceAvatarWidget(QLabel):
    deleteRequested = Signal(object)
    moveRequested = Signal(object, str)
    newPersonRequested = Signal(object, str)

    _ACTIVE_BORDER_COLOR = "#0A84FF"
    _PLACEHOLDER_STYLE = (
        f"background-color: rgba(207, 214, 225, 220); border-radius: {_FACE_AVATAR_DIAMETER // 2}px;"
    )

    def __init__(
        self,
        annotation: object,
        candidates: list[object],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._annotation = annotation
        self._candidates = list(candidates)
        self._is_menu_active = False
        self._is_placeholder = False
        self.setFixedSize(_FACE_AVATAR_DIAMETER, _FACE_AVATAR_DIAMETER)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._refresh_visual_state()

    def set_candidates(self, candidates: list[object]) -> None:
        self._candidates = list(candidates)

    def set_annotation(self, annotation: object) -> None:
        changed = InfoPanel._face_signature(self._annotation) != InfoPanel._face_signature(annotation)
        self._annotation = annotation
        if changed:
            self._refresh_visual_state()

    def contextMenuEvent(self, event) -> None:  # type: ignore[override]
        menu = self._build_context_menu()
        if menu is None:
            event.ignore()
            return
        self._set_menu_active(True)
        menu.aboutToHide.connect(lambda: self._set_menu_active(False))
        chosen = menu.exec(event.globalPos())
        if chosen is None:
            return
        action_id = chosen.data()
        if action_id == "delete_face":
            self.deleteRequested.emit(self._annotation)
            return
        if action_id == "choose_someone_else":
            self._prompt_choose_person()
            return
        if action_id == "new_person":
            self._prompt_new_person()

    def _build_context_menu(self) -> QMenu | None:
        delete_label, not_this_label, submenu_labels = self._menu_action_labels()
        menu = QMenu(self)
        apply_menu_style(menu, self)
        context = MenuContext(
            surface="info_panel",
            selection_kind="empty",
            entity_kind=self._annotation_kind(),
            entity_id=self._annotation_entity_id(),
        )
        populate_menu(
            menu,
            context=context,
            action_specs=[
                MenuActionSpec(
                    action_id="delete_face",
                    label=delete_label,
                ),
                MenuActionSpec(
                    action_id="not_this_person",
                    label=not_this_label,
                    children=tuple(
                        MenuActionSpec(
                            action_id=action_id,
                            label=submenu_label,
                        )
                        for action_id, submenu_label in submenu_labels
                    ),
                ),
            ],
            anchor=self,
        )
        submenu = menu.actions()[1].menu() if len(menu.actions()) > 1 else None
        if submenu is not None:
            menu._face_action_submenu = submenu  # type: ignore[attr-defined]
        return menu

    def _menu_action_labels(self) -> tuple[str, str, tuple[tuple[str, str], tuple[str, str]]]:
        return (
            tr("InfoPanel", "Delete"),
            self._not_this_label(),
            (
                ("choose_someone_else", tr("InfoPanel", "Choose Someone Else…")),
                ("new_person", tr("InfoPanel", "New Name…")),
            ),
        )

    def _not_this_label(self) -> str:
        display_name = str(self._annotation.display_name or "").strip()
        if display_name:
            return tr("InfoPanel", "Not {name}").format(name=display_name)
        return tr("InfoPanel", "Not This Name")

    def _prompt_choose_person(self) -> None:
        annotation_kind = self._annotation_kind()
        annotation_entity_key = self._annotation_entity_key()
        options = [
            summary
            for summary in self._candidates
            if getattr(summary, "person_id", None)
            and _candidate_identity_key(summary) != annotation_entity_key
            and _candidate_kind(summary) == annotation_kind
        ]
        if not options:
            return
        title = tr("InfoPanel", "Choose Someone Else")
        prompt = tr("InfoPanel", "Assign to")
        host = self.window() if isinstance(self.window(), QWidget) else self
        dialog = GroupPeopleDialog(
            options,
            title_text=title,
            prompt_text=prompt,
            confirm_text=tr("InfoPanel", "Choose"),
            min_selection=1,
            max_selection=1,
            dark_mode=_uses_dark_theme(host),
            parent=host,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        selected_ids = dialog.selected_person_ids()
        if not selected_ids:
            return
        self.moveRequested.emit(self._annotation, selected_ids[0])

    def _prompt_new_person(self) -> None:
        host = self.window() if isinstance(self.window(), QWidget) else self
        dialog = QInputDialog(host)
        dialog.setWindowTitle(tr("InfoPanel", "New Name"))
        dialog.setLabelText(tr("InfoPanel", "Name:"))
        dialog.setTextValue("")
        _style_popup_input_dialog(dialog, host)
        if dialog.exec() != QInputDialog.DialogCode.Accepted:
            return
        new_name = dialog.textValue().strip()
        if not new_name:
            return
        self.newPersonRequested.emit(self._annotation, new_name)

    def _annotation_kind(self) -> str:
        entity_id = self._annotation_entity_id()
        if isinstance(entity_id, str) and entity_id.startswith("pet:"):
            return "pet"
        return "pet" if getattr(self._annotation, "kind", "person") == "pet" else "person"

    def _annotation_entity_id(self) -> str | None:
        entity_id = getattr(self._annotation, "person_id", None)
        if isinstance(entity_id, str) and entity_id:
            return entity_id
        return None

    def _annotation_entity_key(self) -> str | None:
        entity_id = self._annotation_entity_id()
        if not entity_id:
            return None
        if entity_id.startswith(("person:", "pet:")):
            return entity_id
        return f"{self._annotation_kind()}:{entity_id}"

    def _set_menu_active(self, active: bool) -> None:
        self._is_menu_active = bool(active)
        self._refresh_visual_state()

    def _refresh_visual_state(self) -> None:
        self.setEnabled(
            not self._annotation.face_id.startswith(("pending-manual-", "person:pending-manual-"))
        )
        pixmap = _avatar_pixmap(self._annotation.thumbnail_path)
        border = (
            f"border: 2px solid {self._ACTIVE_BORDER_COLOR};"
            if self._is_menu_active
            else "border: none;"
        )
        if pixmap is not None:
            self._is_placeholder = False
            self.setPixmap(pixmap)
            self.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.setStyleSheet(
                f"QLabel {{ background: transparent; border-radius: {_FACE_AVATAR_DIAMETER // 2}px; {border} }}"
            )
            return
        self._is_placeholder = True
        self.clear()
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setText(" ")
        self.setStyleSheet(
            f"QLabel {{ {self._PLACEHOLDER_STYLE} {border} }}"
        )


def _person_choice_label(summary: PersonSummary) -> str:
    display_name = str(summary.name or "").strip() or tr("InfoPanel", "Unnamed")
    return tr("InfoPanel", "{name} ({count})").format(
        name=display_name,
        count=formatters.format_integer(summary.face_count),
    )


def _candidate_kind(candidate: object) -> str:
    person_id = getattr(candidate, "person_id", "")
    return "pet" if isinstance(person_id, str) and person_id.startswith("pet:") else "person"


def _candidate_identity_key(candidate: object) -> str | None:
    person_id = getattr(candidate, "person_id", None)
    if not isinstance(person_id, str) or not person_id:
        return None
    if person_id.startswith(("person:", "pet:")):
        return person_id
    return f"{_candidate_kind(candidate)}:{person_id}"


@dataclass
class _FormattedMetadata:
    """Pre-formatted strings used to populate the info panel labels."""

    name: str = ""
    timestamp: str = ""
    camera: str = ""
    lens: str = ""
    summary: str = ""
    exposure_line: str = ""
    is_video: bool = False


class _InfoPanelCard(QWidget):
    """Paint the rounded Info Panel surface inside its transparent window."""

    def __init__(self, corner_radius: float, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._corner_radius = max(0.0, float(corner_radius))
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)

    def paintEvent(self, event) -> None:  # type: ignore[override]  # noqa: N802
        """Draw the card background and border; the window owns only chrome."""

        del event
        if self.width() <= 0 or self.height() <= 0:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = min(
            self._corner_radius,
            min(rect.width(), rect.height()) / 2.0,
        )
        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.fillPath(path, self.palette().color(QPalette.ColorRole.Window))

        border_color = self.palette().color(QPalette.ColorRole.Mid)
        border_color.setAlpha(80)
        painter.setPen(border_color)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)


class _InfoPanelShadowSurface(QWidget):
    """Provide a child-free rounded source for the panel shadow effect."""

    def __init__(self, corner_radius: float, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._corner_radius = max(0.0, float(corner_radius))
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAutoFillBackground(False)

    def paintEvent(self, event) -> None:  # type: ignore[override]  # noqa: N802
        """Paint only the opaque rounded mask consumed by the shadow effect."""

        del event
        if self.width() <= 0 or self.height() <= 0:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = min(
            self._corner_radius,
            min(rect.width(), rect.height()) / 2.0,
        )
        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.fillPath(path, self.palette().color(QPalette.ColorRole.Window))


class InfoPanel(QWidget):
    """Small helper window that mirrors macOS Photos' info popover.

    The panel uses a frameless rounded window with a custom title bar
    whose close button reuses the main window's ``red.close.circle.svg``
    glyph for visual consistency.
    """

    _CORNER_RADIUS = 12.0
    _SHADOW_BLUR_RADIUS = 24.0
    _SHADOW_OFFSET_Y = 4.0
    _SHADOW_ALPHA = 72
    _SHADOW_PADDING = 28
    _CARD_WIDTH = 304
    _CARD_HEIGHT = 534
    _PANEL_WIDTH = _CARD_WIDTH + 2 * _SHADOW_PADDING
    _PANEL_HEIGHT = _CARD_HEIGHT + 2 * _SHADOW_PADDING
    _SCREEN_HORIZONTAL_MARGIN = 40
    _SCREEN_VERTICAL_MARGIN = 80
    _DEFAULT_LOCATION_FALLBACK_TEXT = "Install the map extension to use Assign a Location."
    dismissed = Signal()
    manualFaceAddRequested = Signal()
    faceDeleteRequested = Signal(object)
    faceMoveRequested = Signal(object, str)
    faceMoveToNewPersonRequested = Signal(object, str)
    locationQueryChanged = Signal(str)
    locationConfirmRequested = Signal(str, object)
    downloadMapExtensionRequested = Signal()
    _DRAG_EVENT_TYPES = frozenset(
        (
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseMove,
            QEvent.Type.MouseButtonRelease,
        ),
    )

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(
            parent,
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.NoDropShadowWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setAutoFillBackground(False)

        self._metadata: Optional[dict[str, Any]] = None
        self._current_rel: Optional[str] = None
        self._asset_faces: list[object] = []
        self._asset_face_signature: tuple[tuple[object, ...], ...] | None = None
        self._face_action_candidates: list[object] = []
        self._drag_active = False
        self._drag_offset = None
        self._centered = False
        self._content_update_depth = 0
        self._content_update_previous_updates_enabled: bool | None = None
        self._pending_geometry_refresh = False
        self._pending_geometry_recenter = False
        self._shutdown_requested = False
        self._location_capability_enabled = False
        self._location_preview_enabled = False
        self._location_fallback_text = self._DEFAULT_LOCATION_FALLBACK_TEXT
        self._location_suggestions: list[object] = []
        self._selected_location_suggestion: object | None = None
        self._updating_location_ui = False
        self._location_dirty = False
        self._location_confirm_queued = False
        self._location_busy = False
        self._last_location_map_target: tuple[float, float] | None = None
        self._shell_screen_key: tuple[object, ...] | None = None

        # -- transparent window chrome -----------------------------------
        layout = QGridLayout(self)
        layout.setContentsMargins(
            self._SHADOW_PADDING,
            self._SHADOW_PADDING,
            self._SHADOW_PADDING,
            self._SHADOW_PADDING,
        )
        layout.setSpacing(0)

        self._shadow_surface = _InfoPanelShadowSurface(self._CORNER_RADIUS, self)
        layout.addWidget(self._shadow_surface, 0, 0)

        self._card = _InfoPanelCard(self._CORNER_RADIUS, self)
        card_layout = QVBoxLayout(self._card)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(0)
        layout.addWidget(self._card, 0, 0)
        self._card.raise_()

        shadow = QGraphicsDropShadowEffect(self._shadow_surface)
        shadow.setBlurRadius(self._SHADOW_BLUR_RADIUS)
        shadow.setOffset(0, self._SHADOW_OFFSET_Y)
        shadow.setColor(QColor(0, 0, 0, self._SHADOW_ALPHA))
        self._shadow_surface.setGraphicsEffect(shadow)

        # -- title bar -----------------------------------------------------
        self._title_bar = QWidget(self._card)
        self._title_bar.setFixedHeight(TITLE_BAR_HEIGHT)
        title_layout = QHBoxLayout(self._title_bar)
        title_layout.setContentsMargins(16, 10, 12, 6)
        title_layout.setSpacing(8)

        self._title_label = QLabel(self._tr("Info"), self._title_bar)
        self._title_label.setObjectName("infoPanelTitleLabel")
        self._title_label.setAlignment(
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
        )
        self._title_label.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Preferred,
        )
        self._title_label.setStyleSheet("font-weight: bold; font-size: 14px;")
        self._title_label.installEventFilter(self)
        title_layout.addWidget(self._title_label, 1)

        self._close_button = QToolButton(self._title_bar)
        self._close_button.setIcon(load_icon("red.close.circle.svg"))
        self._close_button.setIconSize(WINDOW_CONTROL_GLYPH_SIZE)
        self._close_button.setFixedSize(WINDOW_CONTROL_BUTTON_SIZE)
        self._close_button.setAutoRaise(True)
        self._close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._close_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self._close_button.setToolTip(self._tr("Close"))
        self._apply_close_button_style()
        self._close_button.clicked.connect(self.dismiss)
        title_layout.addWidget(
            self._close_button, 0, Qt.AlignmentFlag.AlignRight,
        )
        self._title_bar.installEventFilter(self)

        # -- content labels ------------------------------------------------
        self._filename_label = self._make_content_label()
        self._timestamp_label = self._make_content_label()
        self._camera_label = self._make_content_label()
        self._lens_label = self._make_content_label()
        self._summary_label = self._make_content_label()
        self._exposure_label = self._make_content_label()

        card_layout.addWidget(self._title_bar)

        self._body_scroll = QScrollArea(self._card)
        self._body_scroll.setObjectName("infoPanelBodyScroll")
        self._body_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._body_scroll.setWidgetResizable(True)
        self._body_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._body_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOn
        )
        self._body_scroll.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._body_scroll.setStyleSheet(
            "QScrollArea#infoPanelBodyScroll { background: transparent; border: none; }"
            "QScrollArea#infoPanelBodyScroll > QWidget > QWidget { background: transparent; }"
        )

        self._body_content = QWidget(self._body_scroll)
        self._body_content.setObjectName("infoPanelBodyContent")
        self._body_content.setMinimumSize(0, 0)
        self._body_content.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        self._content_layout = QVBoxLayout(self._body_content)
        self._content_layout.setContentsMargins(16, 8, 16, 16)
        self._content_layout.setSpacing(12)
        self._content_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self._content_layout.addWidget(self._filename_label)
        self._content_layout.addWidget(self._timestamp_label)

        self._metadata_frame = QWidget(self._body_content)
        self._metadata_layout = QVBoxLayout(self._metadata_frame)
        self._metadata_layout.setContentsMargins(0, 0, 0, 0)
        self._metadata_layout.setSpacing(6)
        self._metadata_layout.addWidget(self._camera_label)
        self._metadata_layout.addWidget(self._lens_label)
        self._metadata_layout.addWidget(self._summary_label)
        self._content_layout.addWidget(self._metadata_frame)

        self._metadata_separator = QFrame(self)
        self._metadata_separator.setFrameShape(QFrame.HLine)
        self._metadata_separator.setFrameShadow(QFrame.Sunken)
        self._content_layout.addWidget(self._metadata_separator)

        self._exposure_container = QWidget(self)
        exposure_layout = QHBoxLayout(self._exposure_container)
        exposure_layout.setContentsMargins(0, 0, 0, 0)
        exposure_layout.addWidget(self._exposure_label)
        self._content_layout.addWidget(self._exposure_container)

        self._face_separator = QFrame(self)
        self._face_separator.setFrameShape(QFrame.HLine)
        self._face_separator.setFrameShadow(QFrame.Sunken)
        self._content_layout.addWidget(self._face_separator)

        self._face_container = QWidget(self._body_content)
        self._face_container.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Preferred,
        )
        self._face_layout = FlowLayout(
            self._face_container,
            margin=0,
            h_spacing=8,
            v_spacing=8,
        )
        self._face_add_button = QToolButton(self._face_container)
        self._face_add_button.setIconSize(_FACE_ADD_ICON_SIZE)
        self._face_add_button.setFixedSize(_FACE_ADD_BUTTON_SIZE)
        self._face_add_button.setAutoRaise(True)
        self._face_add_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._face_add_button.setEnabled(False)
        self._face_add_button.setStyleSheet(
            "QToolButton { padding: 0px; margin: 0px; border: none; background: transparent; }"
        )
        self._face_add_button.clicked.connect(self.manualFaceAddRequested.emit)
        self._update_face_add_button_icon()
        self._face_layout.addWidget(self._face_add_button)
        self._content_layout.addWidget(self._face_container)

        self._location_separator = QFrame(self)
        self._location_separator.setFrameShape(QFrame.HLine)
        self._location_separator.setFrameShadow(QFrame.Sunken)
        self._content_layout.addWidget(self._location_separator)

        self._location_container = QWidget(self._body_content)
        self._location_layout = QVBoxLayout(self._location_container)
        self._location_layout.setContentsMargins(0, 0, 0, 0)
        self._location_layout.setSpacing(8)

        self._location_fallback_label = QLabel(self._location_container)
        self._location_fallback_label.setWordWrap(True)
        self._location_fallback_label.hide()
        self._location_layout.addWidget(self._location_fallback_label)

        self._location_download_button = QPushButton(
            self._tr("Download Map Extension"),
            self._location_container,
        )
        self._location_download_button.setAutoDefault(False)
        self._location_download_button.setDefault(False)
        self._location_download_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._location_download_button.clicked.connect(self.downloadMapExtensionRequested.emit)
        self._location_download_button.hide()
        self._location_layout.addWidget(self._location_download_button, 0, Qt.AlignmentFlag.AlignLeft)

        self._location_editor_row = QWidget(self._location_container)
        self._location_editor_layout = QHBoxLayout(self._location_editor_row)
        self._location_editor_layout.setContentsMargins(0, 0, 0, 0)
        self._location_editor_layout.setSpacing(8)

        self._location_editor = QLineEdit(self._location_editor_row)
        self._location_editor.setClearButtonEnabled(True)
        self._location_editor.setCursor(Qt.CursorShape.IBeamCursor)
        self._location_editor.setPlaceholderText(self._location_placeholder_text())
        self._location_editor.installEventFilter(self)
        self._location_editor.textEdited.connect(self._handle_location_text_edited)
        self._location_editor_layout.addWidget(self._location_editor, 1)

        self._location_confirm_button = QPushButton(self._confirm_button_text(), self._location_editor_row)
        self._location_confirm_button.setAutoDefault(False)
        self._location_confirm_button.setDefault(False)
        self._location_confirm_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._location_confirm_button.setEnabled(False)
        self._location_confirm_button.clicked.connect(self._emit_location_confirm_requested)
        self._location_editor_layout.addWidget(self._location_confirm_button, 0)
        self._location_layout.addWidget(self._location_editor_row)

        self._location_results = QListWidget(self)
        self._location_results.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self._location_results.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._location_results.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._location_results.setAlternatingRowColors(True)
        self._location_results.setMaximumHeight(150)
        self._location_results.hide()
        self._location_results.installEventFilter(self)
        self._location_results.itemClicked.connect(self._handle_location_item_clicked)
        self._location_results.itemActivated.connect(self._handle_location_item_activated)
        self._location_results.currentRowChanged.connect(self._handle_location_row_changed)

        self._location_map = InfoLocationMapView(self._location_container)
        self._location_map.hide()
        self._location_layout.addWidget(self._location_map)
        self._content_layout.addWidget(self._location_container)
        self._content_layout.addStretch(1)

        self._body_scroll.setWidget(self._body_content)
        body_scrollbar = self._body_scroll.verticalScrollBar()
        body_scrollbar.rangeChanged.connect(self._sync_body_scrollbar_state)
        body_scrollbar.valueChanged.connect(self._handle_body_scroll_value_changed)
        card_layout.addWidget(self._body_scroll, 1)
        self._apply_shell_size(force=True)
        self._sync_body_scrollbar_state(
            body_scrollbar.minimum(),
            body_scrollbar.maximum(),
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def retranslate_ui(self) -> None:
        """Refresh translated labels after the application language changes."""

        self._title_label.setText(self._tr("Info"))
        self._close_button.setToolTip(self._tr("Close"))
        self._location_download_button.setText(self._tr("Download Map Extension"))
        if self._metadata is not None:
            self.set_asset_metadata(self._metadata)
        else:
            self._exposure_label.setText(self._tr("No metadata available for this item."))
            self._location_editor.setPlaceholderText(self._location_placeholder_text())
        if not self._location_fallback_label.isHidden():
            self._location_fallback_label.setText(self._location_fallback_display_text())
        self.set_location_busy(self._location_busy)
        self._refresh_or_schedule_panel_geometry()

    def set_asset_metadata(self, metadata: Mapping[str, Any]) -> None:
        """Populate the panel with information extracted from *metadata*."""

        previous_rel = self._current_rel
        self._metadata = dict(metadata)
        self._current_rel = str(metadata.get("rel") or metadata.get("name") or "") or None

        formatted = self._format_metadata(metadata)
        self._set_label_text(self._filename_label, formatted.name)
        self._set_label_text(self._timestamp_label, formatted.timestamp)
        self._set_label_state(self._camera_label, formatted.camera, visible=bool(formatted.camera))
        self._set_label_state(self._lens_label, formatted.lens, visible=bool(formatted.lens))
        self._set_label_state(self._summary_label, formatted.summary, visible=bool(formatted.summary))
        if formatted.exposure_line:
            self._set_label_text(self._exposure_label, formatted.exposure_line)
        else:
            is_loading = bool(metadata.get("_metadata_loading"))
            fallback = (
                self._tr("Loading detailed video information...")
                if formatted.is_video and is_loading
                else self._tr("Loading detailed exposure information...")
                if is_loading
                else self._tr("Detailed video information is unavailable.")
                if formatted.is_video
                else self._tr("Detailed exposure information is unavailable.")
            )
            self._set_label_text(self._exposure_label, fallback)
        self._apply_location_metadata(metadata, previous_rel=previous_rel)
        self._refresh_or_schedule_panel_geometry()
        if previous_rel != self._current_rel:
            self._reset_body_scroll_to_top()

    def set_asset_faces(
        self,
        annotations: list[object],
        *,
        replacements: Mapping[str, str] | None = None,
    ) -> None:
        next_signature = tuple(self._face_signature(annotation) for annotation in annotations)
        if next_signature == self._asset_face_signature:
            self._asset_faces = list(annotations)
            return
        self._asset_faces = list(annotations)
        self._asset_face_signature = next_signature
        self._rebuild_face_strip(replacements=replacements)
        self._refresh_or_schedule_panel_geometry()

    def set_face_action_candidates(self, candidates: list[object]) -> None:
        self._face_action_candidates = list(candidates)
        for avatar in self._face_avatar_widgets():
            avatar.set_candidates(self._face_action_candidates)

    def set_face_actions_enabled(self, enabled: bool) -> None:
        """Enable recognition-backed actions after deferred binding completes."""

        self._face_add_button.setEnabled(bool(enabled))

    def dismiss(self) -> None:
        """Hide the reusable panel without closing its native window surface."""

        if not self.isVisible():
            return
        self._clear_location_results()
        self.hide()
        self.dismissed.emit()

    def prepare_for_presentation(self) -> None:
        """Attach stable native child surfaces before the top-level first paint."""

        if self._shutdown_requested:
            return
        self._apply_shell_size()
        self._refresh_panel_geometry()
        if self._location_preview_enabled and not self._location_map.isHidden():
            self._location_map.prepare_surface()

    def clear(self) -> None:
        """Reset the panel to an empty state without hiding the window."""

        self._metadata = None
        self._current_rel = None
        self._face_action_candidates = []
        for label in (
            self._filename_label,
            self._timestamp_label,
            self._camera_label,
            self._lens_label,
            self._summary_label,
            self._exposure_label,
        ):
            label.clear()
        self._exposure_label.setText(self._tr("No metadata available for this item."))
        self._clear_location_results()
        self._set_widget_explicitly_visible(self._location_map, False)
        self._location_map.clear_location(request_repaint=False)
        self._set_widget_explicitly_visible(self._location_fallback_label, False)
        self._set_widget_explicitly_visible(self._location_download_button, False)
        self._location_editor_row.setVisible(self._location_capability_enabled)
        self._location_editor.clear()
        self._location_editor.setPlaceholderText(self._location_placeholder_text())
        self._location_editor.setReadOnly(False)
        self._location_editor.setClearButtonEnabled(True)
        self._location_confirm_button.setEnabled(False)
        self._location_confirm_button.setText(self._confirm_button_text())
        self._location_dirty = False
        self._location_confirm_queued = False
        self._last_location_map_target = None
        self.set_asset_faces([])
        self._refresh_or_schedule_panel_geometry()

    def current_rel(self) -> Optional[str]:
        """Return the relative path associated with the displayed asset."""

        return self._current_rel

    @property
    def close_button(self) -> QToolButton:
        """Expose the close button for external signal wiring."""

        return self._close_button

    @contextmanager
    def content_update(self) -> Iterator[None]:
        """Batch content changes so visible panel geometry is committed once."""

        outermost = self._content_update_depth == 0
        if outermost:
            self._pending_geometry_refresh = False
            self._pending_geometry_recenter = False
            self._content_update_previous_updates_enabled = self.updatesEnabled()
            if self.isVisible() and self._content_update_previous_updates_enabled:
                self.setUpdatesEnabled(False)
        self._content_update_depth += 1
        try:
            yield
        finally:
            self._content_update_depth -= 1
            if self._content_update_depth > 0:
                return
            pending_refresh = self._pending_geometry_refresh
            pending_recenter = self._pending_geometry_recenter
            previous_updates_enabled = self._content_update_previous_updates_enabled
            self._pending_geometry_refresh = False
            self._pending_geometry_recenter = False
            self._content_update_previous_updates_enabled = None
            if pending_refresh:
                self._refresh_panel_geometry(recenter=pending_recenter)
            if previous_updates_enabled is not None and self.updatesEnabled() != previous_updates_enabled:
                self.setUpdatesEnabled(previous_updates_enabled)
            if pending_refresh and self.isVisible():
                self.update()

    def set_location_capability(
        self,
        *,
        enabled: bool,
        preview_enabled: bool | None = None,
        fallback_text: str | None = None,
    ) -> None:
        self._location_capability_enabled = bool(enabled)
        self._location_preview_enabled = (
            bool(preview_enabled)
            if preview_enabled is not None
            else self._location_capability_enabled
        )
        if isinstance(fallback_text, str) and fallback_text.strip():
            self._location_fallback_text = fallback_text.strip()
        self._apply_location_metadata(self._metadata or {}, previous_rel=self._current_rel)
        self._refresh_or_schedule_panel_geometry()

    def set_map_runtime(self, map_runtime: MapRuntimePort | None) -> None:
        """Forward the active session map runtime to the embedded mini-map."""

        self._location_map.set_map_runtime(map_runtime)
        self._apply_location_metadata(self._metadata or {}, previous_rel=self._current_rel)
        self._refresh_or_schedule_panel_geometry()

    def set_location_suggestions(self, suggestions: list[object]) -> None:
        self._location_suggestions = list(suggestions)
        self._location_results.clear()
        if not self._location_capability_enabled or not self._location_suggestions:
            self._selected_location_suggestion = None
            self._set_widget_explicitly_visible(self._location_results, False)
            self._location_confirm_button.setEnabled(False)
            self._refresh_or_schedule_panel_geometry()
            return

        for index, suggestion in enumerate(self._location_suggestions):
            display_name = str(getattr(suggestion, "display_name", "") or "").strip()
            secondary_text = str(getattr(suggestion, "secondary_text", "") or "").strip()
            if not display_name:
                continue
            item = QListWidgetItem(display_name if not secondary_text else f"{display_name}\n{secondary_text}")
            item.setToolTip(secondary_text)
            item.setData(Qt.ItemDataRole.UserRole, index)
            self._location_results.addItem(item)

        if self._location_results.count() <= 0:
            self._selected_location_suggestion = None
            self._set_widget_explicitly_visible(self._location_results, False)
            self._location_confirm_button.setEnabled(False)
            self._refresh_or_schedule_panel_geometry()
            return

        self._location_results.setCurrentRow(0)
        self._position_location_results_popup()
        self._set_widget_explicitly_visible(self._location_results, True)
        self._location_results.raise_()
        self._location_confirm_button.setEnabled(True)

    def set_location_busy(self, busy: bool) -> None:
        self._location_busy = bool(busy)
        self._location_editor.setEnabled(self._location_capability_enabled)
        self._location_editor.setReadOnly(bool(busy) and self._location_capability_enabled)
        self._location_editor.setClearButtonEnabled(self._location_capability_enabled and not busy)
        self._location_confirm_button.setEnabled(
            not busy and self._location_capability_enabled and self._selected_location_suggestion is not None
        )
        self._location_confirm_button.setText(
            self._assigning_button_text() if busy else self._confirm_button_text()
        )

    def shutdown(self) -> None:
        """Release terminal resources owned by the reusable panel.

        Normal user dismissal only hides the panel.  The embedded map runtime
        must stay alive across close/show cycles and is released explicitly by
        the application shutdown path instead.
        """

        self._shutdown_requested = True
        self._clear_location_results()
        self._location_map.shutdown()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _tr(source_text: str) -> str:
        return QCoreApplication.translate("InfoPanel", source_text, None)

    def _location_placeholder_text(self) -> str:
        return self._tr("Assign a Location")

    def _confirm_button_text(self) -> str:
        return self._tr("Confirm")

    def _assigning_button_text(self) -> str:
        return self._tr("Assigning...")

    def _location_fallback_display_text(self) -> str:
        if self._location_fallback_text == self._DEFAULT_LOCATION_FALLBACK_TEXT:
            return self._tr("Install the map extension to use Assign a Location.")
        return self._location_fallback_text

    def _apply_close_button_style(self) -> None:
        """Recompute hover/pressed colours from the current palette."""
        text = self.palette().color(QPalette.ColorRole.WindowText)
        hover = QColor(text)
        hover.setAlpha(20)
        pressed = QColor(text)
        pressed.setAlpha(35)
        self._close_button.setStyleSheet(
            "QToolButton { background: transparent; border: none; }"
            f"QToolButton:hover {{ background-color: {hover.name(QColor.NameFormat.HexArgb)}; border-radius: 6px; }}"
            f"QToolButton:pressed {{ background-color: {pressed.name(QColor.NameFormat.HexArgb)}; border-radius: 6px; }}"
        )

    def _resolve_action_icon_tint(self) -> str | None:
        color = self.palette().color(QPalette.ColorRole.ButtonText)
        if not color.isValid():
            color = self.palette().color(QPalette.ColorRole.WindowText)
        if not color.isValid():
            return None
        return color.name(QColor.NameFormat.HexArgb)

    def _update_face_add_button_icon(self) -> None:
        self._face_add_button.setIcon(
            load_icon(
                "plus.circle.svg",
                color=self._resolve_action_icon_tint(),
                size=(_FACE_ADD_ICON_SIZE.width(), _FACE_ADD_ICON_SIZE.height()),
            )
        )

    def _make_content_label(self) -> QLabel:
        """Create a word-wrapped plain-text label with stable vertical sizing."""

        label = QLabel()
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        label.setWordWrap(True)
        label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        label.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Minimum,
        )
        return label

    @staticmethod
    def _set_label_text(label: QLabel, text: str) -> None:
        if label.text() != text:
            label.setText(text)
            label.setToolTip(text)

    def _set_label_state(self, label: QLabel, text: str, *, visible: bool) -> None:
        self._set_label_text(label, text)
        if label.isHidden() == visible:
            label.setVisible(visible)

    @staticmethod
    def _face_signature(annotation: object) -> tuple[object, ...]:
        thumbnail_path = getattr(annotation, "thumbnail_path", None)
        return (
            getattr(annotation, "kind", "person"),
            getattr(annotation, "face_id", None),
            getattr(annotation, "person_id", None),
            getattr(annotation, "display_name", None),
            getattr(annotation, "box_x", None),
            getattr(annotation, "box_y", None),
            getattr(annotation, "box_w", None),
            getattr(annotation, "box_h", None),
            getattr(annotation, "image_width", None),
            getattr(annotation, "image_height", None),
            str(thumbnail_path) if thumbnail_path is not None else None,
            getattr(annotation, "is_manual", False),
        )

    def _face_avatar_widgets(self) -> list[_FaceAvatarWidget]:
        avatars: list[_FaceAvatarWidget] = []
        for index in range(self._face_layout.count()):
            widget = self._face_layout.itemAt(index).widget()
            if isinstance(widget, _FaceAvatarWidget):
                avatars.append(widget)
        return avatars

    def _apply_location_metadata(
        self,
        metadata: Mapping[str, Any],
        *,
        previous_rel: str | None,
    ) -> None:
        if previous_rel != self._current_rel:
            self._clear_location_results()
            self._location_dirty = False
        gps = metadata.get("gps")
        has_valid_gps = False
        if isinstance(gps, dict):
            latitude = gps.get("lat")
            longitude = gps.get("lon")
            has_valid_gps = isinstance(latitude, (int, float)) and isinstance(longitude, (int, float))

        if not self._location_capability_enabled:
            self._clear_location_results()
            self._set_widget_explicitly_visible(self._location_editor_row, False)
            self._set_widget_explicitly_visible(self._location_results, False)
            if self._location_preview_enabled:
                self._set_widget_explicitly_visible(self._location_fallback_label, False)
                self._set_widget_explicitly_visible(self._location_download_button, False)
                if has_valid_gps:
                    assert isinstance(gps, dict)
                    self._show_location_map(float(gps["lat"]), float(gps["lon"]))
                else:
                    self._hide_location_map(clear=True)
            else:
                self._hide_location_map(clear=False)
                self._location_fallback_label.setText(self._location_fallback_display_text())
                self._set_widget_explicitly_visible(self._location_fallback_label, True)
                self._set_widget_explicitly_visible(self._location_download_button, True)
            return

        self._set_widget_explicitly_visible(self._location_fallback_label, False)
        self._set_widget_explicitly_visible(self._location_download_button, False)
        self._set_widget_explicitly_visible(self._location_editor_row, True)
        location_text = metadata.get("location") or metadata.get("place")
        normalized_location = (
            str(location_text).strip()
            if isinstance(location_text, str) and str(location_text).strip()
            else ""
        )
        should_replace_editor_text = (
            previous_rel != self._current_rel
            or (not self._location_editor.hasFocus() and not self._location_dirty)
        )
        if should_replace_editor_text:
            self._updating_location_ui = True
            try:
                self._location_editor.setText(normalized_location)
            finally:
                self._updating_location_ui = False
            self._location_dirty = False
        self._location_editor.setPlaceholderText(
            self._location_placeholder_text() if not normalized_location else ""
        )

        if has_valid_gps:
            assert isinstance(gps, dict)
            self._show_location_map(float(gps["lat"]), float(gps["lon"]))
        else:
            self._hide_location_map(clear=True)

    def _handle_location_text_edited(self, text: str) -> None:
        if self._updating_location_ui:
            return
        self._location_dirty = True
        self._selected_location_suggestion = None
        self._location_confirm_button.setEnabled(False)
        if not text.strip():
            self._clear_location_results()
        if not self._location_capability_enabled:
            self._clear_location_results()
            return
        self.locationQueryChanged.emit(text)

    def _handle_location_item_clicked(self, item: QListWidgetItem) -> None:
        self._select_location_item(item, update_editor=True)

    def _handle_location_item_activated(self, item: QListWidgetItem) -> None:
        self._select_location_item(item, update_editor=True)
        self._queue_location_confirm_requested()

    def _handle_location_row_changed(self, row: int) -> None:
        if not self._apply_location_suggestion_for_results_row(
            row,
            update_editor=False,
        ):
            self._selected_location_suggestion = None
            self._location_confirm_button.setEnabled(False)

    def _select_location_item(self, item: QListWidgetItem, *, update_editor: bool) -> None:
        row = self._location_results.row(item)
        if row < 0:
            return
        blocker = QSignalBlocker(self._location_results)
        try:
            self._location_results.setCurrentItem(item)
        finally:
            del blocker
        self._apply_location_suggestion_for_results_row(
            row,
            update_editor=update_editor,
        )

    def _apply_location_suggestion_for_results_row(
        self,
        row: int,
        *,
        update_editor: bool,
    ) -> bool:
        if row < 0 or row >= self._location_results.count():
            return False
        item = self._location_results.item(row)
        index = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        if not isinstance(index, int) or index < 0 or index >= len(self._location_suggestions):
            return False
        return self._apply_location_suggestion(
            index,
            update_editor=update_editor,
        )

    def _apply_location_suggestion(
        self,
        index: int,
        *,
        update_editor: bool,
    ) -> bool:
        if index < 0 or index >= len(self._location_suggestions):
            return False
        suggestion = self._location_suggestions[index]
        self._selected_location_suggestion = suggestion
        if update_editor:
            display_name = str(getattr(suggestion, "display_name", "") or "").strip()
            if display_name:
                self._updating_location_ui = True
                try:
                    self._location_editor.setText(display_name)
                finally:
                    self._updating_location_ui = False
                self._location_editor.setFocus(Qt.FocusReason.OtherFocusReason)
            self._location_dirty = True
        self._location_confirm_button.setEnabled(True)
        return True

    def _apply_current_location_suggestion(
        self,
        *,
        update_editor: bool,
    ) -> bool:
        if self._location_results.count() <= 0:
            return False
        row = self._location_results.currentRow()
        if row < 0:
            row = 0
        return self._apply_location_suggestion_for_results_row(
            row,
            update_editor=update_editor,
        )

    def _queue_location_confirm_requested(self) -> None:
        if self._location_confirm_queued:
            return
        self._location_confirm_queued = True
        QTimer.singleShot(0, self._emit_location_confirm_requested)

    def _emit_location_confirm_requested(self) -> None:
        self._location_confirm_queued = False
        if not self._location_capability_enabled:
            return
        self._apply_current_location_suggestion(
            update_editor=True,
        )
        query = self._location_editor.text().strip()
        if not query:
            return
        suggestion = self._selected_location_suggestion
        if suggestion is None:
            return
        self._clear_location_results()
        self.locationConfirmRequested.emit(query, suggestion)

    def _clear_location_results(self) -> None:
        self._location_suggestions = []
        self._selected_location_suggestion = None
        self._location_results.clear()
        self._set_widget_explicitly_visible(self._location_results, False)
        self._location_confirm_button.setEnabled(False)

    def _position_location_results_popup(self) -> None:
        row_height = max(28, self._location_results.sizeHintForRow(0))
        visible_rows = min(max(1, self._location_results.count()), 5)
        height = min(150, row_height * visible_rows + 8)
        width = max(self._location_editor.width(), self._location_editor_row.width())
        global_top_left = self._location_editor.mapToGlobal(
            QPoint(0, self._location_editor.height() + 4)
        )
        self._location_results.setGeometry(
            global_top_left.x(),
            global_top_left.y(),
            max(220, width),
            max(36, height),
        )

    @staticmethod
    def _set_widget_explicitly_visible(widget: QWidget, visible: bool) -> None:
        if visible:
            if widget.isHidden():
                widget.show()
            return
        if not widget.isHidden():
            widget.hide()

    def _show_location_map(self, latitude: float, longitude: float) -> None:
        target = (float(latitude), float(longitude))
        self._location_map.prepare_for_panel_width(self._available_location_map_width())
        self._set_widget_explicitly_visible(self._location_map, True)
        current_lat, current_lon = self._location_map.current_location()
        should_update_location = (
            self._last_location_map_target is None
            or current_lat is None
            or current_lon is None
            or abs(self._last_location_map_target[0] - target[0]) > 1e-6
            or abs(self._last_location_map_target[1] - target[1]) > 1e-6
            or abs(float(current_lat) - target[0]) > 1e-6
            or abs(float(current_lon) - target[1]) > 1e-6
        )
        if should_update_location:
            self._location_map.set_location(target[0], target[1])
            self._last_location_map_target = target
        if self.isVisible():
            self._location_map.prepare_surface()
            self._location_map.schedule_deferred_content()
        self._location_container.updateGeometry()
        location_layout = self._location_container.layout()
        if location_layout is not None:
            location_layout.invalidate()
            location_layout.activate()

    def _hide_location_map(self, *, clear: bool) -> None:
        self._set_widget_explicitly_visible(self._location_map, False)
        if clear:
            self._location_map.clear_location(request_repaint=False)
            self._last_location_map_target = None

    def _available_location_map_width(self) -> int:
        width = self._location_container.width()
        if width <= 0:
            width = self._body_scroll.viewport().width()
            margins = self._content_layout.contentsMargins()
            width -= margins.left() + margins.right()
        return max(1, width)

    def _handle_location_editor_key_press(self, event: QKeyEvent) -> bool:
        key = event.key()
        if key not in (
            Qt.Key.Key_Down,
            Qt.Key.Key_Up,
            Qt.Key.Key_Return,
            Qt.Key.Key_Enter,
            Qt.Key.Key_Escape,
        ):
            return False
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._queue_location_confirm_requested()
            return True
        if self._location_results.count() <= 0:
            return key == Qt.Key.Key_Escape
        if key == Qt.Key.Key_Escape:
            self._clear_location_results()
            return True

        current_row = self._location_results.currentRow()
        if current_row < 0:
            current_row = 0
        if key == Qt.Key.Key_Down:
            current_row = min(self._location_results.count() - 1, current_row + 1)
        else:
            current_row = max(0, current_row - 1)
        blocker = QSignalBlocker(self._location_results)
        try:
            self._location_results.setCurrentRow(current_row)
        finally:
            del blocker
        self._apply_location_suggestion_for_results_row(
            current_row,
            update_editor=True,
        )
        return True

    def _handle_location_results_key_press(self, event: QKeyEvent) -> bool:
        key = event.key()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._apply_current_location_suggestion(
                update_editor=True,
            )
            self._queue_location_confirm_requested()
            return True
        if key == Qt.Key.Key_Escape:
            self._clear_location_results()
            self._location_editor.setFocus(Qt.FocusReason.OtherFocusReason)
            return True
        if key not in (Qt.Key.Key_Down, Qt.Key.Key_Up) or self._location_results.count() <= 0:
            return False
        current_row = self._location_results.currentRow()
        if current_row < 0:
            current_row = 0
        if key == Qt.Key.Key_Down:
            current_row = min(self._location_results.count() - 1, current_row + 1)
        else:
            current_row = max(0, current_row - 1)
        blocker = QSignalBlocker(self._location_results)
        try:
            self._location_results.setCurrentRow(current_row)
        finally:
            del blocker
        self._apply_location_suggestion_for_results_row(
            current_row,
            update_editor=True,
        )
        self._location_editor.setFocus(Qt.FocusReason.OtherFocusReason)
        return True

    def _rebuild_face_strip(self, *, replacements: Mapping[str, str] | None = None) -> None:
        updates_enabled = self._face_container.updatesEnabled()
        if updates_enabled:
            self._face_container.setUpdatesEnabled(False)
        try:
            avatars = {
                (getattr(widget._annotation, "kind", "person"), widget._annotation.face_id): widget
                for widget in self._face_avatar_widgets()
            }
            previous_ids = {saved: pending for pending, saved in (replacements or {}).items()}
            while self._face_layout.count() > 0:
                self._face_layout.takeAt(0)
            for annotation in self._asset_faces:
                kind = getattr(annotation, "kind", "person")
                avatar = avatars.pop((kind, annotation.face_id), None)
                if avatar is None:
                    avatar = avatars.pop((kind, previous_ids.get(annotation.face_id)), None)
                if avatar is None:
                    avatar = self._make_face_avatar(annotation)
                else:
                    avatar.set_annotation(annotation)
                    avatar.set_candidates(self._face_action_candidates)
                self._face_layout.addWidget(avatar)
            for avatar in avatars.values():
                avatar.hide()
                avatar.deleteLater()
            self._face_add_button.show()
            self._face_layout.addWidget(self._face_add_button)
            self._face_separator.setVisible(True)
            self._face_container.setVisible(True)
        finally:
            if updates_enabled:
                self._face_container.setUpdatesEnabled(True)

    def _make_face_avatar(self, annotation: object) -> QLabel:
        label = _FaceAvatarWidget(annotation, self._face_action_candidates, self._face_container)
        label.deleteRequested.connect(self.faceDeleteRequested.emit)
        label.moveRequested.connect(self.faceMoveRequested.emit)
        label.newPersonRequested.connect(self.faceMoveToNewPersonRequested.emit)
        return label

    def _refresh_panel_geometry(self, *, recenter: bool = False) -> None:
        """Refresh scrollable body geometry without resizing the fixed shell."""

        self.ensurePolished()
        self._metadata_layout.invalidate()
        self._metadata_layout.activate()
        self._face_layout.invalidate()
        self._content_layout.invalidate()
        self._content_layout.activate()
        viewport_width = self._body_scroll.viewport().width()
        if viewport_width <= 1:
            viewport_width = max(1, self._card.width())
        margins = self._content_layout.contentsMargins()
        content_width = max(1, viewport_width - margins.left() - margins.right())
        content_height = (
            self._content_layout.totalHeightForWidth(viewport_width)
            if self._content_layout.hasHeightForWidth()
            else self._content_layout.sizeHint().height()
        )
        self._body_content.setMinimumWidth(0)
        self._body_content.setMinimumHeight(max(0, content_height))
        self._body_content.resize(
            max(1, viewport_width),
            max(self._body_scroll.viewport().height(), content_height),
        )
        self._body_content.updateGeometry()
        self._location_map.prepare_for_panel_width(content_width)
        if recenter:
            self._center_over_parent()

    def _refresh_or_schedule_panel_geometry(self, *, recenter: bool = False) -> None:
        """Refresh body layouts immediately or defer them to the active batch."""

        if self._content_update_depth > 0:
            self._pending_geometry_refresh = True
            self._pending_geometry_recenter = self._pending_geometry_recenter or recenter
            return
        self._refresh_panel_geometry(recenter=recenter)

    def _center_over_parent(self) -> None:
        """Center the panel over its parent using the current widget size."""

        parent = self.parentWidget()
        if parent is None or not parent.isVisible():
            return
        center = parent.geometry().center()
        self.move(
            center.x() - self.width() // 2,
            center.y() - self.height() // 2,
        )

    def _reset_body_scroll_to_top(self) -> None:
        scrollbar = self._body_scroll.verticalScrollBar()
        scrollbar.setValue(0)

    def _sync_body_scrollbar_state(self, minimum: int, maximum: int) -> None:
        scrollbar = self._body_scroll.verticalScrollBar()
        has_overflow = maximum > minimum
        scrollbar.setEnabled(has_overflow)
        if has_overflow:
            scrollbar.setStyleSheet("")
            return
        scrollbar.setStyleSheet(
            "QScrollBar:vertical, QScrollBar::groove:vertical, "
            "QScrollBar::handle:vertical, QScrollBar::add-page:vertical, "
            "QScrollBar::sub-page:vertical, QScrollBar::add-line:vertical, "
            "QScrollBar::sub-line:vertical, QScrollBar::up-arrow:vertical, "
            "QScrollBar::down-arrow:vertical { background: transparent; border: none; }"
        )

    def _handle_body_scroll_value_changed(self, _value: int) -> None:
        self._set_widget_explicitly_visible(self._location_results, False)
        self._location_map.refresh_after_ancestor_scroll()

    def _panel_screen(self):
        if self._centered:
            screen = QGuiApplication.screenAt(self.frameGeometry().center())
            if screen is not None:
                return screen
        parent = self.parentWidget()
        if parent is not None:
            screen_getter = getattr(parent, "screen", None)
            if callable(screen_getter):
                screen = screen_getter()
                if screen is not None:
                    return screen
        return QGuiApplication.primaryScreen()

    def _apply_shell_size(self, *, force: bool = False) -> bool:
        screen = self._panel_screen()
        if screen is None:
            target = QSize(self._PANEL_WIDTH, self._PANEL_HEIGHT)
            screen_key: tuple[object, ...] = ("default",)
        else:
            available = screen.availableGeometry()
            target = QSize(
                max(1, min(self._PANEL_WIDTH, available.width() - self._SCREEN_HORIZONTAL_MARGIN)),
                max(1, min(self._PANEL_HEIGHT, available.height() - self._SCREEN_VERTICAL_MARGIN)),
            )
            screen_key = (
                screen.name(),
                available.x(),
                available.y(),
                available.width(),
                available.height(),
            )
        if not force and screen_key == self._shell_screen_key:
            return False
        self._shell_screen_key = screen_key
        self.setFixedSize(target)
        return True

    def _try_start_system_drag(self) -> bool:
        """Ask the window manager to move the frameless tool window if possible."""

        handle = self.windowHandle()
        if handle is None:
            return False
        try:
            return bool(handle.startSystemMove())
        except RuntimeError:
            return False

    def _begin_drag(self, event: QMouseEvent) -> bool:
        """Start a native or manual drag from a title-bar mouse press."""

        if event.button() != Qt.MouseButton.LeftButton:
            return False
        if self._try_start_system_drag():
            self._drag_active = False
            self._drag_offset = None
            return True
        self._drag_active = True
        self._drag_offset = (
            event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        )
        return True

    def _continue_drag(self, event: QMouseEvent) -> bool:
        """Advance a manual drag if one is active."""

        if not self._drag_active:
            return False
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            self._drag_active = False
            self._drag_offset = None
            return True
        if self._drag_offset is None:
            return True
        target = event.globalPosition().toPoint() - self._drag_offset
        self.move(target)
        handle = self.windowHandle()
        if handle is not None:
            try:
                handle.setPosition(target)
            except RuntimeError:
                pass
        return True

    def _end_drag(self) -> bool:
        """Terminate a manual drag session."""

        if not self._drag_active:
            return False
        self._drag_active = False
        self._drag_offset = None
        return True

    # ------------------------------------------------------------------
    # QWidget overrides
    # ------------------------------------------------------------------
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        is_title_target = watched in (self._title_bar, self._title_label)
        is_drag_event = event.type() in self._DRAG_EVENT_TYPES
        if is_title_target and is_drag_event:
            mouse_event = event  # type: ignore[assignment]
            if event.type() == QEvent.Type.MouseButtonPress and self._begin_drag(mouse_event):
                mouse_event.accept()
                return True
            if event.type() == QEvent.Type.MouseMove and self._continue_drag(mouse_event):
                mouse_event.accept()
                return True
            if event.type() == QEvent.Type.MouseButtonRelease and self._end_drag():
                mouse_event.accept()
                return True
        if watched in (self._location_editor, self._location_results):
            if event.type() == QEvent.Type.ShortcutOverride:
                key_event = event  # type: ignore[assignment]
                if key_event.key() in (
                    Qt.Key.Key_Down,
                    Qt.Key.Key_Up,
                    Qt.Key.Key_Return,
                    Qt.Key.Key_Enter,
                    Qt.Key.Key_Escape,
                ):
                    key_event.accept()
                    return True
            if event.type() == QEvent.Type.KeyPress:
                key_event = event  # type: ignore[assignment]
                handled = (
                    self._handle_location_editor_key_press(key_event)
                    if watched is self._location_editor
                    else self._handle_location_results_key_press(key_event)
                )
                if handled:
                    key_event.accept()
                    return True
            if event.type() == QEvent.Type.KeyRelease:
                key_event = event  # type: ignore[assignment]
                if key_event.key() in (
                    Qt.Key.Key_Down,
                    Qt.Key.Key_Up,
                    Qt.Key.Key_Return,
                    Qt.Key.Key_Enter,
                    Qt.Key.Key_Escape,
                ):
                    key_event.accept()
                    return True
        return super().eventFilter(watched, event)

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.PaletteChange:
            self._apply_close_button_style()
            self._update_face_add_button_icon()
            self._shadow_surface.update()
            self._card.update()
        if event.type() == QEvent.Type.FontChange:
            self._refresh_or_schedule_panel_geometry()
        super().changeEvent(event)

    def showEvent(self, event: QShowEvent) -> None:
        """Centre the panel over its parent window the first time it appears."""

        self.prepare_for_presentation()
        super().showEvent(event)
        shell_changed = self._apply_shell_size()
        first_show = not self._centered
        if first_show:
            self._centered = True
        self._refresh_panel_geometry(recenter=first_show or shell_changed)
        if self._location_preview_enabled:
            self._location_map.schedule_deferred_content()

    def hideEvent(self, event) -> None:  # type: ignore[override]
        self._set_widget_explicitly_visible(self._location_results, False)
        super().hideEvent(event)

    def moveEvent(self, event) -> None:  # type: ignore[override]
        super().moveEvent(event)
        if not self._location_results.isHidden():
            self._position_location_results_popup()

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._refresh_panel_geometry()
        if not self._location_results.isHidden():
            self._position_location_results_popup()

    def closeEvent(self, event) -> None:  # type: ignore[override]
        """Convert native close requests into reusable-panel dismissal."""

        event.ignore()
        self.dismiss()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        """Begin a drag when clicking on the title bar area."""

        if event.button() == Qt.MouseButton.LeftButton:
            local_pos = event.position().toPoint()
            title_pos = self._title_bar.mapFrom(self, local_pos)
            if self._title_bar.rect().contains(title_pos):
                if self._begin_drag(event):
                    event.accept()
                    return
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        """Move the panel when dragging the title bar."""

        if self._continue_drag(event):
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        """End a title-bar drag."""

        if self._end_drag():
            event.accept()
            return
        super().mouseReleaseEvent(event)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _format_metadata(self, metadata: Mapping[str, Any]) -> _FormattedMetadata:
        """Return a :class:`_FormattedMetadata` snapshot for *metadata*."""

        info = dict(metadata)
        name = self._resolve_name(info)
        timestamp = self._format_timestamp(info.get("dt"))
        camera = self._format_camera(info)
        lens = self._format_lens(info)
        is_video = bool(info.get("is_video"))
        summary = (
            self._format_video_summary(info)
            if is_video
            else self._format_photo_summary(info)
        )
        exposure_line = (
            self._format_video_details(info)
            if is_video
            else self._format_exposure_line(info)
        )
        return _FormattedMetadata(
            name=name,
            timestamp=timestamp,
            camera=camera,
            lens=lens,
            summary=summary,
            exposure_line=exposure_line,
            is_video=is_video,
        )

    def _resolve_name(self, info: Mapping[str, Any]) -> str:
        """Return a human readable filename from *info*."""

        name = info.get("name")
        if isinstance(name, str) and name:
            return name
        rel = info.get("rel")
        if isinstance(rel, str) and rel:
            return Path(rel).name
        abs_path = info.get("abs")
        if isinstance(abs_path, str) and abs_path:
            return Path(abs_path).name
        return ""

    def _format_timestamp(self, value: Any) -> str:
        """Return *value* formatted using the current locale."""

        if not isinstance(value, str) or not value:
            return ""
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return ""
        localized = parsed.astimezone()
        return formatters.format_datetime(localized)

    def _format_camera(self, info: Mapping[str, Any]) -> str:
        """Combine camera make and model if they are available."""

        make = info.get("make") if isinstance(info.get("make"), str) else None
        model = info.get("model") if isinstance(info.get("model"), str) else None
        if make and model:
            if model.lower().startswith(make.lower()):
                return model
            return f"{make} {model}"
        if model:
            return model
        if make:
            return make
        return ""

    def _format_lens(self, info: Mapping[str, Any]) -> str:
        """Return the lens description augmented with focal and aperture data."""

        lens = info.get("lens") if isinstance(info.get("lens"), str) else None
        focal_text = self._format_focal_length(info.get("focal_length"))
        aperture_text = self._format_aperture(info.get("f_number"))
        components = [component for component in (focal_text, aperture_text) if component]
        # If the lens string already encodes both focal-length and aperture info
        # (e.g. a LensInfo spec string like "23mm f/2" or an iPhone model tag
        # "back camera 4.2mm f/1.6"), do not append the separate focal/aperture
        # fields — they would merely duplicate values already present in the
        # lens string.
        if lens and _LENS_SPEC_RE.search(lens):
            return lens
        if lens and components:
            return f"{lens} — {' '.join(components)}"
        if lens:
            return lens
        if components:
            return " ".join(components)
        return ""

    def _format_photo_summary(self, info: Mapping[str, Any]) -> str:
        """Compose a single line summarising the image dimensions and size."""

        width = info.get("w")
        height = info.get("h")
        dimensions = ""
        if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
            dimensions = f"{width} × {height}"

        size_text = self._format_filesize(info.get("bytes"))
        format_text = self._format_format(info)
        parts = [part for part in (dimensions, size_text, format_text) if part]
        return "    ".join(parts)

    def _format_video_summary(self, info: Mapping[str, Any]) -> str:
        """Summarise a video's dimensions, size, and codec in a single line."""

        width = info.get("w")
        height = info.get("h")
        dimensions = ""
        if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
            dimensions = f"{width} × {height}"

        size_text = self._format_filesize(info.get("bytes"))
        codec_text = self._format_codec(info)
        parts = [part for part in (dimensions, size_text, codec_text) if part]
        return "    ".join(parts)

    def _format_exposure_line(self, info: Mapping[str, Any]) -> str:
        """Compose the ISO, focal length, EV, aperture, and shutter speed line."""

        iso_value = info.get("iso")
        iso_text = ""
        if isinstance(iso_value, (int, float)):
            iso_text = tr("InfoPanel", "ISO {value}").format(
                value=formatters.format_integer(int(round(float(iso_value))))
            )

        focal_text = self._format_focal_length(info.get("focal_length"))
        ev_text = self._format_exposure_comp(info.get("exposure_compensation"))
        aperture_text = self._format_aperture(info.get("f_number"))
        shutter_text = self._format_shutter(info.get("exposure_time"))

        parts = [part for part in (iso_text, focal_text, ev_text, aperture_text, shutter_text) if part]
        return "    ".join(parts)

    def _format_video_details(self, info: Mapping[str, Any]) -> str:
        """Compose the frame-rate and duration line for a video asset."""

        frame_rate_text = self._format_frame_rate(info.get("frame_rate"))
        duration_text = self._format_duration(info.get("dur"))
        codec_summary = self._format_codec(info)
        codec_text = ""
        # Show the codec twice only when the summary had no value; this keeps
        # the layout tidy while still surfacing the information somewhere.
        if not codec_summary:
            codec_text = self._format_format(info)

        parts = [part for part in (frame_rate_text, duration_text, codec_text) if part]
        return "    ".join(parts)

    def _format_focal_length(self, value: Any) -> str:
        """Return a formatted focal length string in millimetres."""

        numeric = self._coerce_float(value)
        if numeric is None or numeric <= 0:
            return ""
        if abs(numeric - round(numeric)) < 0.05:
            return f"{int(round(numeric))} mm"
        return f"{numeric:.1f} mm"

    def _format_aperture(self, value: Any) -> str:
        """Return a formatted aperture string (ƒ-number)."""

        numeric = self._coerce_float(value)
        if numeric is None or numeric <= 0:
            return ""
        return f"ƒ{self._format_decimal(numeric, precision=2)}"

    def _format_exposure_comp(self, value: Any) -> str:
        """Return exposure compensation in EV when available."""

        numeric = self._coerce_float(value)
        if numeric is None:
            return ""
        text = self._format_decimal(numeric, precision=2)
        return tr("InfoPanel", "{value} EV").format(value=text)

    def _format_shutter(self, value: Any) -> str:
        """Return shutter speed formatted as a fraction when suitable."""

        numeric = self._coerce_float(value)
        if numeric is None or numeric <= 0:
            return ""
        if numeric >= 1:
            return f"{self._format_decimal(numeric, precision=2)} s"
        fraction = Fraction(numeric).limit_denominator(8000)
        approx = fraction.numerator / fraction.denominator
        if abs(approx - numeric) <= 1e-4:
            if fraction.numerator == 1:
                return f"1/{fraction.denominator} s"
            return f"{fraction.numerator}/{fraction.denominator} s"
        return f"{self._format_decimal(numeric, precision=4)} s"

    def _format_filesize(self, value: Any) -> str:
        """Return *value* expressed in human readable units."""

        return formatters.format_file_size(value)

    def _format_codec(self, info: Mapping[str, Any]) -> str:
        """Return a readable codec label derived from the stored metadata."""

        codec_value = info.get("codec")
        if isinstance(codec_value, str):
            candidate = codec_value.strip()
            if not candidate:
                return ""
            if "," in candidate:
                candidate = candidate.split(",", 1)[0].strip()
            if "/" in candidate:
                candidate = candidate.split("/")[-1].strip()
            if "(" in candidate:
                candidate = candidate.split("(")[0].strip()
            normalized = candidate.replace(".", "").replace("-", "").replace(" ", "").upper()
            mapping = {
                "H264": "H.264",
                "AVC": "H.264",
                "AVC1": "H.264",
                "H265": "H.265",
                "HEVC": "HEVC",
                "X265": "H.265",
                "PRORES": "ProRes",
            }
            if normalized in mapping:
                return mapping[normalized]
            if candidate.isupper():
                return candidate
            if candidate.islower():
                return candidate.upper()
            return candidate
        return self._format_format(info)

    def _format_frame_rate(self, value: Any) -> str:
        """Return the frame-rate with two decimal places when available."""

        numeric = self._coerce_float(value)
        if numeric is None or numeric <= 0:
            return ""
        return tr("InfoPanel", "{value} fps").format(
            value=self._format_decimal(numeric, precision=2)
        )

    def _format_duration(self, value: Any) -> str:
        """Return a short ``mm:ss`` or ``hh:mm:ss`` string for *value* seconds."""

        numeric = self._coerce_float(value)
        if numeric is None or numeric < 0:
            return ""
        total_seconds = int(round(numeric))
        minutes, seconds = divmod(total_seconds, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours:d}:{minutes:02d}:{seconds:02d}"
        return f"{minutes:d}:{seconds:02d}"

    def _format_format(self, info: Mapping[str, Any]) -> str:
        """Return a short label describing the image format."""

        name = info.get("name") if isinstance(info.get("name"), str) else None
        if name:
            suffix = Path(name).suffix
            if suffix:
                extension = suffix.lstrip(".")
                if extension.lower() in {"heic", "heif"}:
                    return "HEIF"
                return extension.upper()
        mime = info.get("mime") if isinstance(info.get("mime"), str) else None
        if mime:
            subtype = mime.split("/")[-1]
            if subtype.lower() in {"heic", "heif"}:
                return "HEIF"
            return subtype.upper()
        return ""

    def _format_decimal(self, value: float, *, precision: int) -> str:
        """Return *value* formatted with ``precision`` decimal places."""

        return formatters.format_decimal(value, precision=precision)

    def _coerce_float(self, value: Any) -> Optional[float]:
        """Return *value* as ``float`` when it represents a numeric quantity."""

        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str) and value.strip():
            try:
                return float(value)
            except ValueError:
                return None
        return None


def _avatar_pixmap(path: Path | None) -> QPixmap | None:
    if path is None or not path.exists():
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    cache_key = (
        str(path.resolve()),
        int(stat.st_mtime_ns),
        int(stat.st_size),
        _FACE_AVATAR_DIAMETER,
    )
    cached = _AVATAR_PIXMAP_CACHE.get(cache_key)
    if cached is not None and not cached.isNull():
        return QPixmap(cached)
    source = load_qpixmap(path)
    if source is None or source.isNull():
        return None
    size = _FACE_AVATAR_DIAMETER
    scaled = source.scaled(
        size,
        size,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    rounded = QPixmap(size, size)
    rounded.fill(Qt.GlobalColor.transparent)
    painter = QPainter(rounded)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    clip = QPainterPath()
    clip.addEllipse(QRectF(0.0, 0.0, float(size), float(size)))
    painter.setClipPath(clip)
    painter.drawPixmap(0, 0, scaled)
    painter.end()
    if len(_AVATAR_PIXMAP_CACHE) >= _AVATAR_PIXMAP_CACHE_MAX:
        _AVATAR_PIXMAP_CACHE.pop(next(iter(_AVATAR_PIXMAP_CACHE)), None)
    _AVATAR_PIXMAP_CACHE[cache_key] = QPixmap(rounded)
    return rounded
