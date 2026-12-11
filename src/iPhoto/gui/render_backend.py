"""Platform QRhi backend selection for media preview widgets."""

from __future__ import annotations

import logging
import os
import sys

from PySide6.QtGui import QSurfaceFormat
from PySide6.QtWidgets import QRhiWidget

_LOGGER = logging.getLogger(__name__)
_TRUE_ENV_VALUES = {"1", "true", "yes", "on"}
_VALID_BACKENDS = {"auto", "metal", "opengl", "d3d11"}


def desktop_opengl_surface_format(platform: str | None = None) -> QSurfaceFormat:
    platform = sys.platform if platform is None else platform
    surface_format = QSurfaceFormat()
    surface_format.setRenderableType(QSurfaceFormat.RenderableType.OpenGL)
    surface_format.setDepthBufferSize(24)
    surface_format.setStencilBufferSize(8)
    # Frameless translucent windows need alpha in the top-level composition.
    surface_format.setAlphaBufferSize(8 if platform in {"darwin", "win32"} else 0)
    surface_format.setSamples(0)
    return surface_format


def _normalised_backend_override() -> str:
    raw_value = os.environ.get("IPHOTO_RHI_BACKEND", "auto").strip().lower()
    if raw_value in _VALID_BACKENDS:
        return raw_value
    _LOGGER.warning(
        "Ignoring unsupported IPHOTO_RHI_BACKEND=%r; expected auto, metal, opengl, or d3d11",
        raw_value,
    )
    return "auto"


def _qt_api(name: str):
    return getattr(QRhiWidget.Api, name, None)


def select_qrhi_widget_api() -> "QRhiWidget.Api":
    """Return the QRhiWidget backend used by media preview widgets."""

    override = _normalised_backend_override()
    opengl_api = _qt_api("OpenGL")
    metal_api = _qt_api("Metal")
    d3d11_api = _qt_api("Direct3D11")

    def require_opengl() -> "QRhiWidget.Api":
        if opengl_api is None:
            raise RuntimeError("This Qt build does not expose the QRhi OpenGL backend")
        return opengl_api

    if override == "opengl":
        return require_opengl()

    if override == "metal":
        if metal_api is not None:
            return metal_api
        _LOGGER.warning("IPHOTO_RHI_BACKEND=metal requested but this Qt build has no Metal QRhi backend")
        return require_opengl()

    if override == "d3d11":
        if sys.platform == "win32" and d3d11_api is not None:
            return d3d11_api
        _LOGGER.warning(
            "IPHOTO_RHI_BACKEND=d3d11 requested outside a compatible Windows Qt build; "
            "falling back to OpenGL"
        )
        return require_opengl()

    if sys.platform == "darwin" and metal_api is not None:
        return metal_api
    return require_opengl()


def selected_rhi_backend_name() -> str:
    return qrhi_api_name(select_qrhi_widget_api())


def qrhi_api_name(api: "QRhiWidget.Api | None") -> str:
    if api is None:
        return "unknown"
    name = getattr(api, "name", "")
    if name:
        return str(name).lower()
    return str(api).split(".")[-1].lower()


def is_opengl_api(api: "QRhiWidget.Api | None") -> bool:
    return qrhi_api_name(api) == "opengl"


def should_configure_global_desktop_opengl() -> bool:
    """Return whether app startup should set global desktop OpenGL defaults."""

    if os.environ.get("IPHOTO_DISABLE_OPENGL", "").strip().lower() in _TRUE_ENV_VALUES:
        return False
    override = _normalised_backend_override()
    return not (sys.platform == "darwin" and override != "opengl")
