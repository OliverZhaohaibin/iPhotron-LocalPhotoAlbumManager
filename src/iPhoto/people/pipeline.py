"""Face detection and clustering helpers for the People feature."""

from __future__ import annotations

import builtins
import hashlib
import logging
import sys
import typing
import uuid
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Callable, Sequence

import numpy as np

from iPhoto.recognition.onnx_runtime import (
    RecognitionModelError,
    RecognitionOnnxRuntime,
    RecognitionRuntimeUnavailableError,
    is_resource_exhaustion,
)
from iPhoto.recognition.promotion import (
    PROMOTION_CONFIRMED,
    PROMOTION_LEGACY_VISIBLE,
)
from iPhoto.utils.pathutils import resolve_library_asset_path

from .errors import FaceModelUnavailableError, FaceRuntimeUnavailableError
from .image_utils import (
    PeopleImageLoadError,
    load_image_rgb,
    pil_image_to_bgr,
    save_face_thumbnail,
)
from .model_paths import BUFFALO_S_FILES, face_pack_available
from .repository import (
    FaceRecord,
    FaceStateRepository,
    PersonProfile,
    PersonRecord,
    compute_cluster_center,
    normalize_vector,
)
from .repository_utils import profile_state_for_sample_count

_LOGGER = logging.getLogger(__name__)
_REQUIRED_FACE_MODULES = ("detection", "recognition")
FACE_CANDIDATE_QUALITY_VERSION = "confidence-geometry-v1"
DEFAULT_FACE_DETECTOR_MIN_CONFIDENCE = 0.60
DEFAULT_FACE_SMALL_TARGET_MIN_CONFIDENCE = 0.75
DEFAULT_FACE_TINY_AREA_RATIO = 0.0005
DEFAULT_FACE_SMALL_AREA_RATIO = 0.005
DEFAULT_FACE_RELATIVE_AREA_RATIO = 0.15


def load_face_runtime() -> tuple[type, type, type]:
    """Import optional Face runtime classes without loading models or sessions."""
    try:
        _install_runtime_typing_compat()
        _install_insightface_mask_renderer_stubs()
        from insightface.app.face_analysis import FaceAnalysis
        from insightface.model_zoo.arcface_onnx import ArcFaceONNX
        from insightface.model_zoo.retinaface import RetinaFace
    except (ImportError, OSError) as exc:
        raise FaceRuntimeUnavailableError(
            "Face scanning unavailable: install the optional AI dependencies and rescan."
        ) from exc
    return FaceAnalysis, ArcFaceONNX, RetinaFace


@dataclass(frozen=True)
class DetectedAssetFaces:
    asset_id: str
    asset_rel: str
    faces: list[FaceRecord]
    error: str | None = None


@dataclass(frozen=True)
class FaceScanMetrics:
    face_candidates_total: int = 0
    face_rejected_confidence: int = 0
    face_rejected_size: int = 0
    face_rejected_tiny_area: int = 0
    face_rejected_relative_area: int = 0
    face_accepted: int = 0
    face_cluster_noise: int = 0
    person_candidates: int = 0
    person_promotions: int = 0


