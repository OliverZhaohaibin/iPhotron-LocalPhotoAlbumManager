"""Helpers for routing Qt and driver shader caches into managed work dirs."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import MutableMapping

from ..config import WORK_DIR_NAME
from ..utils.pathutils import ensure_work_dir


def _default_settings_path() -> Path:
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        return Path(base) / "iPhoto" / "settings.json" if base else Path.home() / "AppData" / "Roaming" / "iPhoto" / "settings.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "iPhoto" / "settings.json"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "iPhoto" / "settings.json"


def load_saved_basic_library_path(settings_path: Path | None = None) -> Path | None:
    """Return the saved Basic Library root from ``settings.json`` when available."""

    try:
        resolved_settings_path = settings_path or _default_settings_path()
        if not resolved_settings_path.exists():
            return None
        payload = json.loads(resolved_settings_path.read_text(encoding="utf-8"))
        raw_path = payload.get("basic_library_path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return None
        candidate = Path(raw_path).expanduser()
        return candidate if candidate.exists() else None
    except Exception:
        return None


def resolve_managed_work_root(
    settings_path: Path | None = None,
    *,
    home_root: Path | None = None,
    library_root: Path | None = None,
    use_saved_library: bool = True,
) -> Path:
    """Return the managed ``.iPhoto`` directory used for startup caches."""

    if library_root is None and use_saved_library:
        library_root = load_saved_basic_library_path(settings_path)
    if library_root is not None:
        candidate = Path(library_root).expanduser()
        if candidate.exists():
            return ensure_work_dir(candidate)

    user_home = home_root or Path.home()
    work_root = user_home / WORK_DIR_NAME
    work_root.mkdir(parents=True, exist_ok=True)
    return work_root


def resolve_shader_cache_root(
    settings_path: Path | None = None,
    *,
    home_root: Path | None = None,
    library_root: Path | None = None,
    use_saved_library: bool = True,
) -> Path:
    """Return the managed shader cache directory."""

    cache_root = resolve_managed_work_root(
        settings_path,
        home_root=home_root,
        library_root=library_root,
        use_saved_library=use_saved_library,
    ) / "cache" / "shaders"
    cache_root.mkdir(parents=True, exist_ok=True)
    return cache_root


def configure_shader_cache_environment(
    settings_path: Path | None = None,
    *,
    home_root: Path | None = None,
    environ: MutableMapping[str, str] | None = None,
    library_root: Path | None = None,
    use_saved_library: bool = True,
) -> Path:
    """Configure process env vars so shader caches stay under ``.iPhoto``."""

    target_env = os.environ if environ is None else environ
    media_benchmark = target_env.get("IPHOTO_PREVIEW_BENCHMARK_PLAN") or target_env.get(
        "IPHOTO_DETAIL_BENCHMARK_PLAN"
    )
    if target_env is os.environ and media_benchmark:
        from PySide6.QtCore import QStandardPaths

        # QOpenGLShaderProgram uses QStandardPaths, not QSG/Qt3D overrides.
        # Test mode is confined to this opt-in benchmark child process.
        QStandardPaths.setTestModeEnabled(True)
    if media_benchmark and target_env.get("IPHOTO_SETTINGS_PATH"):
        # A benchmark must never read saved production-library settings or write
        # its shader cache. The override is supplied only by the isolated runner.
        settings_path = Path(target_env["IPHOTO_SETTINGS_PATH"])
        home_root = settings_path.parent
        use_saved_library = False
    cache_root = resolve_shader_cache_root(
        settings_path,
        home_root=home_root,
        library_root=library_root,
        use_saved_library=use_saved_library,
    )
    driver_cache_root = cache_root / "driver"
    qt3d_cache_root = cache_root / "qt3d"
    driver_cache_root.mkdir(parents=True, exist_ok=True)
    qt3d_cache_root.mkdir(parents=True, exist_ok=True)

    pipeline_cache_path = cache_root / "qt_rhi_pipeline.bin"

    if media_benchmark:
        # Explicit parent-process cache overrides must not escape an isolated run.
        target_env.update({
            "__GL_SHADER_DISK_CACHE_PATH": str(driver_cache_root),
            "QT3D_WRITABLE_CACHE_PATH": str(qt3d_cache_root),
            "QSG_RHI_PIPELINE_CACHE_SAVE": str(pipeline_cache_path),
            "QSG_RHI_PIPELINE_CACHE_LOAD": str(pipeline_cache_path),
        })

    target_env.setdefault("__GL_SHADER_DISK_CACHE", "1")
    target_env.setdefault("__GL_SHADER_DISK_CACHE_PATH", str(driver_cache_root))
    target_env.setdefault("QT3D_WRITABLE_CACHE_PATH", str(qt3d_cache_root))
    target_env.setdefault("QSG_RHI_PIPELINE_CACHE_SAVE", str(pipeline_cache_path))
    target_env.setdefault("QSG_RHI_PIPELINE_CACHE_LOAD", str(pipeline_cache_path))
    return cache_root


__all__ = [
    "configure_shader_cache_environment",
    "load_saved_basic_library_path",
    "resolve_managed_work_root",
    "resolve_shader_cache_root",
]
