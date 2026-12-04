#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"
PROJECT_VERSION="$(python -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')"

# Resolve data from the build interpreter; including Python code alone omits it.
GEOCODING_DATA_SOURCE="$(python -B - <<'PY'
from importlib.util import find_spec
from pathlib import Path

spec = find_spec('reverse_geocoder')
if spec is None or spec.origin is None:
    raise SystemExit('The build interpreter cannot locate reverse_geocoder.')
database = Path(spec.origin).parent / 'rg_cities1000.csv'
if not database.is_file() or database.stat().st_size == 0:
    raise SystemExit(f'Required offline geocoding database is missing or empty: {database}')

import reverse_geocoder

# Check before instantiation: the upstream library tries to download missing data.
result = reverse_geocoder.RGeocoder(mode=1, verbose=False).query([(51.5074, -0.1278)])
if not result or not result[0].get('name'):
    raise SystemExit('Offline reverse geocoding preflight returned no place name.')
print(database.resolve())
PY
)"

ORT_PROFILE="${IPHOTO_ORT_PROFILE:-cpu}"
mkdir -p dist
python tools/recognition_packaging.py environment --require-complete --profile "$ORT_PROFILE" \
  --output dist/recognition-dependencies.json
optional_model_args=()
if [[ -n "${IPHOTO_RECOGNITION_BUNDLE_MODELS:-}" ]]; then
  MODEL_STAGE="$(mktemp -d "$ROOT_DIR/dist/.recognition-models.XXXXXX")/models"
  python tools/recognition_packaging.py stage-models \
    --source "$IPHOTO_RECOGNITION_BUNDLE_MODELS" --output "$MODEL_STAGE"
  optional_model_args+=("--include-data-dir=$MODEL_STAGE=extension/models")
fi

python -m nuitka \
  --standalone \
  --python-flag=no_site \
  --lto=yes \
  --enable-plugin=pyside6 \
  --include-qt-plugins=qml,multimedia,xcbglintegrations,platforms,tls \
  --follow-imports \
  --nofollow-import-to=numba \
  --nofollow-import-to=llvmlite \
  --nofollow-import-to=albumentations \
  --nofollow-import-to=albucore \
  --nofollow-import-to=pydantic \
  --nofollow-import-to=pydantic_core \
  --nofollow-import-to=typing_inspection \
  --nofollow-import-to=insightface.thirdparty.face3d \
  --nofollow-import-to=pytest \
  --nofollow-import-to=iPhoto.tests \
  --include-package=iPhoto \
  --include-package=maps \
  --include-package=OpenGL \
  --include-package=OpenGL_accelerate \
  --include-package=insightface \
  --include-package=exiftool \
  --include-package=pillow_heif \
  --include-module=_pillow_heif \
  --include-package=reverse_geocoder \
  "--include-data-files=$GEOCODING_DATA_SOURCE=reverse_geocoder/rg_cities1000.csv" \
  --include-package=onnxruntime \
  --nofollow-import-to=onnxruntime.tools,onnxruntime.quantization,onnxruntime.transformers,onnxruntime.training \
  --include-package=usearch \
  --nofollow-import-to=torch,torchvision,torchaudio,triton \
  --user-package-configuration-file=packaging/recognition.nuitka-package.config.yml \
  --report=dist/nuitka-compilation-report.xml \
  "${optional_model_args[@]}" \
  --include-data-file=logo.png=logo.png \
  --include-data-dir=src/iPhoto/resources/i18n=iPhoto/resources/i18n \
  --include-data-dir=src/iPhoto/gui/ui/icon=iPhoto/gui/ui/icon \
  --include-data-dir=src/iPhoto/gui/ui/qml=iPhoto/gui/ui/qml \
  --include-data-dir=src/iPhoto/schemas=iPhoto/schemas \
  --include-data-file=src/iPhoto/pets/model_manifest.json=iPhoto/pets/model_manifest.json \
  --include-data-file=src/iPhoto/recognition/recognition_package.json=iPhoto/recognition/recognition_package.json \
  --include-data-dir=src/maps/tiles=maps/tiles \
  --include-data-file=src/maps/style.json=maps/style.json \
  --include-data-dir=src/maps/map_widget/qml=maps/map_widget/qml \
  --include-data-file=src/iPhoto/gui/ui/widgets/gl_image_viewer.frag=iPhoto/gui/ui/widgets/gl_image_viewer.frag \
  --include-data-file=src/iPhoto/gui/ui/widgets/gl_image_viewer.vert=iPhoto/gui/ui/widgets/gl_image_viewer.vert \
  --include-data-file=src/iPhoto/gui/ui/widgets/image_viewer_rhi.frag=iPhoto/gui/ui/widgets/image_viewer_rhi.frag \
  --include-data-file=src/iPhoto/gui/ui/widgets/image_viewer_rhi.frag.qsb=iPhoto/gui/ui/widgets/image_viewer_rhi.frag.qsb \
  --include-data-file=src/iPhoto/gui/ui/widgets/image_viewer_rhi.vert=iPhoto/gui/ui/widgets/image_viewer_rhi.vert \
  --include-data-file=src/iPhoto/gui/ui/widgets/image_viewer_rhi.vert.qsb=iPhoto/gui/ui/widgets/image_viewer_rhi.vert.qsb \
  --include-data-file=src/iPhoto/gui/ui/widgets/image_viewer_overlay.frag=iPhoto/gui/ui/widgets/image_viewer_overlay.frag \
  --include-data-file=src/iPhoto/gui/ui/widgets/image_viewer_overlay.frag.qsb=iPhoto/gui/ui/widgets/image_viewer_overlay.frag.qsb \
  --include-data-file=src/iPhoto/gui/ui/widgets/image_viewer_overlay.vert=iPhoto/gui/ui/widgets/image_viewer_overlay.vert \
  --include-data-file=src/iPhoto/gui/ui/widgets/image_viewer_overlay.vert.qsb=iPhoto/gui/ui/widgets/image_viewer_overlay.vert.qsb \
  --include-data-file=src/iPhoto/gui/ui/widgets/video_renderer.frag=iPhoto/gui/ui/widgets/video_renderer.frag \
  --include-data-file=src/iPhoto/gui/ui/widgets/video_renderer.frag.qsb=iPhoto/gui/ui/widgets/video_renderer.frag.qsb \
  --include-data-file=src/iPhoto/gui/ui/widgets/video_renderer.vert=iPhoto/gui/ui/widgets/video_renderer.vert \
  --include-data-file=src/iPhoto/gui/ui/widgets/video_renderer.vert.qsb=iPhoto/gui/ui/widgets/video_renderer.vert.qsb \
  --assume-yes-for-downloads \
  --output-dir=dist \
  src/entrypoint.py