class FaceClusterPipeline:
    def __init__(
        self,
        *,
        model_root: Path,
        model_pack: str = "buffalo_s",
        distance_threshold: float = 0.6,
        min_samples: int = 2,
        min_face_size: int = 40,
        detector_min_confidence: float = DEFAULT_FACE_DETECTOR_MIN_CONFIDENCE,
        small_target_min_confidence: float = DEFAULT_FACE_SMALL_TARGET_MIN_CONFIDENCE,
        tiny_area_ratio: float = DEFAULT_FACE_TINY_AREA_RATIO,
        small_area_ratio: float = DEFAULT_FACE_SMALL_AREA_RATIO,
        relative_area_ratio: float = DEFAULT_FACE_RELATIVE_AREA_RATIO,
    ) -> None:
        self._model_root = Path(model_root)
        self._model_pack = model_pack
        self._distance_threshold = float(distance_threshold)
        self._min_samples = int(min_samples)
        self._min_face_size = int(min_face_size)
        self._detector_min_confidence = float(detector_min_confidence)
        self._small_target_min_confidence = float(small_target_min_confidence)
        self._tiny_area_ratio = float(tiny_area_ratio)
        self._small_area_ratio = float(small_area_ratio)
        self._relative_area_ratio = float(relative_area_ratio)
        self._analysis_app = None
        self._last_scan_metrics = FaceScanMetrics()
        self._runtime = RecognitionOnnxRuntime()

    def close(self) -> None:
        self._analysis_app = None
        self._runtime.close()

    @property
    def distance_threshold(self) -> float:
        return self._distance_threshold

    @property
    def min_samples(self) -> int:
        return self._min_samples

    @property
    def candidate_quality_version(self) -> str:
        return FACE_CANDIDATE_QUALITY_VERSION

    @property
    def last_scan_metrics(self) -> FaceScanMetrics:
        return self._last_scan_metrics

    def detect_faces_for_rows(
        self,
        rows: list[dict],
        *,
        library_root: Path,
        thumbnail_dir: Path,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> list[DetectedAssetFaces]:
        if not rows:
            return []

        face_app = self._ensure_face_analysis()
        cancellation_requested = is_cancelled or (lambda: False)
        results: list[DetectedAssetFaces] = []
        face_candidates_total = 0
        face_rejected_confidence = 0
        face_rejected_size = 0
        face_rejected_tiny_area = 0
        face_rejected_relative_area = 0
        face_accepted = 0
        for row in rows:
            if cancellation_requested():
                break
            asset_id = str(row.get("id") or "")
            asset_rel = Path(str(row.get("rel") or "")).as_posix()
            try:
                image_path = resolve_library_asset_path(library_root, asset_rel)
                image = load_image_rgb(image_path)
                image_bgr = pil_image_to_bgr(image)
                detected_faces = face_app.get(image_bgr)
            except RecognitionRuntimeUnavailableError as exc:
                raise FaceRuntimeUnavailableError(str(exc)) from exc
            except RecognitionModelError as exc:
                raise FaceModelUnavailableError(str(exc), "incomplete") from exc
            except (FaceRuntimeUnavailableError, FaceModelUnavailableError):
                raise
            except PeopleImageLoadError as exc:
                if cancellation_requested():
                    break
                reason = str(exc).strip() or exc.__class__.__name__
                _LOGGER.warning(
                    "Skipping face detection for unreadable image %s: %s",
                    image_path,
                    reason,
                )
                results.append(
                    DetectedAssetFaces(
                        asset_id=asset_id,
                        asset_rel=asset_rel,
                        faces=[],
                        error=reason,
                    )
                )
                continue
            except Exception as exc:
                if is_resource_exhaustion(exc):
                    raise FaceRuntimeUnavailableError(str(exc) or type(exc).__name__) from exc
                if cancellation_requested():
                    break
                _LOGGER.exception("Face detection failed for %s", asset_rel)
                results.append(
                    DetectedAssetFaces(
                        asset_id=asset_id,
                        asset_rel=asset_rel,
                        faces=[],
                        error=str(exc),
                    )
                )
                continue

            if cancellation_requested():
                break

            image_width, image_height = image.size
            faces: list[FaceRecord] = []
            basic_candidates: list[tuple[object, tuple[int, int, int, int], float, float]] = []
            for detected in detected_faces:
                face_candidates_total += 1
                bbox = _normalize_bbox(
                    detected.bbox,
                    image_width=image_width,
                    image_height=image_height,
                )
                confidence = float(getattr(detected, "det_score", 0.0))
                if confidence < self._detector_min_confidence:
                    face_rejected_confidence += 1
                    continue
                if bbox[2] < self._min_face_size or bbox[3] < self._min_face_size:
                    face_rejected_size += 1
                    continue
                area_ratio = (bbox[2] * bbox[3]) / max(1, image_width * image_height)
                if area_ratio < self._tiny_area_ratio:
                    face_rejected_tiny_area += 1
                    continue
                basic_candidates.append((detected, bbox, confidence, area_ratio))

            largest_area = max(
                (bbox[2] * bbox[3] for _detected, bbox, _confidence, _ratio in basic_candidates),
                default=0,
            )
            for detected, bbox, confidence, area_ratio in basic_candidates:
                relative_area = (bbox[2] * bbox[3]) / max(1, largest_area)
                if (
                    confidence < self._small_target_min_confidence
                    and (
                        area_ratio < self._small_area_ratio
                        or relative_area < self._relative_area_ratio
                    )
                ):
                    face_rejected_relative_area += 1
                    continue

                embedding = _extract_embedding(detected)
                if embedding is None:
                    continue

                face_id = uuid.uuid4().hex
                thumbnail_path = thumbnail_dir / f"{face_id}.png"
                save_face_thumbnail(image, bbox, thumbnail_path)
                faces.append(
                    FaceRecord(
                        face_id=face_id,
                        face_key=build_face_key(
                            asset_id=asset_id,
                            bbox=bbox,
                            image_width=image_width,
                            image_height=image_height,
                        ),
                        asset_id=asset_id,
                        asset_rel=asset_rel,
                        box_x=bbox[0],
                        box_y=bbox[1],
                        box_w=bbox[2],
                        box_h=bbox[3],
                        confidence=confidence,
                        embedding=embedding,
                        embedding_dim=int(embedding.shape[0]),
                        thumbnail_path=thumbnail_path.relative_to(thumbnail_dir.parent).as_posix(),
                        person_id=None,
                        detected_at=_utc_now_iso(),
                        image_width=image_width,
                        image_height=image_height,
                    )
                )
                face_accepted += 1

            results.append(
                DetectedAssetFaces(
                    asset_id=asset_id,
                    asset_rel=asset_rel,
                    faces=faces,
                )
            )
        self._last_scan_metrics = FaceScanMetrics(
            face_candidates_total=face_candidates_total,
            face_rejected_confidence=face_rejected_confidence,
            face_rejected_size=face_rejected_size,
            face_rejected_tiny_area=face_rejected_tiny_area,
            face_rejected_relative_area=face_rejected_relative_area,
            face_accepted=face_accepted,
        )
        return results

    def _ensure_face_analysis(self):
        if self._analysis_app is not None:
            return self._analysis_app

        FaceAnalysis, ArcFaceONNX, RetinaFace = load_face_runtime()

        model_dir = self._model_root.resolve()
        pack_dir = model_dir / self._model_pack
        if not face_pack_available(model_dir, self._model_pack):
            raise FaceModelUnavailableError(
                f"Face scanning unavailable: model pack '{pack_dir}' is missing or incomplete. "
                "Install the People & Pets extension.",
                "incomplete" if pack_dir.is_dir() else "missing",
            )

        model_paths = (
            [pack_dir / name for name in BUFFALO_S_FILES]
            if self._model_pack == "buffalo_s"
            else sorted(pack_dir.glob("*.onnx"))
        )
        try:
            _patch_insightface_alignment_estimate()
            models = {}
            for path in model_paths:
                try:
                    session = self._runtime.create_session(path)
                    inputs, outputs = session.get_inputs(), session.get_outputs()
                    # Keep InsightFace's existing router semantics for the two
                    # required tasks, injecting our independently owned sessions.
                    if len(outputs) >= 5:
                        model = RetinaFace(model_file=str(path), session=session)
                    elif (
                        len(inputs) == 1 and len(inputs[0].shape) == 4
                        and isinstance(inputs[0].shape[2], int)
                        and inputs[0].shape[2] == inputs[0].shape[3]
                        # InsightFace reserves 192x192 inputs for landmark models.
                        and inputs[0].shape[2] != 192
                        and inputs[0].shape[2] >= 112 and inputs[0].shape[2] % 16 == 0
                    ):
                        model = ArcFaceONNX(model_file=str(path), session=session)
                    else:
                        continue
                except (RecognitionModelError, OSError) as exc:
                    raise FaceModelUnavailableError(
                        f"Face scanning unavailable: model file '{path}' is damaged or unreadable.",
                        "incomplete",
                    ) from exc
                if model is not None and model.taskname in _REQUIRED_FACE_MODULES:
                    models.setdefault(model.taskname, model)

            if not set(_REQUIRED_FACE_MODULES).issubset(models):
                raise FaceModelUnavailableError(
                    f"Face scanning unavailable: model pack '{pack_dir}' is incomplete.",
                    "incomplete",
                )

            # The upstream constructor can download a pack. Attach local sessions
            # directly and reuse its preparation and inference methods.
            app = FaceAnalysis.__new__(FaceAnalysis)
            app.model_dir = str(pack_dir)
            app.models = models
            app.det_model = models["detection"]
            app.prepare(
                # Negative ctx_id makes InsightFace recreate CPU sessions and
                # discard provider policy. The injected runtime already chose.
                ctx_id=0, det_size=(640, 640)
            )
        except FaceModelUnavailableError:
            raise
        except Exception as exc:
            if not face_pack_available(model_dir, self._model_pack):
                raise FaceModelUnavailableError(
                    f"Face scanning unavailable: model files in '{pack_dir}' disappeared.",
                    "incomplete",
                ) from exc
            raise FaceRuntimeUnavailableError(
                f"Face scanning unavailable: failed to initialize InsightFace models "
                f"from '{pack_dir}' ({exc})."
            ) from exc
        self._analysis_app = app
        return app


def build_face_key(
    *,
    asset_id: str,
    bbox: tuple[int, int, int, int],
    image_width: int,
    image_height: int,
    quantization: int = 8,
) -> str:
    x, y, width, height = bbox
    center_x = x + width / 2.0
    center_y = y + height / 2.0
    quantized = (
        _quantize_value(center_x, quantization),
        _quantize_value(center_y, quantization),
        _quantize_value(width, quantization),
        _quantize_value(height, quantization),
    )
    payload = (
        f"{asset_id}|{image_width}x{image_height}|"
        f"{quantized[0]}|{quantized[1]}|{quantized[2]}|{quantized[3]}"
    )
    return hashlib.sha1(payload.encode("utf-8"), usedforsecurity=False).hexdigest()


def cluster_face_records(
    faces: list[FaceRecord],
    *,
    distance_threshold: float = 0.6,
    min_samples: int = 2,
) -> tuple[list[FaceRecord], list[PersonRecord]]:
    if not faces:
        return [], []

    embeddings = np.stack([face.embedding for face in faces], axis=0).astype(np.float32)
    labels = run_dbscan(
        embeddings,
        eps=distance_threshold,
        min_samples=min_samples,
    )

    updated_faces = list(faces)
    grouped_indices: dict[str, list[int]] = defaultdict(list)
    for index, label in enumerate(labels.tolist()):
        if label == -1:
            updated_faces[index] = replace(updated_faces[index], person_id=None)
        else:
            grouped_indices[f"cluster-{label}"].append(index)

    persons: list[PersonRecord] = []
    for indices in grouped_indices.values():
        members = [faces[index] for index in indices]
        key_face = max(members, key=_key_face_sort_key)
        person_id = uuid.uuid4().hex
        center_embedding = compute_cluster_center(
            np.stack([member.embedding for member in members], axis=0)
        )
        timestamp = _utc_now_iso()
        evidence_asset_count = len({member.asset_id for member in members if member.asset_id})
        persons.append(
            PersonRecord(
                person_id=person_id,
                name=None,
                key_face_id=key_face.face_id,
                face_count=len(members),
                center_embedding=center_embedding,
                created_at=timestamp,
                updated_at=timestamp,
                sample_count=len(members),
                profile_state=profile_state_for_sample_count(evidence_asset_count),
                evidence_asset_count=evidence_asset_count,
            )
        )
        for index in indices:
            updated_faces[index] = replace(updated_faces[index], person_id=person_id)
    persons.sort(key=lambda person: (-person.face_count, person.created_at))
    return updated_faces, persons


def build_person_records_from_faces(
    faces: Sequence[FaceRecord],
    *,
    names_by_person_id: dict[str, str | None] | None = None,
    created_at_by_person_id: dict[str, str] | None = None,
) -> list[PersonRecord]:
    if not faces:
        return []

    grouped: dict[str, list[FaceRecord]] = defaultdict(list)
    for face in faces:
        if face.person_id:
            grouped[str(face.person_id)].append(face)

    if not grouped:
        return []

    resolved_names = dict(names_by_person_id or {})
    resolved_created_at = dict(created_at_by_person_id or {})
    updated_at = _utc_now_iso()
    persons: list[PersonRecord] = []
    for person_id, members in grouped.items():
        key_face = max(members, key=_key_face_sort_key)
        center_embedding = compute_cluster_center(
            np.stack([member.embedding for member in members], axis=0)
        )
        sample_count = len(members)
        evidence_asset_count = len({member.asset_id for member in members if member.asset_id})
        persons.append(
            PersonRecord(
                person_id=person_id,
                name=resolved_names.get(person_id),
                key_face_id=key_face.face_id,
                face_count=sample_count,
                center_embedding=center_embedding,
                created_at=resolved_created_at.get(
                    person_id,
                    min((member.detected_at for member in members), default=updated_at),
                ),
                updated_at=updated_at,
                sample_count=sample_count,
                profile_state=profile_state_for_sample_count(evidence_asset_count),
                evidence_asset_count=evidence_asset_count,
            )
        )
    persons.sort(key=lambda person: (-person.face_count, person.created_at))
    return persons


def canonicalize_cluster_identities(
    faces: list[FaceRecord],
    persons: list[PersonRecord],
    state_repository: FaceStateRepository,
    *,
    distance_threshold: float,
) -> tuple[list[FaceRecord], list[PersonRecord]]:
    if not faces:
        return faces, persons

    profiles = {profile.person_id: profile for profile in state_repository.get_profiles()}
    face_key_map = state_repository.get_face_key_map(face.face_key for face in faces)

    faces_by_person_id: dict[str, list[FaceRecord]] = defaultdict(list)
    for face in faces:
        if face.person_id is not None:
            faces_by_person_id[face.person_id].append(face)

    canonical_members: dict[str, list[FaceRecord]] = defaultdict(list)
    canonical_names: dict[str, str | None] = {}
    canonical_created_at: dict[str, str] = {}

    for person in persons:
        members = faces_by_person_id.get(person.person_id, [])
        canonical_id = resolve_canonical_person_id(
            person,
            members,
            profiles=profiles,
            face_key_map=face_key_map,
            distance_threshold=distance_threshold,
        )
        profile = profiles.get(canonical_id)
        canonical_members[canonical_id].extend(members)
        canonical_names.setdefault(canonical_id, profile.name if profile is not None else None)
        canonical_created_at.setdefault(
            canonical_id,
            profile.created_at if profile is not None else person.created_at,
        )

    updated_faces = list(faces)
    faces_by_face_id = {face.face_id: index for index, face in enumerate(faces)}
    for canonical_id, members in canonical_members.items():
        if not members:
            continue
        for member in members:
            updated_faces[faces_by_face_id[member.face_id]] = replace(
                member,
                person_id=canonical_id,
            )
    # A snapshot rebuild may classify an old durable face as DBSCAN noise.  Only
    # sticky, user-visible legacy/confirmed assignments are restored by face key;
    # genuinely new noise remains unassigned and therefore cannot create a card.
    for index, face in enumerate(updated_faces):
        if face.person_id is not None:
            continue
        durable_person_id = face_key_map.get(face.face_key)
        profile = profiles.get(durable_person_id) if durable_person_id else None
        if profile is None or profile.promotion_state not in {
            PROMOTION_CONFIRMED,
            PROMOTION_LEGACY_VISIBLE,
        }:
            continue
        updated_faces[index] = replace(face, person_id=profile.person_id)

    for face in updated_faces:
        if face.person_id is None:
            continue
        profile = profiles.get(face.person_id)
        if profile is not None:
            canonical_names.setdefault(face.person_id, profile.name)
            canonical_created_at.setdefault(face.person_id, profile.created_at)
    canonical_persons = build_person_records_from_faces(
        updated_faces,
        names_by_person_id=canonical_names,
        created_at_by_person_id=canonical_created_at,
    )
    return updated_faces, canonical_persons


def resolve_canonical_person_id(
    person: PersonRecord,
    members: list[FaceRecord],
    *,
    profiles: dict[str, PersonProfile],
    face_key_map: dict[str, str],
    distance_threshold: float,
) -> str:
    vote_counter = Counter(
        face_key_map[member.face_key]
        for member in members
        if member.face_key in face_key_map
    )
    if vote_counter:
        return max(
            vote_counter.items(),
            key=lambda item: (
                item[1],
                profiles[item[0]].updated_at if item[0] in profiles else "",
                item[0],
            ),
        )[0]

    best_profile_id: str | None = None
    best_distance = float("inf")
    for profile in profiles.values():
        if str(profile.profile_state or "unstable") != "stable":
            continue
        if profile.embedding_dim <= 0 or profile.center_embedding.size == 0:
            continue
        if profile.center_embedding.shape != person.center_embedding.shape:
            continue
        distance = cosine_distance(person.center_embedding, profile.center_embedding)
        if distance < best_distance:
            best_distance = distance
            best_profile_id = profile.person_id

    if best_profile_id is not None and best_distance <= distance_threshold:
        return best_profile_id

    return uuid.uuid4().hex


def run_dbscan(
    embeddings: np.ndarray,
    *,
    eps: float,
    min_samples: int,
) -> np.ndarray:
    if embeddings.size == 0:
        return np.empty((0,), dtype=np.int32)

    distance_matrix = cosine_distance_matrix(embeddings)
    neighbor_map = [
        np.flatnonzero(distance_matrix[index] <= eps).tolist()
        for index in range(distance_matrix.shape[0])
    ]

    unvisited = -99
    labels = np.full(distance_matrix.shape[0], unvisited, dtype=np.int32)
    cluster_id = 0
    for point_index in range(distance_matrix.shape[0]):
        if labels[point_index] != unvisited:
            continue

        neighbors = neighbor_map[point_index]
        if len(neighbors) < min_samples:
            labels[point_index] = -1
            continue

        labels[point_index] = cluster_id
        queue: deque[int] = deque(neighbors)
        queued = set(neighbors)
        while queue:
            neighbor_index = queue.popleft()
            queued.discard(neighbor_index)
            if labels[neighbor_index] == -1:
                labels[neighbor_index] = cluster_id
            if labels[neighbor_index] != unvisited:
                continue

            labels[neighbor_index] = cluster_id
            neighbor_neighbors = neighbor_map[neighbor_index]
            if len(neighbor_neighbors) < min_samples:
                continue
            for candidate in neighbor_neighbors:
                if labels[candidate] == unvisited and candidate not in queued:
                    queue.append(candidate)
                    queued.add(candidate)
                elif labels[candidate] == -1:
                    labels[candidate] = cluster_id

        cluster_id += 1

    labels[labels == unvisited] = -1
    return labels


def cosine_distance_matrix(embeddings: np.ndarray) -> np.ndarray:
    normalized = np.stack([normalize_vector(vector) for vector in embeddings], axis=0)
    similarity = normalized @ normalized.T
    distance = 1.0 - similarity
    np.clip(distance, 0.0, 2.0, out=distance)
    return distance.astype(np.float32)


def cosine_distance(left: np.ndarray, right: np.ndarray) -> float:
    left_normalized = normalize_vector(left)
    right_normalized = normalize_vector(right)
    if left_normalized.size == 0 or right_normalized.size == 0:
        return float("inf")
    similarity = float(left_normalized @ right_normalized)
    return float(np.clip(1.0 - similarity, 0.0, 2.0))


def _normalize_bbox(
    raw_bbox,
    *,
    image_width: int,
    image_height: int,
) -> tuple[int, int, int, int]:
    box = np.asarray(raw_bbox, dtype=np.float32).flatten().tolist()
    x1, y1, x2, y2 = [int(round(value)) for value in box[:4]]
    x1 = max(0, min(x1, image_width - 1))
    y1 = max(0, min(y1, image_height - 1))
    x2 = max(x1 + 1, min(x2, image_width))
    y2 = max(y1 + 1, min(y2, image_height))
    return x1, y1, x2 - x1, y2 - y1


def _extract_embedding(face) -> np.ndarray | None:
    embedding = getattr(face, "embedding", None)
    if embedding is None:
        return None
    return normalize_vector(np.asarray(embedding, dtype=np.float32).flatten())


def _key_face_sort_key(face: FaceRecord) -> tuple[float, int]:
    return face.confidence, face.box_w * face.box_h


def _quantize_value(value: float, step: int) -> int:
    return int(round(float(value) / float(step)) * step)


def _patch_insightface_alignment_estimate() -> None:
    try:
        from insightface.utils import face_align
        from skimage import transform as trans
    except ImportError:
        return

    if getattr(face_align, "_iphoto_from_estimate_patch", False):
        return

    similarity_transform_cls = getattr(trans, "SimilarityTransform", None)
    from_estimate = getattr(similarity_transform_cls, "from_estimate", None)
    if from_estimate is None:
        return

    def estimate_norm(lmk, image_size=112, mode="arcface"):
        del mode
        assert lmk.shape == (5, 2)
        assert image_size % 112 == 0 or image_size % 128 == 0
        if image_size % 112 == 0:
            ratio = float(image_size) / 112.0
            diff_x = 0.0
        else:
            ratio = float(image_size) / 128.0
            diff_x = 8.0 * ratio

        dst = face_align.arcface_dst * ratio
        dst[:, 0] += diff_x
        tform = similarity_transform_cls.from_estimate(lmk, dst)
        return tform.params[0:2, :]

    face_align.estimate_norm = estimate_norm
    face_align._iphoto_from_estimate_patch = True


def _install_insightface_mask_renderer_stubs() -> None:
    """Avoid importing albumentations for InsightFace mask rendering we do not use."""
    if "albumentations" in sys.modules:
        return

    albumentations_module = ModuleType("albumentations")
    core_module = ModuleType("albumentations.core")
    transforms_module = ModuleType("albumentations.core.transforms_interface")

    class ImageOnlyTransform:
        def __init__(self, *args, **kwargs) -> None:
            del args, kwargs

    transforms_module.ImageOnlyTransform = ImageOnlyTransform
    core_module.transforms_interface = transforms_module
    albumentations_module.core = core_module

    sys.modules["albumentations"] = albumentations_module
    sys.modules["albumentations.core"] = core_module
    sys.modules["albumentations.core.transforms_interface"] = transforms_module


def _install_runtime_typing_compat() -> None:
    """Provide typing names some third-party annotations expect at runtime."""
    import numpy.typing as npt

    compat_names = {
        "Any": typing.Any,
        "Callable": typing.Callable,
        "ClassVar": typing.ClassVar,
        "Concatenate": typing.Concatenate,
        "Dict": typing.Dict,
        "Final": typing.Final,
        "Generic": typing.Generic,
        "Iterable": typing.Iterable,
        "List": typing.List,
        "Literal": typing.Literal,
        "LiteralString": typing.LiteralString,
        "Mapping": typing.Mapping,
        "MutableMapping": typing.MutableMapping,
        "Never": typing.Never,
        "NoReturn": typing.NoReturn,
        "NotRequired": typing.NotRequired,
        "Optional": typing.Optional,
        "ParamSpec": typing.ParamSpec,
        "Protocol": typing.Protocol,
        "Required": typing.Required,
        "Self": typing.Self,
        "Sequence": typing.Sequence,
        "Set": typing.Set,
        "TypedDict": typing.TypedDict,
        "Tuple": typing.Tuple,
        "TypeAlias": typing.TypeAlias,
        "TypeGuard": typing.TypeGuard,
        "TypeVar": typing.TypeVar,
        "Union": typing.Union,
        "ArrayLike": npt.ArrayLike,
        "DTypeLike": npt.DTypeLike,
        "NDArray": npt.NDArray,
        "ndarray": np.ndarray,
    }
    for name, value in compat_names.items():
        if not hasattr(builtins, name):
            setattr(builtins, name, value)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
