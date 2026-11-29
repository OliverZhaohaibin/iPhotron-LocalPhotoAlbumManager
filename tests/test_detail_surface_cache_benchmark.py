from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import detail_surface_cache_benchmark as cache_benchmark
from tools.detail_surface_cache_benchmark import (
    _fresh_probe_orders,
    _replace_fresh_process_samples,
    _replace_warm_process_samples,
    benchmark,
    compare,
    main,
    pair_fresh_process_samples,
)


def _fresh_probe(sample: int) -> dict[str, object]:
    return {
        "load_ms": float(sample),
        "consume_ms": 1.0,
        "load_to_consumed_ms": float(sample + 1),
        "store_initialization_ms": 2.0,
        "page_faults": 3,
        "rss_delta_bytes": 4,
        "checksum_calls": 0,
        "consumption_digest": "digest",
    }


def test_surface_cache_benchmark_records_candidate_contract(tmp_path: Path) -> None:
    result = benchmark(
        sizes_mib=(1,),
        warm_samples=2,
        consume_samples=2,
        repo_root=tmp_path,
        label="test",
    )

    row = result["results"][0]
    assert result["schema"] == 2
    assert result["warm_samples"] == 40
    assert result["consume_samples"] == 40
    assert row["namespace"] == "v3"
    assert row["payload_bytes"] == 1024 * 1024
    assert row["checksum_calls"] == 0
    assert row["fresh_process_checksum_calls"] == 0
    assert row["fresh_process_load_to_consumed_p95_ms"] > 0
    assert row["fresh_process_store_initialization_p95_ms"] > 0
    assert row["warm_load_to_consumed_p95_ms"] > 0
    assert row["consumption_digest"]
    assert len(row["fresh_process_samples"]) == 40
    assert len(row["warm_process_samples"]) == 40
    assert row["python_peak_bytes"] <= 8 * 1024 * 1024 + 4096


def test_surface_cache_fresh_probes_alternate_pair_order() -> None:
    assert _fresh_probe_orders(4) == [
        ("baseline", "candidate"),
        ("candidate", "baseline"),
        ("baseline", "candidate"),
        ("candidate", "baseline"),
    ]


def test_surface_cache_replaces_deferred_fresh_metrics() -> None:
    payload = {
        "consume_samples": 1,
        "results": [
            {
                "size_mib": 16,
                "consumption_digest": "digest",
                "fresh_process_samples": [_fresh_probe(99)],
            }
        ],
    }
    probes = [_fresh_probe(sample) for sample in range(1, 41)]

    _replace_fresh_process_samples(payload, size_mib=16, probes=probes)

    row = payload["results"][0]
    assert payload["consume_samples"] == 40
    assert row["fresh_process_load_p50_ms"] == 20.5
    assert row["fresh_process_load_p95_ms"] == 38.0
    assert row["fresh_process_load_to_consumed_p95_ms"] == 39.0
    assert row["fresh_process_checksum_calls"] == 0
    assert row["fresh_process_samples"] == probes


def test_surface_cache_paired_probe_measures_second_hit_in_same_process(tmp_path: Path) -> None:
    cache_benchmark._prepare_surface_cache(tmp_path, size_mib=1, revision=1)

    probe = cache_benchmark._fresh_process_probe(
        tmp_path, size_mib=1, revision=1, include_warm_probe=True,
    )

    warm = probe["warm_process_sample"]
    assert probe["checksum_calls"] == warm["checksum_calls"] == 0
    assert probe["consumption_digest"] == warm["consumption_digest"]
    assert probe["load_to_consumed_ms"] > 0
    assert warm["load_to_consumed_ms"] > 0


def test_surface_cache_pairs_both_sample_series_without_discarding_originals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reports = {
        label: {
            "results": [{
                "size_mib": 16,
                "consumption_digest": "digest",
                "checksum_calls": 0,
                "warm_process_samples": [_fresh_probe(999)],
                "warm_load_to_consumed_p95_ms": 1000.0,
            }],
        }
        for label in ("baseline", "candidate")
    }
    counts = {"baseline": 0, "candidate": 0}
    order = []

    def paired_probe(library, *, size_mib, revision, env, include_warm_probe):
        label = Path(env["PYTHONPATH"]).parent.name
        assert size_mib == 16 and revision == 1
        assert include_warm_probe
        order.append(label)
        counts[label] += 1
        return {
            **_fresh_probe(counts[label]),
            "warm_process_sample": _fresh_probe(counts[label] + 10),
        }

    monkeypatch.setattr(cache_benchmark, "_fresh_process_probe", paired_probe)
    monkeypatch.setattr(cache_benchmark, "_prepare_surface_cache_subprocess", lambda *a, **k: None)

    pair_fresh_process_samples(
        reports["baseline"], reports["candidate"],
        baseline_repo=tmp_path / "baseline", candidate_repo=tmp_path / "candidate",
        size_mib=16, samples=1,
    )

    assert order == [label for pair in _fresh_probe_orders(40) for label in pair]
    for report in reports.values():
        row = report["results"][0]
        assert report["consume_samples"] == report["warm_samples"] == 40
        assert report["warm_sampling"] == "paired_second_hit"
        assert len(row["fresh_process_samples"]) == len(row["warm_process_samples"]) == 40
        assert row["fresh_process_load_to_consumed_p95_ms"] == 39.0
        assert row["warm_load_to_consumed_p95_ms"] == 49.0
        assert row["unpaired_warm"]["warm_load_to_consumed_p95_ms"] == 1000.0
        assert row["unpaired_warm"]["warm_process_samples"] == [_fresh_probe(999)]


