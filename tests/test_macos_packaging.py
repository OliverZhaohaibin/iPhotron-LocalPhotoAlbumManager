import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest


@pytest.mark.skipif(sys.platform != "darwin", reason="checks macOS bundle signing")
@pytest.mark.parametrize("database", [None, "", "lat,lon,name\n"])
def test_postbuild_checks_geocoding_and_signs_the_entrypoint_bundle(
    tmp_path: Path, database: str | None,
) -> None:
    source = Path(__file__).resolve().parents[1]
    driver = tmp_path / "scripts/build_nuitka_macos.sh"
    driver.parent.mkdir()
    shutil.copy2(source / "scripts" / driver.name, driver)
    (driver.parent / "sync_macos_map_extension.py").symlink_to(
        source / "scripts/sync_macos_map_extension.py"
    )
    (tmp_path / "tools").symlink_to(source / "tools")
    (tmp_path / "logo.png").symlink_to(source / "logo.png")
    native = tmp_path / "src/maps/tiles/extension/bin"
    native.mkdir(parents=True)
    tiles = tmp_path / "src/maps/tiles"
    for zoom in range(7):
        tile = tiles / str(zoom) / "0/0.pbf"
        tile.parent.mkdir(parents=True)
        tile.write_bytes(f"tile-{zoom}".encode())
    for filename in ("metadata.json", "tiles.json"):
        (tiles / filename).write_text('{"fixture": true}', encoding="utf-8")
    for entry in ("iPhoto", "entrypoint.py", "maps/map_widget", "maps/style.json"):
        (tmp_path / "src" / entry).symlink_to(source / "src" / entry)

    # Exercise the real staging, dependency inspection, signing and manifest
    # steps using a small Mach-O fixture in place of a full Nuitka compilation.
    output = tmp_path / "release"
    old_bundle = output / "main.app"
    old_bundle.mkdir(parents=True)
    bundle = output / "entrypoint.app"
    binary = bundle / "Contents/MacOS/iPhotron"
    binary.parent.mkdir(parents=True)
    if database is not None:
        geocoding_database = binary.parent / "reverse_geocoder/rg_cities1000.csv"
        geocoding_database.parent.mkdir()
        geocoding_database.write_text(database, encoding="utf-8")
        # Nuitka signs copied data files before the driver's final bundle seal.
        subprocess.run(["codesign", "--force", "--sign", "-", str(geocoding_database)], check=True)
    subprocess.run(
        ["clang", "-x", "c", "-o", str(binary), "-"],
        input=b"int main(void) { return 0; }",
        check=True,
    )
    shutil.copy2(binary, native / "osmand_render_helper")
    ort = bundle / "Contents/MacOS/onnxruntime/capi/onnxruntime_pybind11_state.so"
    ort.parent.mkdir(parents=True)
    shutil.copy2(binary, ort)
    subprocess.run(
        ["clang", "-dynamiclib", "-x", "c", "-o", str(native / "osmand_native_widget.dylib"), "-"],
        input=b"int map_fixture(void) { return 0; }",
        check=True,
    )
    (bundle / "Contents/Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": binary.name,
                "CFBundleIdentifier": "org.iphotron.packaging-test",
                "CFBundlePackageType": "APPL",
                "CFBundleVersion": "1",
            }
        )
    )
    python_driver = tmp_path / "build-python"
    recorded_args = tmp_path / "nuitka-args.txt"
    python_driver.write_text(
        '#!/bin/sh\ncase "$1" in\n'
        '  -m) test "$2" = nuitka && printf "%s\\n" "$@" > "$PACKAGING_TEST_NUITKA_ARGS"; '
        'for argument in "$@"; do case "$argument" in --report=*) '
        'echo "<nuitka-report/>" > "${argument#--report=}" ;; esac; done ;;\n'
        '  -c) echo "$0.fixture" ;;\n'
        '  */recognition_packaging.py) if [ "$2" = environment ]; then exit 0; '
        'else exec "$PACKAGING_TEST_PYTHON" "$@"; fi ;;\n'
        '  *) exec "$PACKAGING_TEST_PYTHON" "$@" ;;\nesac\n',
        encoding="utf-8",
    )
    python_driver.chmod(0o755)
    result = subprocess.run(
        [
            "bash",
            str(driver),
            "--python",
            str(python_driver),
            "--output-dir",
            str(output),
            "--skip-aot",
            "--skip-map-runtime-sync",
        ],
        env={
            **os.environ,
            "ICON_PATH": "",
            "PACKAGING_TEST_PYTHON": sys.executable,
            "PACKAGING_TEST_NUITKA_ARGS": str(recorded_args),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert recorded_args.is_file(), result.stdout + result.stderr
    arguments = recorded_args.read_text().splitlines()
    assert f"--macos-app-icon={tmp_path / 'logo.png'}" in arguments
    assert "--include-package=reverse_geocoder" in arguments
    assert any(
        argument.startswith("--include-data-files=")
        and argument.endswith("=reverse_geocoder/rg_cities1000.csv")
        for argument in arguments
    )
    if not database:
        assert result.returncode != 0
        assert "packaged offline geocoding database is missing or empty" in result.stderr
        assert not (output / "build-manifest.json").exists()
        assert not (bundle / "Contents/Resources/maps/extension.tar").exists()
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert list(old_bundle.iterdir()) == []
    packaged_tiles = bundle / "Contents/Resources/maps/tiles"
    for source_tile in tiles.rglob("*.pbf"):
        packaged = packaged_tiles / source_tile.relative_to(tiles)
        assert packaged.read_bytes() == source_tile.read_bytes()
    for filename in ("metadata.json", "tiles.json"):
        assert (packaged_tiles / filename).read_bytes() == (tiles / filename).read_bytes()
    assert not (packaged_tiles / "extension").exists()
    archive_path = bundle / "Contents/Resources/maps/extension.tar"
    with tarfile.open(archive_path) as archive:
        assert "extension/bin/osmand_render_helper" in archive.getnames()
        assert all(
            member.name == "extension" or member.name.startswith("extension/")
            for member in archive.getmembers()
        )
    subprocess.run(["codesign", "--verify", "--strict", str(bundle)], check=True)
    manifest = json.loads((output / "build-manifest.json").read_text())
    assert manifest["artifact_sha256"] == hashlib.sha256(binary.read_bytes()).hexdigest()
