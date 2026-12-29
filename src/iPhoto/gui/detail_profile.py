"""Asynchronous, privacy-safe Detail performance diagnostics."""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from contextlib import contextmanager
from functools import wraps
from queue import Empty, Full, Queue
from threading import Lock, Thread
from typing import Final

LOGGER = logging.getLogger(__name__)

_TRUTHY: Final = {"1", "true", "yes", "on"}
_PROFILE_LOCK = Lock()
_STOP: Final = object()
_WRITER: _AsyncDetailEventWriter | None = None


@contextmanager
def render_stage(owner, stage: str, *, success_check=None, **details):
    """Measure CPU work without synchronizing the driver or creating a context."""
    if not detail_profile_enabled():
        yield
        return
    workflow = getattr(owner, "_profile_scope", "detail")
    generation = getattr(owner, "_profile_request_generation", getattr(owner, "_request_generation", 0))
    prefix = "preview_" if workflow == "long_press_preview" else ""
    frame = getattr(owner, "_profile_frame", {}) if prefix else {}
    serial = frame.get("content_serial", 0)
    if serial > 4 and serial % 8 and stage.startswith("video_"):
        yield
        return
    started = time.perf_counter()
    fields = {**frame, **details}
    emit_detail_event(prefix + stage + "_start", generation=generation, workflow=workflow, **fields)
    success = False
    try:
        yield
        success = True
    finally:
        emit_detail_event(
            prefix + stage + "_end", generation=generation, workflow=workflow,
            success=success and (success_check() if success_check is not None else True),
            duration_ms=(time.perf_counter() - started) * 1000,
            **fields,
        )


def profiled_render_stage(stage: str):
    def decorate(method):
        @wraps(method)
        def measured(self, *args, **kwargs):
            if stage == "gpu_initialize" and (getattr(self, "_gl_initialized", False)
                                               or getattr(self, "_initialized", False)):
                return method(self, *args, **kwargs)
            owner = getattr(self, "_parent", None) or self
            check = (lambda: bool(getattr(self, "_gl_initialized", getattr(self, "_initialized", False)))) if stage == "gpu_initialize" else None
            with render_stage(owner, stage, success_check=check):
                result = method(self, *args, **kwargs)
            return result
        return measured
    return decorate


def record_first_render_event(owner, stage: str) -> None:
    """Record command issuance, never claim GPU completion or physical scanout."""
    if not detail_profile_enabled():
        return
    generation = getattr(owner, "_profile_request_generation", 0)
    stages = getattr(owner, "_profile_first_render_events", None)
    if stages is None:
        stages = owner._profile_first_render_events = {}
    if stages.get(stage) == generation:
        return
    stages[stage] = generation
    workflow = getattr(owner, "_profile_scope", "detail")
    prefix = "preview_" if workflow == "long_press_preview" else ""
    emit_detail_event(prefix + stage, generation=generation, workflow=workflow,
                      completion="commands_recorded")


def detail_profile_enabled() -> bool:
    """Return whether Detail profiling is enabled for this process."""

    return os.environ.get("IPHOTO_DETAIL_PROFILE", "").strip().lower() in _TRUTHY


def log_detail_profile(
    component: str,
    stage: str,
    elapsed_ms: float | None = None,
    **details: object,
) -> None:
    """Emit a human-readable diagnostic line when profiling is enabled."""

    if not detail_profile_enabled():
        return

    suffix = ""
    if details:
        suffix = " " + " ".join(f"{key}={value}" for key, value in details.items())
    if elapsed_ms is None:
        LOGGER.info("[detail_profile][%s] %s%s", component, stage, suffix)
    else:
        LOGGER.info(
            "[detail_profile][%s] %s %.1fms%s",
            component,
            stage,
            elapsed_ms,
            suffix,
        )


