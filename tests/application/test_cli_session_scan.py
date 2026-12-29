from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from iPhoto import cli
from iPhoto.application.use_cases.scan_library import ScanLibraryResult
from iPhoto.bootstrap.library_scan_service import AlbumReport


class _FakeScans:
    def __init__(self) -> None:
        self.scanned: list[tuple[Path, bool]] = []
        self.finalized: list[tuple[Path, list[dict]]] = []
        self.reported: list[Path] = []
        self.result = ScanLibraryResult(rows=[{"rel": "a.jpg"}])

    def scan_album(self, root: Path, *, persist_chunks: bool):
        self.scanned.append((root, persist_chunks))
        return self.result

    def finalize_scan(self, root: Path, rows: list[dict]) -> None:
        self.finalized.append((root, rows))

    def report_album(self, root: Path) -> AlbumReport:
        self.reported.append(root)
        return AlbumReport(title="Library", asset_count=2, live_pair_count=1)


class _FakeLifecycle:
    def __init__(self) -> None:
        self.reconciled: list[tuple[Path, list[dict]]] = []

    def reconcile_missing_scan_rows(self, root: Path, rows: list[dict]) -> int:
        self.reconciled.append((root, rows))
        return 0


class _FakeSession:
    def __init__(self) -> None:
        self.scans = _FakeScans()
        self.asset_lifecycle = _FakeLifecycle()
        self.shutdown_called = False

    def shutdown(self) -> None:
        self.shutdown_called = True


def test_cli_scan_uses_headless_session(monkeypatch, tmp_path: Path) -> None:
    session = _FakeSession()
    monkeypatch.setattr(
        cli,
        "create_headless_library_session",
        lambda root: session,
    )

    result = CliRunner().invoke(cli.app, ["scan", str(tmp_path)])

    assert result.exit_code == 0
    assert "Indexed 1 assets" in result.output
    assert session.scans.scanned == [(tmp_path, False)]
    assert session.scans.finalized == [(tmp_path, [{"rel": "a.jpg"}])]
    assert session.asset_lifecycle.reconciled == [(tmp_path, [{"rel": "a.jpg"}])]
    assert session.shutdown_called is True
    assert not hasattr(cli, "app_facade")
    assert not hasattr(cli, "get_global_repository")


def test_cli_scan_does_not_finalize_cancelled_results(monkeypatch, tmp_path: Path) -> None:
    session = _FakeSession()
    monkeypatch.setattr(cli, "create_headless_library_session", lambda root: session)
    session.scans.result = ScanLibraryResult(rows=[], cancelled=True)
    result = CliRunner().invoke(cli.app, ["scan", str(tmp_path)])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert not session.scans.finalized and not session.asset_lifecycle.reconciled
    assert session.shutdown_called


def test_cli_report_uses_headless_session(monkeypatch, tmp_path: Path) -> None:
    session = _FakeSession()
    monkeypatch.setattr(
        cli,
        "create_headless_library_session",
        lambda root: session,
    )

    result = CliRunner().invoke(cli.app, ["report", str(tmp_path)])

    assert result.exit_code == 0
    assert "Album: Library" in result.output
    assert "Assets: 2" in result.output
    assert "Live pairs: 1" in result.output
    assert session.scans.reported == [tmp_path]
    assert session.shutdown_called is True