ARTIFACT_PATH=""
for candidate in dist/entrypoint.dist/entrypoint.bin dist/entrypoint.dist/entrypoint; do
  if [[ -f "$candidate" ]]; then
    ARTIFACT_PATH="$candidate"
    break
  fi
done
[[ -n "$ARTIFACT_PATH" ]] || { echo "error: built entrypoint not found" >&2; exit 2; }
GEOCODING_DATABASE="$ROOT_DIR/dist/entrypoint.dist/reverse_geocoder/rg_cities1000.csv"
[[ -f "$GEOCODING_DATABASE" && -s "$GEOCODING_DATABASE" ]] || {
  echo "error: packaged offline geocoding database is missing or empty: $GEOCODING_DATABASE" >&2
  exit 2
}
# These resources are opened relative to compiled package paths at runtime.
python -B - <<'PY'
from pathlib import Path

source_root = Path('src')
bundle_root = Path('dist/entrypoint.dist')
for directory, pattern in (
    ('iPhoto/gui/ui/icon', '*.svg'),
    ('iPhoto/gui/ui/qml', '*.qml'),
    ('iPhoto/schemas', '*.json'),
    ('maps/tiles', 'metadata.json'),
    ('maps/tiles', 'tiles.json'),
) + tuple((f'maps/tiles/{zoom}', '*.pbf') for zoom in range(7)):
    resources = sorted((source_root / directory).rglob(pattern))
    if not resources:
        raise SystemExit(f'Required application resource source is empty: {source_root / directory}')
    for source in resources:
        packaged = bundle_root / source.relative_to(source_root)
        if not packaged.is_file() or packaged.stat().st_size == 0:
            raise SystemExit(f'Required packaged application resource is missing or empty: {packaged}')
PY

python tools/recognition_packaging.py artifact --profile "$ORT_PROFILE" \
  --tree dist/entrypoint.dist --nuitka-report dist/nuitka-compilation-report.xml \
  --output dist/recognition-artifact.json
python tools/build_manifest.py \
  --root "$ROOT_DIR" \
  --artifact "$ARTIFACT_PATH" \
  --artifact-tree "$ROOT_DIR/dist/entrypoint.dist" \
  --build-driver "$ROOT_DIR/scripts/build_nuitka_fast.sh" \
  --build-flag "profile=fast" \
  --build-flag "project_version=$PROJECT_VERSION" \
  --build-flag "lto=yes" \
  --build-flag "recognition_runtime=onnx-$ORT_PROFILE" \
  --build-flag "compiler=gcc" \
  --native-runtime "$ROOT_DIR/src/maps/tiles/extension/bin" \
  --asset "$ROOT_DIR/src/maps/tiles" \
  --asset "$ROOT_DIR/src/iPhoto/resources/i18n" \
  --output "$ROOT_DIR/dist/build-manifest.json"
