"""Scan scheduling, progress tracking, and live scan compatibility reads."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Dict, Iterable, List, Optional

from PySide6.QtCore import QMutexLocker, Qt, QThread

from ..application.ports.recognition_extension import (
    ModelFailureReason,
    RecognitionKind,
    RecognitionModelFailure,
)
from ..bootstrap.startup_profile import mark
from ..domain.recognition_status import (
    ACTIVE_SCAN_STATUS_CODES,
    RecognitionScanStatus,
    RecognitionScanStatusCode,
)
from ..utils.logging import get_logger

if TYPE_CHECKING:
    from ..people.status import FaceScanMessage
    from ..pets.status import PetScanMessage
    from .workers.face_scan_worker import FaceScanWorker
    from .workers.pet_scan_worker import PetScanWorker
    from .workers.scanner_worker import ScannerWorker

LOGGER = get_logger()


class ScanCoordinatorMixin:
    """Mixin providing scan scheduling and progress for LibraryRuntimeController."""

    def start_session_scan(
        self,
        root: Path,
        *,
        include: Iterable[str],
        exclude: Iterable[str],
        startup: bool = False,
        retry_recognition: bool = False,
    ) -> None:
        """Start a scan through the session-facing runtime controller surface."""

        self.start_scanning(
            root, include, exclude, startup=startup, retry_recognition=retry_recognition
        )

    def start_scanning(
        self,
        root: Path,
        include: Iterable[str],
        exclude: Iterable[str],
        *,
        startup: bool = False,
        retry_recognition: bool = False,
        root_only: bool = False,
    ) -> None:
        """Start a background scan for the given root directory.
        
        All scanned assets are written to the global database at the library root.
        """
        # Scanner and face-recognition workers bring Pillow/NumPy and optional
        # AI runtimes into the process. Import them only when a scan actually
        # starts, never while constructing the first window frame.
        from .workers.scanner_worker import ScannerSignals, ScannerWorker

        signals = ScannerSignals()

        # Check if already scanning the same root (thread-safe)
        _locker = QMutexLocker(self._scan_buffer_lock)
        if self._current_scanner_worker is not None:
            if (
                self._live_scan_root
                and self._paths_equal(self._live_scan_root, root)
                and (root_only or not self._current_scanner_worker.root_only)
            ):
                return
            self._queue_deferred_scan(
                root,
                include,
                exclude,
                startup=startup,
                retry_recognition=retry_recognition,
                root_only=root_only,
            )
            return
        if self._current_face_scanner is not None:
            is_running = getattr(self._current_face_scanner, "isRunning", None)
            if callable(is_running) and is_running():
                self._queue_deferred_scan(
                    root,
                    include,
                    exclude,
                    startup=startup,
                    retry_recognition=retry_recognition,
                    root_only=root_only,
                )
                return
            self._current_face_scanner = None
        if self._current_pet_scanner is not None:
            is_running = getattr(self._current_pet_scanner, "isRunning", None)
            if callable(is_running) and is_running():
                self._queue_deferred_scan(
                    root,
                    include,
                    exclude,
                    startup=startup,
                    retry_recognition=retry_recognition,
                    root_only=root_only,
                )
                return
            self._current_pet_scanner = None

        self._live_scan_root = root
        self._live_scan_buffer.clear()

        # Pass library root to scanner so all assets go to global database
        relocation_roots = getattr(self, "_watch_scan_relocation_roots", {}).pop(root, None)
        watched_albums = frozenset()
        if not root_only and getattr(self, "_background_watch_generation", 0):
            # Include removed scopes whose queued reconciliation still owns the
            # source rows. The tree snapshot can change before this worker runs.
            if root in self._nodes:
                children = self._children.get(root, ())
                watched_albums = frozenset((root, *(node.path for node in children)))
            else:
                watched_albums = frozenset(self._nodes)
            watched_albums = watched_albums.union(self._watch_scan_relocation_roots)
        worker = ScannerWorker(
            root,
            include,
            exclude,
            signals,
            library_root=self._root,
            scan_service=getattr(self, "_scan_service", None),
            root_only=root_only,
            finalize_scan=True,
            reconcile_missing_scope=relocation_roots is not None,
            relocation_roots=relocation_roots or (),
            watched_albums=watched_albums,
        )
        self._current_scanner_worker = worker
        signals.progressUpdated.connect(self.scanProgress)
        signals.batchCommitted.connect(self._on_scan_batch_committed)
        signals.finished.connect(
            lambda emitted_root, rows, scan_worker=worker: self._on_scan_finished(
                scan_worker,
                emitted_root,
                rows,
            )
        )
        signals.error.connect(
            lambda emitted_root, message, scan_worker=worker: self._on_scan_error(
                scan_worker,
                emitted_root,
                message,
            )
        )
        signals.batchFailed.connect(self._on_scan_batch_failed)
        ai_scan_root = self._root
        start_ai_scan_root = (
            ai_scan_root if not startup and ai_scan_root == self._recognition_scans_root else None
        )
        if retry_recognition and start_ai_scan_root is not None:
            self._recognition_blocked_models.clear()
        if "face" not in self._recognition_blocked_models:
            self._on_face_scan_status_changed("")
        if "pet" not in self._recognition_blocked_models:
            self._on_pet_scan_status_changed("")
        # Release lock before starting the worker
        del _locker

        if start_ai_scan_root is not None:
            self._start_ai_scan_workers(start_ai_scan_root)
        if startup:
            mark("startup_metadata_scan.started", root=root)
        self._scan_thread_pool.start(worker)

    def _start_ai_scan_workers(
        self,
        library_root: Path,
        *,
        startup: bool = False,
        kinds: frozenset[RecognitionKind] | None = None,
    ) -> bool:
        """Start face and pet workers for an already-bound scan root."""

        ai_root = Path(library_root)
        requested = kinds if kinds is not None else frozenset({"face", "pet"})
        available = requested - self._recognition_blocked_models.keys()
        started: list[object] = []

        if "face" in available and self._current_face_scanner is None:
            from .workers.face_scan_worker import FaceScanWorker

            face_worker = FaceScanWorker(
                ai_root,
                self,
                people_service=getattr(self, "_people_service", None),
                foreground_activity=getattr(getattr(self, "_library_session", None), "foreground_activity", None),
            )
            set_face_name = getattr(face_worker, "setObjectName", None)
            if callable(set_face_name):
                set_face_name("FaceScanWorker")
            self._connect_recognition_worker(face_worker, "face")
            self._current_face_scanner = face_worker
            self._on_face_scan_status_changed(
                RecognitionScanStatus(RecognitionScanStatusCode.PREPARING)
            )
            started.append(face_worker)

        if "pet" in available and self._current_pet_scanner is None:
            from .workers.pet_scan_worker import PetScanWorker

            pet_worker = PetScanWorker(
                ai_root,
                self,
                pet_service=getattr(self, "_pet_service", None),
                foreground_activity=getattr(getattr(self, "_library_session", None), "foreground_activity", None),
            )
            set_pet_name = getattr(pet_worker, "setObjectName", None)
            if callable(set_pet_name):
                set_pet_name("PetScanWorker")
            self._connect_recognition_worker(pet_worker, "pet")
            self._current_pet_scanner = pet_worker
            self._on_pet_scan_status_changed(
                RecognitionScanStatus(RecognitionScanStatusCode.PREPARING)
            )
            started.append(pet_worker)

        if startup and kinds is None:
            mark("startup_ai_scan.started", root=ai_root)
        all_started = True
        for worker in started:
            try:
                if startup and self._current_scanner_worker is None:
                    worker.finish_input()
                worker.start()
            except Exception as exc:  # noqa: BLE001
                all_started = False
                status = RecognitionScanStatus(RecognitionScanStatusCode.PAUSED, str(exc))
                if self._current_face_scanner is worker:
                    self._current_face_scanner = None
                    self._on_face_scan_status_changed(status)
                if self._current_pet_scanner is worker:
                    self._current_pet_scanner = None
                    self._on_pet_scan_status_changed(status)
                LOGGER.exception(
                    "Failed to start recognition worker %s for %s",
                    type(worker).__name__,
                    ai_root,
                )
        return (
            all_started
            and self._current_face_scanner is not None
            and self._current_pet_scanner is not None
        )

    def _start_pet_backfill_worker(self, library_root: Path) -> None:
        """Drain an upgraded library's Pet backlog after the UI is interactive."""

        root = Path(library_root)
        if (
            root != self._root
            or root != self._recognition_scans_root
            or self._current_pet_scanner is not None
            or "pet" in self._recognition_blocked_models
        ):
            return
        from .workers.pet_scan_worker import PetScanWorker
        worker = PetScanWorker(
            root,
            self,
            pet_service=getattr(self, "_pet_service", None),
        )
        worker.setObjectName("PetBackfillWorker")
        self._connect_recognition_worker(worker, "pet")
        self._current_pet_scanner = worker
        self._on_pet_scan_status_changed(
            RecognitionScanStatus(RecognitionScanStatusCode.PREPARING)
        )
        worker.finish_input()
        worker.start(QThread.Priority.LowestPriority)

    def _connect_recognition_worker(self, worker: QThread, kind: RecognitionKind) -> None:
        worker._recognition_generation_token = self._recognition_generation
        worker._recognition_model_revision = self._recognition_model_revision
        worker.statusChanged.connect(
            lambda message: self._on_recognition_worker_status(worker, kind, message)
        )
        model_unavailable = getattr(worker, "modelUnavailable", None)
        if model_unavailable is not None:
            model_unavailable.connect(
                lambda reason: self._on_recognition_model_failure(worker, kind, reason),
                Qt.ConnectionType.QueuedConnection,
            )
        on_finished = self._on_face_scan_finished if kind == "face" else self._on_pet_scan_finished
        worker.finished.connect(lambda: on_finished(worker))

    def stop_scanning(self, *, wait: bool = False, timeout_ms: int = 2000) -> None:
        """Cancel the currently running scan, if any."""
        _locker = QMutexLocker(self._scan_buffer_lock)
        scanner_worker = self._current_scanner_worker
        face_scanner = self._current_face_scanner
        pet_scanner = self._current_pet_scanner
        self._recognition_generation = int(
            getattr(self, "_recognition_generation", 0)
        ) + 1
        self._recognition_blocked_models.clear()
        if self._current_scanner_worker:
            worker = self._current_scanner_worker
            worker.cancel()
            cancelled_workers = getattr(self, "_cancelled_scanner_workers", None)
            if cancelled_workers is not None:
                cancelled_workers.add(id(worker))
            self._current_scanner_worker = None
            # We don't clear the buffer immediately on stop, as the UI might still need it
            # until a new scan starts or the app closes. Setting root to None invalidates it contextually.
            self._live_scan_root = None
        deferred_queue = getattr(self, "_deferred_scan_queue", None)
        if deferred_queue is not None:
            deferred_queue.clear()
        if self._current_face_scanner is not None:
            self._current_face_scanner.cancel()
            self._retiring_recognition_workers.add(self._current_face_scanner)
            self._current_face_scanner = None
        if self._current_pet_scanner is not None:
            self._current_pet_scanner.cancel()
            self._retiring_recognition_workers.add(self._current_pet_scanner)
            self._current_pet_scanner = None
        del _locker

        # Retired workers cannot publish completion, so end their visible state here.
        for status, set_status in (
            (self._face_scan_status_message, self._on_face_scan_status_changed),
            (self._pet_scan_status_message, self._on_pet_scan_status_changed),
        ):
            if isinstance(status, RecognitionScanStatus) and status.code in ACTIVE_SCAN_STATUS_CODES:
                set_status(RecognitionScanStatus(
                    RecognitionScanStatusCode.PAUSED, "Recognition scan cancelled."
                ))

        if wait:
            self._wait_for_scan_workers(
                scanner_worker=scanner_worker,
                face_scanner=face_scanner,
                pet_scanner=pet_scanner,
                timeout_ms=timeout_ms,
            )
            self._retiring_recognition_workers.discard(face_scanner)
            self._retiring_recognition_workers.discard(pet_scanner)
            for worker in tuple(self._retiring_recognition_workers):
                try:
                    worker.wait(timeout_ms)
                except RuntimeError:
                    LOGGER.debug("Retiring recognition worker wait failed", exc_info=True)

    def _wait_for_scan_workers(
        self,
        *,
        scanner_worker: ScannerWorker | None,
        face_scanner: FaceScanWorker | None,
        pet_scanner: PetScanWorker | None,
        timeout_ms: int,
    ) -> None:
        """Best-effort bounded wait for cancelled scan workers during teardown."""

        if face_scanner is not None:
            wait = getattr(face_scanner, "wait", None)
            if callable(wait):
                try:
                    wait(timeout_ms)
                except RuntimeError:
                    LOGGER.debug("Face scanner wait failed during teardown", exc_info=True)
            is_running = getattr(face_scanner, "isRunning", None)
            if callable(is_running):
                try:
                    if is_running():
                        LOGGER.warning(
                            "Face scan worker did not exit within %d ms after cancel(); "
                            "detaching without terminate() to avoid DB corruption.",
                            timeout_ms,
                        )
                except RuntimeError:
                    LOGGER.debug(
                        "Face scanner state check failed during teardown",
                        exc_info=True,
                    )

        if pet_scanner is not None:
            wait = getattr(pet_scanner, "wait", None)
            if callable(wait):
                try:
                    wait(timeout_ms)
                except RuntimeError:
                    LOGGER.debug("Pet scanner wait failed during teardown", exc_info=True)
            is_running = getattr(pet_scanner, "isRunning", None)
            if callable(is_running):
                try:
                    if is_running():
                        LOGGER.warning(
                            "Pet scan worker did not exit within %d ms after cancel(); "
                            "detaching without terminate() to avoid DB corruption.",
                            timeout_ms,
                        )
                except RuntimeError:
                    LOGGER.debug(
                        "Pet scanner state check failed during teardown",
                        exc_info=True,
                    )

        if scanner_worker is None:
            return
        wait_for_done = getattr(self._scan_thread_pool, "waitForDone", None)
        if not callable(wait_for_done):
            return
        try:
            completed = wait_for_done(timeout_ms)
        except RuntimeError:
            LOGGER.debug("Scanner thread-pool wait failed during teardown", exc_info=True)
            return
        if completed is False:
            LOGGER.warning(
                "Scanner thread pool did not quiesce within %d ms after cancel(); "
                "continuing teardown.",
                timeout_ms,
            )

    def is_scanning_path(self, path: Path) -> bool:
        """Return True if the given path is covered by the active scan."""
        _locker = QMutexLocker(self._scan_buffer_lock)
        if not self._live_scan_root:
            return False

        try:
            target = path.resolve()
            scan_root = self._live_scan_root.resolve()
            if target == scan_root:
                return True
            # Check if target is a subdirectory of scan_root
            return scan_root in target.parents
        except (OSError, ValueError):
            return False

    def get_live_scan_results(self, relative_to: Optional[Path] = None) -> List[Dict]:
        """Return a best-effort snapshot of live scan results.

        Args:
            relative_to: If provided, only returns items that are descendants of
                this path.

        Notes:
            The scan coordinator no longer treats the in-memory list as the
            authoritative browsing cache. When available, results are now read
            back from the on-disk database snapshot. The old in-memory list is
            only used as a compatibility fallback for tests or callers that
            manually inject rows.
        """
        locker = QMutexLocker(self._scan_buffer_lock)
        scan_root = self._live_scan_root
        buffer_snapshot = list(self._live_scan_buffer)
        library_root = self._root
        # Release the lock before performing any potentially slow I/O.
        del locker

        if scan_root is None:
            return []

        if buffer_snapshot:
            return self._remap_live_rows(buffer_snapshot, scan_root, relative_to)

        if library_root is None:
            return []

        base_root = scan_root if relative_to is None else relative_to
        query_root = self._resolve_live_query_root(scan_root, base_root)
        if query_root is None:
            return []

        db_rows = self._read_live_rows_from_query_service(query_root, library_root)
        if not db_rows:
            return []
        return self._rewrite_rows_relative_to(db_rows, query_root, base_root)

    def _resolve_live_query_root(
        self,
        scan_root: Path,
        relative_to: Optional[Path],
    ) -> Optional[Path]:
        if relative_to is None:
            return scan_root
        try:
            rel_root_res = relative_to.resolve()
            scan_root_res = scan_root.resolve()
        except OSError:
            return None

        if scan_root_res == rel_root_res:
            return scan_root
        if rel_root_res in scan_root_res.parents:
            return scan_root
        if scan_root_res in rel_root_res.parents:
            return relative_to
        return None

    def _read_live_rows_from_query_service(
        self,
        query_root: Path,
        library_root: Path,
    ) -> List[Dict]:
        try:
            query_service = getattr(self, "asset_query_service", None)
            if query_service is None:
                return []
            rows = query_service.read_library_relative_asset_rows(
                query_root,
                sort_by_date=True,
                filter_hidden=True,
            )
            return [dict(row) for row in rows]
        except Exception:
            LOGGER.debug("Failed to read live scan rows from query service", exc_info=True)
            return []

    def _rewrite_rows_relative_to(
        self,
        rows: List[Dict],
        query_root: Path,
        relative_to: Optional[Path],
    ) -> List[Dict]:
        if self._root is None:
            return []
        target_root = relative_to or query_root
        rewritten: List[Dict] = []
        for row in rows:
            rel_value = row.get("rel")
            if not isinstance(rel_value, str) or not rel_value:
                continue
            try:
                abs_path = (self._root / rel_value).resolve()
                rel_path = abs_path.relative_to(target_root.resolve()).as_posix()
            except (OSError, ValueError):
                continue
            updated = dict(row)
            updated["rel"] = rel_path
            rewritten.append(updated)
        return rewritten

    def _remap_live_rows(
        self,
        rows: List[Dict],
        scan_root: Path,
        relative_to: Optional[Path],
    ) -> List[Dict]:
        if relative_to is None:
            return list(rows)

        try:
            scan_root_res = scan_root.resolve()
            rel_root_res = relative_to.resolve()
        except OSError:
            return []

        if scan_root_res == rel_root_res:
            return list(rows)

        filtered: List[Dict] = []
        if rel_root_res in scan_root_res.parents:
            prefix = scan_root_res.relative_to(rel_root_res).as_posix()
            for item in rows:
                item_rel = item.get("rel")
                if not isinstance(item_rel, str) or not item_rel:
                    continue
                new_item = item.copy()
                new_item["rel"] = f"{prefix}/{item_rel}"
                filtered.append(new_item)
            return filtered

        if scan_root_res in rel_root_res.parents:
            prefix = rel_root_res.relative_to(scan_root_res).as_posix()
            prefix_slash = f"{prefix}/"
            for item in rows:
                item_rel = item.get("rel")
                if not isinstance(item_rel, str):
                    continue
                if item_rel == prefix or item_rel.startswith(prefix_slash):
                    new_item = item.copy()
                    new_item["rel"] = item_rel[len(prefix_slash):] if item_rel != prefix else ""
                    if new_item["rel"]:
                        filtered.append(new_item)
            return filtered

        return []

    def _on_scan_batch_committed(self, batch: object) -> None:
        """Handle explicit ready-only scan batches after persistence."""

        rows = getattr(batch, "rows", None)
        if rows:
            self.invalidate_geotagged_assets_cache()
            if self._current_face_scanner is not None:
                self._current_face_scanner.enqueue_rows(rows)
            if self._current_pet_scanner is not None:
                self._current_pet_scanner.enqueue_rows(rows)
        self.scanBatchCommitted.emit(batch)

    def _on_scan_chunk(self, _root: Path, rows: List[dict]) -> None:
        """Compatibility hook for callers that still relay raw scan chunks."""

        if not rows:
            return
        self.invalidate_geotagged_assets_cache()
        if self._current_face_scanner is not None:
            self._current_face_scanner.enqueue_rows(rows)
        if self._current_pet_scanner is not None:
            self._current_pet_scanner.enqueue_rows(rows)

    def _on_scan_finished(
        self,
        worker: ScannerWorker,
        root: Path,
        _rows: List[dict],
    ) -> None:
        # Clear the worker reference before downstream listeners query scan state.
        locker = QMutexLocker(self._scan_buffer_lock)
        if self._current_scanner_worker is not worker:
            cancelled_workers = getattr(self, "_cancelled_scanner_workers", set())
            if getattr(worker, "cancelled", False) and id(worker) in cancelled_workers:
                cancelled_workers.discard(id(worker))
                del locker
                self.invalidate_geotagged_assets_cache()
                self.scanFinished.emit(root, False)
                return
            return
        self._current_scanner_worker = None
        face_scanner = self._current_face_scanner
        pet_scanner = self._current_pet_scanner
        self._live_scan_root = None
        del locker
        self.invalidate_geotagged_assets_cache()

        if face_scanner is not None:
            face_scanner.finish_input()
        if pet_scanner is not None:
            pet_scanner.finish_input()

        if worker.cancelled:
            self.scanFinished.emit(root, False)
            self._start_next_deferred_scan()
            return
        if worker.failed:
            self.scanFinished.emit(root, False)
            self._start_next_deferred_scan()
            return
        if getattr(worker, "reconciliation_deferred", False):
            self._watch_scan_relocation_roots.setdefault(root, worker.relocation_roots or ())
            self._watch_service.refresh()
            self.scanFinished.emit(root, False)
            self._start_next_deferred_scan()
            return

        # A startup metadata scan only prepares the Gallery index.  People and
        # Pets are feature-scoped services and their model workers are started
        # by ``activate_recognition_services`` on first use.  Starting them here
        # used to add model pressure immediately after startup completion and
        # made a quick window close race QThread destruction.

        self.scanFinished.emit(root, True)
        self._start_next_deferred_scan()

    def _on_scan_error(self, worker: ScannerWorker, root: Path, message: str) -> None:
        locker = QMutexLocker(self._scan_buffer_lock)
        if self._current_scanner_worker is not worker:
            return
        self._current_scanner_worker = None
        face_scanner = self._current_face_scanner
        pet_scanner = self._current_pet_scanner
        self._live_scan_root = None
        del locker
        if face_scanner is not None:
            face_scanner.finish_input()
        if pet_scanner is not None:
            pet_scanner.finish_input()
        self.errorRaised.emit(message)
        self.scanFinished.emit(root, False)
        self._start_next_deferred_scan()

    def _on_scan_batch_failed(self, root: Path, count: int) -> None:
        """Propagate partial failure notifications to the UI."""
        self.scanBatchFailed.emit(root, count)

    def _paths_equal(self, p1: Path, p2: Path) -> bool:
        try:
            return p1.resolve() == p2.resolve()
        except OSError:
            return p1 == p2

    def _queue_deferred_scan(
        self,
        root: Path,
        include: Iterable[str],
        exclude: Iterable[str],
        *,
        startup: bool = False,
        retry_recognition: bool = False,
        root_only: bool = False,
    ) -> None:
        queue = getattr(self, "_deferred_scan_queue", None)
        if queue is None:
            queue = []
            setattr(self, "_deferred_scan_queue", queue)
        for index, (queued_root, queued_include, queued_exclude, _, queued_retry, queued_root_only) in enumerate(queue):
            if root_only != queued_root_only or not self._paths_equal(queued_root, root):
                continue
            if retry_recognition and not startup and not queued_retry:
                queue[index] = (
                    queued_root, queued_include, queued_exclude, False, True, root_only
                )
            return
        queue.append((Path(root), list(include), list(exclude), startup, retry_recognition, root_only))

    def _start_next_deferred_scan(self) -> None:
        queue = getattr(self, "_deferred_scan_queue", None)
        if not queue:
            return
        if getattr(self, "_current_scanner_worker", None) is not None:
            return
        face_scanner = getattr(self, "_current_face_scanner", None)
        if face_scanner is not None:
            is_running = getattr(face_scanner, "isRunning", None)
            if not callable(is_running) or is_running():
                return
            self._current_face_scanner = None
        pet_scanner = getattr(self, "_current_pet_scanner", None)
        if pet_scanner is not None:
            is_running = getattr(pet_scanner, "isRunning", None)
            if not callable(is_running) or is_running():
                return
            self._current_pet_scanner = None
        root, include, exclude, startup, retry_recognition, root_only = queue.pop(0)
        self.start_scanning(
            root,
            include,
            exclude,
            startup=startup,
            retry_recognition=retry_recognition,
            root_only=root_only,
        )

    def _on_face_scan_status_changed(self, message: FaceScanMessage | None) -> None:
        self._face_scan_status_message = message or None
        self.faceScanStatusChanged.emit(message)

    def _on_face_scan_finished(self, worker: FaceScanWorker | None = None) -> None:
        if worker is not None:
            self._retiring_recognition_workers.discard(worker)
        if worker is None or self._current_face_scanner is worker:
            status = self._face_scan_status_message
            if (
                isinstance(status, RecognitionScanStatus)
                and status.code in ACTIVE_SCAN_STATUS_CODES
            ):
                self._on_face_scan_status_changed(
                    RecognitionScanStatus(
                        RecognitionScanStatusCode.PAUSED,
                        "Recognition worker exited before reporting completion.",
                    )
                )
            self._current_face_scanner = None
            self._resume_recognition_model_workers()
            self._start_next_deferred_scan()

    def _on_pet_scan_status_changed(self, message: PetScanMessage) -> None:
        self._pet_scan_status_message = message or None
        self.petScanStatusChanged.emit(message)

    def _on_pet_scan_finished(self, worker: PetScanWorker | None = None) -> None:
        if worker is not None:
            self._retiring_recognition_workers.discard(worker)
        if worker is None or self._current_pet_scanner is worker:
            status = self._pet_scan_status_message
            if (
                isinstance(status, RecognitionScanStatus)
                and status.code in ACTIVE_SCAN_STATUS_CODES
            ):
                self._on_pet_scan_status_changed(
                    RecognitionScanStatus(
                        RecognitionScanStatusCode.PAUSED,
                        "Recognition worker exited before reporting completion.",
                    )
                )
            self._current_pet_scanner = None
            self._resume_recognition_model_workers()
            self._start_next_deferred_scan()

    def _on_recognition_worker_status(
        self,
        worker: QThread,
        kind: str,
        message: FaceScanMessage | None,
    ) -> None:
        if int(getattr(worker, "_recognition_generation_token", -1)) != int(
            getattr(self, "_recognition_generation", 0)
        ):
            return
        current = self._current_face_scanner if kind == "face" else self._current_pet_scanner
        if worker is not current:
            return
        if (
            isinstance(message, RecognitionScanStatus)
            and message.code == RecognitionScanStatusCode.MODELS_REQUIRED
            and worker._recognition_model_revision < self._recognition_model_revision
        ):
            return
        if kind == "face":
            self._on_face_scan_status_changed(message)
        else:
            self._on_pet_scan_status_changed(message)


    def _on_recognition_model_failure(
        self, worker: QThread, kind: RecognitionKind, reason: ModelFailureReason
    ) -> None:
        root = self._root
        current = self._current_face_scanner if kind == "face" else self._current_pet_scanner
        if (
            root is None
            or root != self._recognition_scans_root
            or worker is not current
            or worker._recognition_generation_token != self._recognition_generation
        ):
            return
        revision = worker._recognition_model_revision
        # An install cannot repair an explicit override. Let future scans retry it.
        if reason != "invalid_override":
            self._recognition_blocked_models[kind] = revision
        if reason == "invalid_override" or revision == self._recognition_model_revision:
            self.recognitionModelUnavailable.emit(
                RecognitionModelFailure(root, self._recognition_generation, kind, reason)
            )

    def _resume_recognition_model_workers(self) -> None:
        if self._root is None or self._root != self._recognition_scans_root:
            return
        stopped = {
            "face": self._current_face_scanner is None,
            "pet": self._current_pet_scanner is None,
        }
        ready = frozenset(
            kind for kind, revision in self._recognition_blocked_models.items()
            if stopped[kind] and revision < self._recognition_model_revision
        )
        if not ready:
            return
        for kind in ready:
            del self._recognition_blocked_models[kind]
            if kind == "face":
                self._on_face_scan_status_changed("")
            else:
                self._on_pet_scan_status_changed("")
        self._start_ai_scan_workers(self._root, startup=True, kinds=ready)