def test_paired_warm_metrics_keep_checksum_failures_from_both_series() -> None:
    payload = {
        "results": [{
            "size_mib": 16,
            "consumption_digest": "digest",
            "checksum_calls": 2,
            "warm_process_samples": [_fresh_probe(99)],
        }],
    }
    probes = [{**_fresh_probe(sample), "checksum_calls": 1} for sample in range(1, 41)]

    _replace_warm_process_samples(payload, size_mib=16, probes=probes)
    _replace_warm_process_samples(payload, size_mib=16, probes=probes)

    row = payload["results"][0]
    assert row["checksum_calls"] == 42
    assert row["unpaired_warm"]["checksum_calls"] == 2
    assert row["warm_load_to_consumed_p95_ms"] == 39.0


def test_paired_warm_metrics_reject_changed_pixels() -> None:
    payload = {
        "results": [{"size_mib": 16, "consumption_digest": "changed", "checksum_calls": 0}],
    }

    with pytest.raises(RuntimeError, match="surface consumption digest changed"):
        _replace_warm_process_samples(payload, size_mib=16, probes=[_fresh_probe(1)])

    assert "unpaired_warm" not in payload["results"][0]


def test_surface_cache_comparison_applies_memory_and_latency_gates() -> None:
    baseline = {
        "commit_sha": "baseline",
        "results": [
            {
                "size_mib": 16,
                "warm_hit_p95_ms": 20.0,
                "fresh_process_load_to_consumed_p95_ms": 30.0,
                "warm_load_to_consumed_p95_ms": 25.0,
            }
        ],
    }
    candidate = {
        "commit_sha": "candidate",
        "results": [
            {
                "size_mib": 16,
                "payload_bytes": 16 * 1024 * 1024,
                "checksum_calls": 0,
                "fresh_process_checksum_calls": 0,
                "python_peak_bytes": 1024,
                "rss_write_delta_bytes": 1024,
                "warm_hit_p95_ms": 21.0,
                "fresh_process_load_to_consumed_p95_ms": 31.0,
                "warm_load_to_consumed_p95_ms": 26.0,
            }
        ],
    }

    result = compare(baseline, candidate)

    assert result["passed"] is True
    assert result["schema"] == 2
    assert len(result["checks"]) == 6


def test_surface_cache_comparison_rejects_and_reports_consumed_latency_regression(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    baseline = {
        "results": [
            {
                "size_mib": 16,
                "warm_hit_p95_ms": 1.0,
                "fresh_process_load_to_consumed_p95_ms": 10.0,
                "warm_load_to_consumed_p95_ms": 10.0,
            }
        ]
    }
    candidate = {
        "results": [
            {
                "size_mib": 16,
                "payload_bytes": 16 * 1024 * 1024,
                "checksum_calls": 0,
                "fresh_process_checksum_calls": 0,
                "python_peak_bytes": 1024,
                "rss_write_delta_bytes": 1024,
                "warm_hit_p95_ms": 1.0,
                "fresh_process_load_to_consumed_p95_ms": 21.0,
                "warm_load_to_consumed_p95_ms": 10.0,
            }
        ]
    }

    result = compare(baseline, candidate)

    assert result["passed"] is False
    failed = [check["name"] for check in result["checks"] if not check["passed"]]
    assert failed == ["16MiB.fresh_process_load_to_consumed_p95_ms"]

    baseline_path = tmp_path / "baseline.json"
    candidate_path = tmp_path / "candidate.json"
    output_path = tmp_path / "comparison.json"
    baseline_path.write_text(json.dumps(baseline), encoding="utf-8")
    candidate_path.write_text(json.dumps(candidate), encoding="utf-8")

    assert main([
        "compare", "--baseline", str(baseline_path), "--candidate", str(candidate_path),
        "--output", str(output_path),
    ]) == 1
    assert "FAIL 16MiB.fresh_process_load_to_consumed_p95_ms: actual=21.0, limit=20.0" in (
        capsys.readouterr().err
    )
    assert json.loads(output_path.read_text())["passed"] is False