def _privacy_safe(value: object) -> object:
    if isinstance(value, Path):
        return value.name
    if isinstance(value, str) and os.path.isabs(value):
        return Path(value).name
    if isinstance(value, dict):
        return {
            str(key): _privacy_safe(item)
            for key, item in value.items()
            if str(key) not in {"path", "absolute_path", "source"}
        }
    if isinstance(value, (list, tuple)):
        return [_privacy_safe(item) for item in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


class _AsyncDetailEventWriter:
    """Own the only thread allowed to open and append the JSONL target."""

    def __init__(self, target: Path | None) -> None:
        self.target = target
        self._queue: Queue[dict[str, object] | object] = Queue(maxsize=8192)
        self._thread = Thread(
            target=self._run,
            name="iPhoto-detail-profile-writer",
            daemon=True,
        )
        self._thread.start()

    def enqueue(self, payload: dict[str, object]) -> None:
        try:
            self._queue.put_nowait(payload)
        except Full:
            LOGGER.debug("Dropping Detail profile event because the queue is full")

    def close(self, timeout_ms: int) -> None:
        try:
            self._queue.put_nowait(_STOP)
        except Full:
            # A bounded shutdown is more important than preserving diagnostics.
            try:
                self._queue.get_nowait()
            except Empty:
                pass
            try:
                self._queue.put_nowait(_STOP)
            except Full:
                return
        self._thread.join(max(0, int(timeout_ms)) / 1000.0)

    def _run(self) -> None:
        stream = None
        try:
            if self.target is not None:
                self.target.parent.mkdir(parents=True, exist_ok=True)
                stream = self.target.open("a", encoding="utf-8")
            batch: list[dict[str, object]] = []
            stopping = False
            while not stopping:
                try:
                    item = self._queue.get(timeout=0.1)
                except Empty:
                    item = None
                if item is _STOP:
                    stopping = True
                elif isinstance(item, dict):
                    batch.append(item)

                while len(batch) < 64 and not stopping:
                    try:
                        item = self._queue.get_nowait()
                    except Empty:
                        break
                    if item is _STOP:
                        stopping = True
                        break
                    if isinstance(item, dict):
                        batch.append(item)

                if not batch:
                    continue
                for payload in batch:
                    LOGGER.info(
                        "[detail_profile][open] %s generation=%s",
                        payload["stage"],
                        payload["generation"],
                    )
                    if stream is not None:
                        stream.write(
                            json.dumps(payload, ensure_ascii=False, default=str) + "\n"
                        )
                if stream is not None:
                    stream.flush()
                batch.clear()
        except OSError:
            LOGGER.debug("Detail profile writer failed", exc_info=True)
        finally:
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def _writer_for_current_configuration() -> _AsyncDetailEventWriter:
    global _WRITER

    profile_path = os.environ.get("IPHOTO_DETAIL_PROFILE_PATH", "").strip()
    target = Path(profile_path).expanduser() if profile_path else None
    with _PROFILE_LOCK:
        if _WRITER is None or _WRITER.target != target:
            if _WRITER is not None:
                _WRITER.close(500)
            _WRITER = _AsyncDetailEventWriter(target)
        return _WRITER


def emit_detail_event(stage: str, *, generation: int, **details: object) -> None:
    """Queue one timestamped event without filesystem I/O on the caller thread."""

    if not detail_profile_enabled():
        return
    safe_details = {
        key: _privacy_safe(value)
        for key, value in details.items()
        if key not in {"path", "absolute_path", "source"}
    }
    payload: dict[str, object] = {
        "stage": str(stage),
        "monotonic_ms": round(time.perf_counter() * 1000.0, 3),
        "wall_time": time.time(),
        "generation": int(generation),
        "details": safe_details,
    }
    _writer_for_current_configuration().enqueue(payload)


def shutdown_detail_profile(*, timeout_ms: int = 1000) -> None:
    """Flush queued events within a bounded application-shutdown window."""

    global _WRITER
    with _PROFILE_LOCK:
        writer = _WRITER
        _WRITER = None
    if writer is not None:
        writer.close(timeout_ms)


__all__ = [
    "detail_profile_enabled",
    "emit_detail_event",
    "log_detail_profile",
    "shutdown_detail_profile",
]
