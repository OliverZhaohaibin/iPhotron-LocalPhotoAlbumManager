"""Private benchmark ablations; normal desktop use always enables the final path."""

import os


def preview_variant() -> str:
    if not os.environ.get("IPHOTO_PREVIEW_BENCHMARK_PLAN"):
        return "final"
    value = os.environ.get("IPHOTO_PREVIEW_BENCHMARK_VARIANT", "final").lower()
    if value not in {"baseline", "a", "b", "c", "final"}:
        raise ValueError("Unknown preview benchmark variant")
    return value


def speculative_media_enabled() -> bool:
    return preview_variant() in {"a", "final"}


def immediate_feedback_enabled() -> bool:
    return preview_variant() in {"c", "final"}


def cached_programs_enabled() -> bool:
    return preview_variant() in {"b", "final"}
