"""Exercise the real installer compiler without installing or running its output."""

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path, PureWindowsPath

import pytest

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts" / "build_windows_installer.ps1"


def _powershell():
    if os.name != "nt" or not (shell := shutil.which("powershell.exe")):
        pytest.skip("requires Windows PowerShell")
    return shell


def _run_wrapper(tmp_path, *arguments):
    return subprocess.run(
        [
            _powershell(),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(WRAPPER),
            *map(str, arguments),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
    )


def test_installer_rejects_missing_standalone_before_compilation(tmp_path):
    result = _run_wrapper(tmp_path, "-BuildDir", tmp_path / "missing build")
    assert result.returncode != 0
    assert "Standalone executable missing" in result.stderr


@pytest.mark.parametrize("build_name", ["fixture build", "fixture build 中文 O'Brien"])
def test_installer_compiles_spaced_paths_from_another_working_directory(tmp_path, build_name):
    import tomllib

    compiler = shutil.which("ISCC.exe")
    if compiler is None:
        for variable in ("ProgramFiles(x86)", "ProgramFiles"):
            candidate = Path(os.environ.get(variable, "")) / "Inno Setup 6" / "ISCC.exe"
            if candidate.is_file():
                compiler = str(candidate)
                break
    if compiler is None:
        pytest.skip("requires Inno Setup 6.5+")
    build = tmp_path / build_name
    standalone = build / "entrypoint.dist"
    nested = standalone / "iPhoto" / "shaders"
    nested.mkdir(parents=True)
    # Inno embeds bytes; it does not execute the application being packaged.
    (standalone / "entrypoint.exe").write_bytes(b"installer fixture only")
    (nested / "fixture.qsb").write_bytes(b"nested payload")
    output = tmp_path / "installer output"
    result = _run_wrapper(
        tmp_path,
        "-BuildDir",
        build,
        "-OutputDir",
        output,
        "-IsccPath",
        compiler,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    installer = output / f"iPhotron-{version}-windows-x64-setup.exe"
    assert installer.stat().st_size > 0
    assert "fixture.qsb" in result.stdout
    for resource in (
        "Default.isl",
        "ChineseSimplified.isl",
        "German.isl",
        "License.zh-CN.txt",
        "License.de.txt",
    ):
        assert resource in result.stdout
    assert f"Building iPhotron {version}" in result.stdout
    # Native download entries are compiled without fetching either large ZIP.
    assert "without_extension.png" in result.stdout
    assert "maps_extension.png" in result.stdout


def test_default_installer_languages_and_license_mapping():
    script = (ROOT / "scripts" / "windows_installer.iss").read_text(encoding="utf-8-sig")
    languages = script.split("[Languages]", 1)[1].split("[Tasks]", 1)[0]
    entries = [line for line in languages.splitlines() if line.startswith("Name:")]
    assert len(entries) == 3
    assert entries[0].startswith('Name: "english";')
    assert 'Name: "chinesesimp";' in entries[1]
    assert "License.zh-CN.txt" in entries[1]
    assert 'Name: "german";' in entries[2]
    assert "License.de.txt" in entries[2]
    assert "#ifdef" not in languages
    for setting in (
        "ShowLanguageDialog=yes",
        "LanguageDetectionMethod=none",
        "UsePreviousLanguage=no",
    ):
        assert setting in script
    # Both translations retain the canonical English license as well.
    original = (ROOT / "LICENSE").read_text(encoding="utf-8").strip()
    for name in ("License.zh-CN.txt", "License.de.txt"):
        translated = (ROOT / "scripts" / "Languages" / name).read_text(encoding="utf-8-sig")
        assert original in translated


def _installer_script():
    return (ROOT / "scripts" / "windows_installer.iss").read_text(encoding="utf-8-sig")


def _download_entries(script):
    files = script.split("[Files]", 1)[1].split("[Icons]", 1)[0]
    return {
        re.search(r"Tasks: (\w+)", line)[1]: line
        for line in files.splitlines()
        if line.startswith("Source:") and " download " in line
    }


def test_previsible_resources_precede_the_payload_and_are_stored_without_compression():
    script = _installer_script()
    initialize = script.split("procedure InitializeWizard;", 1)[1].split(
        "procedure CurPageChanged", 1
    )[0]
    temporary_names = set(re.findall(r"ExtractTemporaryFile\('([^']+)'\)", initialize))
    assert temporary_names
    files = script.split("[Files]", 1)[1].split("[Icons]", 1)[0]
    entries = [line for line in files.splitlines() if line.startswith("Source:")]
    payload_index = next(i for i, line in enumerate(entries) if "{#StandaloneDir}\\*" in line)
    for name in temporary_names:
        index, entry = next(
            (i, line)
            for i, line in enumerate(entries)
            if PureWindowsPath(re.search(r'Source: "([^"]+)"', line)[1]).name == name
        )
        assert index < payload_index, f"{name} would require decoding the preceding app payload"
        flags = set(re.search(r"Flags: ([^;]+)", entry)[1].split())
        assert {"dontcopy", "noencryption", "nocompression"} <= flags
    assert "SolidCompression=yes" in script
    assert "nocompression" not in entries[payload_index]
    assert "solidbreak" not in entries[payload_index]


def test_previsible_bitmap_work_stays_bounded():
    from PIL import Image

    script = _installer_script()
    initialize = script.split("procedure InitializeWizard;", 1)[1].split(
        "procedure CurPageChanged", 1
    )[0]
    names = set(re.findall(r"ExtractTemporaryFile\('([^']+)'\)", initialize))
    pictures = [ROOT / "docs/picture" / name for name in names]
    assert sum(path.stat().st_size for path in pictures) <= 2 * 1024 * 1024
    pixels = 0
    for path in pictures:
        with Image.open(path) as bitmap:
            pixels += bitmap.width * bitmap.height
    assert pixels <= 8_000_000


def test_upgrade_detection_uses_the_installer_app_id_and_both_registry_views():
    script = _installer_script()
    identifiers = re.findall(r"\{[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}\}", script)
    assert identifiers == ["{EDABED0E-8055-45E6-9841-2A1FFA1C0573}"]
    detector = script.split("function HasExistingInstallation()", 1)[1].split(
        "procedure ShowUpgradeNotice", 1
    )[0]
    assert "ExpandConstant('{#SetupSetting(\"AppId\")}_is1')" in detector
    views = re.findall(r"RegKeyExists\((HK\w+), UninstallKey\)", detector)
    assert set(views) == {"HKLM32", "HKCU32", "HKLM64", "HKCU64"}
    assert detector.index("if IsWin64 then") < detector.index("RegKeyExists(HKLM64")
    assert "UsePreviousAppDir=yes" in script


def test_upgrade_choice_runs_after_language_selection_and_keeps_silent_upgrades():
    script = _installer_script()
    wizard = script.split("procedure InitializeWizard;", 1)[1].split("procedure CurPageChanged", 1)[
        0
    ]
    assert "ShowUpgradeNotice;" in wizard
    notice = script.split("procedure ShowUpgradeNotice;", 1)[1].split("function ShouldSkipPage", 1)[
        0
    ]
    assert notice.index("if not HasExistingInstallation() then Exit;") < notice.index("Log(")
    silent = notice.split("if WizardSilent then", 1)[1].split("end;", 1)[0]
    assert "OverwriteExistingInstallation := True;" in silent
    assert "Exit;" in silent
    assert notice.index("if WizardSilent then") < notice.index("SuppressibleMsgBox(")
    assert (
        "FmtMessage(CustomMessage('UpgradeNotice'), ['{#MyAppVersion}', WizardDirValue])" in notice
    )
    assert "mbConfirmation, MB_YESNO or MB_DEFBUTTON2, IDNO) = IDYES" in notice
    translations = re.findall(
        r"^(english|chinesesimp|german)\.UpgradeNotice=(.+)$", script, re.MULTILINE
    )
    assert {language for language, _ in translations} == {"english", "chinesesimp", "german"}
    assert all(message.count("%1") == 1 for _, message in translations)
    assert all(message.count("%2") == 1 for _, message in translations)


def test_declining_upgrade_continues_to_normal_destination_selection():
    script = _installer_script()
    assert "DisableDirPage=no" in script
    assert "AlwaysShowDirOnReadyPage=yes" in script
    page_policy = script.split("function ShouldSkipPage(PageID: Integer): Boolean;", 1)[1].split(
        "function CanLaunchApplication", 1
    )[0]
    assert "Result := (PageID = wpSelectDir) and OverwriteExistingInstallation;" in page_policy
    notice = script.split("procedure ShowUpgradeNotice;", 1)[1].split("function ShouldSkipPage", 1)[
        0
    ]
    assert "Abort" not in notice
    assert "WizardForm.Close" not in notice
    assert "DirEdit.Text :=" not in notice


def test_optional_archives_match_the_runtime_release_contracts():
    from iPhoto.infrastructure.services.map_extension_packages import PACKAGES

    script = _installer_script()
    definitions = dict(re.findall(r'^#define (\w+) "([^"]+)"$', script, re.MULTILINE))
    recognition = json.loads((ROOT / "src/iPhoto/recognition/recognition_package.json").read_text())
    maps = next(package for package in PACKAGES if package.platform == "win32")
    for prefix, filename, url, sha in (
        ("Recognition", recognition["filename"], recognition["url"], recognition["sha256"]),
        ("Maps", maps.filename, maps.url, maps.sha256),
    ):
        assert definitions[f"{prefix}Archive"] == filename
        assert definitions[f"{prefix}URL"] == url
        assert definitions[f"{prefix}SHA256"] == sha

    model_checks = {
        name.lstrip("\\").replace("\\", "/"): sha
        for name, sha in re.findall(
            r"GetSHA256OfFile\(Root \+ '([^']+)'\) = '([0-9a-f]{64})'", script
        )
    }
    assert model_checks == {
        name: identity["sha256"] for name, identity in recognition["files"].items()
    }
    # Recreate the release manifest size without requiring model weights.
    people = [name for name in recognition["files"] if name.startswith("buffalo_s/")]
    pets = [name for name in recognition["files"] if name.startswith("pets/")]
    manifest = {
        "package": "iphotron-recognition-models",
        "schema_version": 1,
        "version": 2,
        "components": {"people": {"files": people}, "pets": {"files": pets}},
        "files": recognition["files"],
    }
    expanded = sum(value["size"] for value in recognition["files"].values()) + len(
        (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode()
    )
    assert int(re.search(r"#define RecognitionExpandedSize (\d+)", script)[1]) == expanded


def test_setup_uses_native_verified_downloads_and_reports_incomplete_packages():
    script = _installer_script()
    entries = _download_entries(script)
    assert entries.keys() == {"downloadrecognition", "downloadmapextension"}
    for name, prefix in (("downloadrecognition", "Recognition"), ("downloadmapextension", "Maps")):
        entry = entries[name]
        assert f'Hash: "{{#{prefix}SHA256}}"' in entry
        assert {"external", "download", "extractarchive", "ignoreversion"} <= set(
            re.search(r"Flags: ([^;]+)", entry)[1].split()
        )
    assert "ArchiveExtraction=full" in script
    assert "Check: CanLaunchApplication" in script
    assert "function GetCustomSetupExitCode(): Integer;" in script
    assert (
        "WizardForm.FinishedHeadingLabel.Caption := CustomMessage('OptionalInstallFailedHeading')"
        in script
    )
    assert "{localappdata}" not in script.casefold()
    assert "powershell" not in script.casefold()
    assert "DelTree(" not in script


def test_setup_optional_packages_have_complete_translations():
    script = _installer_script()
    messages = {}
    for language, key, value in re.findall(
        r"^(english|chinesesimp|german)\.([^=]+)=(.+)$", script, re.MULTILINE
    ):
        messages.setdefault(language, {})[key] = value
    referenced = set(re.findall(r"CustomMessage\('([^']+)'\)", script))
    referenced.update(re.findall(r"\{cm:([^,}]+)", script))
    referenced -= {"CreateDesktopIcon", "AdditionalIcons", "LaunchProgram"}
    assert set(messages) == {"english", "chinesesimp", "german"}
    assert all(set(values) == referenced for values in messages.values())
    assert all(value.strip() for values in messages.values() for value in values.values())


def test_setup_models_are_discoverable_from_multiple_user_profiles(tmp_path, monkeypatch):
    from iPhoto.people import model_paths
    from iPhoto.pets import pipeline
    from iPhoto.pets.model_contract import dinov2_metadata
    from maps import map_sources

    entries = _download_entries(_installer_script())
    app = tmp_path / "Program Files" / "iPhoto"
    target = re.search(r'DestDir: "([^\"]+)"', entries["downloadrecognition"])[1]
    bundled = app.joinpath(*target.removeprefix("{app}\\").split("\\"))
    face_files = {}
    for name in model_paths.BUFFALO_S_FILES:
        payload = name.encode()
        path = bundled / "buffalo_s" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        face_files[f"buffalo_s/{name}"] = {
            "size": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }
    contract = tmp_path / "fixture-contract.json"
    contract.write_text(json.dumps({"files": face_files}))
    monkeypatch.setattr(model_paths, "_FACE_CONTRACT_PATH", contract)
    monkeypatch.setattr(model_paths, "__file__", str(app / "iPhoto/people/model_paths.py"))
    monkeypatch.setattr(pipeline, "__file__", str(app / "iPhoto/pets/pipeline.py"))
    detector = bundled / "pets/detector/yolox_nano_coco.onnx"
    embedding = bundled / "pets/embedding/dinov2_vits14/dinov2_vits14.onnx"
    for path in (detector, embedding):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture model")
    digest = hashlib.sha256(b"fixture model").hexdigest()
    monkeypatch.setattr(pipeline, "DEFAULT_PET_DETECTOR_MODEL_SHA256", digest)
    embedder_contract = {
        **pipeline._EMBEDDER_MANIFEST,
        "onnx_size": embedding.stat().st_size,
        "onnx_sha256": digest,
    }
    monkeypatch.setattr(pipeline, "_EMBEDDER_MANIFEST", embedder_contract)
    embedding.with_suffix(".onnx.metadata.json").write_text(
        json.dumps(dinov2_metadata(embedder_contract, "dinov2_vits14"))
    )
    for name in (
        "IPHOTO_FACE_MODEL_DIR",
        "IPHOTO_PET_MODEL_DIR",
        "IPHOTO_PET_DETECTOR_MODEL_URL",
        "IPHOTO_PET_DETECTOR_MODEL_SHA256",
    ):
        monkeypatch.delenv(name, raising=False)
    for user in ("setup administrator", "ordinary user"):
        profile = tmp_path / user
        managed = profile / "extensions/recognition/v2/models"
        monkeypatch.setattr(
            model_paths, "installed_recognition_model_roots", lambda managed=managed: (managed,)
        )
        monkeypatch.setattr(
            model_paths,
            "legacy_recognition_model_roots",
            lambda profile=profile: (profile / "v1/models",),
        )
        monkeypatch.setattr(
            pipeline, "installed_recognition_model_roots", lambda managed=managed: (managed,)
        )
        monkeypatch.setattr(
            pipeline, "user_pet_model_cache_dir", lambda profile=profile: profile / "cache/pets"
        )
        assert model_paths.resolve_face_model_dir(profile / "legacy-models") == bundled
        assert pipeline.resolve_pet_model_path(Path("detector/yolox_nano_coco.onnx")) == detector
        assert (
            pipeline.resolve_pet_model_path(Path("embedding/dinov2_vits14"), directory=True)
            == embedding.parent
        )
    # The map ZIP contains extension/, so extracting into maps/tiles must agree
    # with the application's bundled fallback without a doubled directory.
    target = re.search(r'DestDir: "([^\"]+)"', entries["downloadmapextension"])[1]
    map_target = app.joinpath(*target.removeprefix("{app}\\").split("\\")) / "extension"
    assert map_target == map_sources._bundled_osmand_extension_root(app / "maps")
