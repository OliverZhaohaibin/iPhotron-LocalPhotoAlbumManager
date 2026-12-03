"""Recognition progress and failures, independent of presentation and runtimes."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum


class RecognitionScanStatusCode(StrEnum):
    QUEUED = "queued"
    PREPARING = "preparing"
    WAITING = "waiting"
    RECOVERING = "recovering"
    SCANNING = "scanning"
    COMPLETED = "completed"
    DISABLED = "disabled"
    UNAVAILABLE = "unavailable"
    MODELS_REQUIRED = "models_required"
    INVALID_MODEL_OVERRIDE = "invalid_model_override"
    RUNTIME_UNAVAILABLE = "runtime_unavailable"
    CONSOLIDATION_PAUSED = "consolidation_paused"
    PAUSED = "paused"
    ASSET_RETRY = "asset_retry"
    ASSET_FAILED = "asset_failed"


@dataclass(frozen=True, slots=True)
class RecognitionScanStatus:
    code: RecognitionScanStatusCode
    # Diagnostics are original data; user-facing sentences are translated by GUI.
    reason: str = ""


ACTIVE_SCAN_STATUS_CODES = frozenset(
    {
        RecognitionScanStatusCode.PREPARING,
        RecognitionScanStatusCode.WAITING,
        RecognitionScanStatusCode.RECOVERING,
        RecognitionScanStatusCode.SCANNING,
    }
)


def scan_completion_status(counts: Mapping[str, int]) -> RecognitionScanStatus:
    """Report remaining work, rather than retaining an earlier batch's warning."""

    if counts.get("failed", 0) > 0:
        code = RecognitionScanStatusCode.ASSET_FAILED
    elif counts.get("retry", 0) > 0:
        code = RecognitionScanStatusCode.ASSET_RETRY
    elif counts.get("pending", 0) > 0:
        code = RecognitionScanStatusCode.QUEUED
    else:
        code = RecognitionScanStatusCode.COMPLETED
    return RecognitionScanStatus(code)
