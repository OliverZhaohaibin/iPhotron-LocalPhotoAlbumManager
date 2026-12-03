param(
    [string]$PythonExe = "",
    [string]$OutputDir = "build",
    [ValidateRange(1, 64)]
    [int]$Jobs = [Math]::Max(1, [Environment]::ProcessorCount),
    [string]$IconPath = "",
    [ValidateSet("disable", "attach", "force")]
    [string]$ConsoleMode = "disable",
    [switch]$RebuildNativeRuntime,
    [switch]$SkipNativeRuntimeSync,
    [switch]$IncludeOptionalAssets,
    [string]$RecognitionModelDir = "",
    [ValidateSet("cpu", "cuda", "directml", "openvino")]
    [string]$OrtProfile = "cpu"
)

$ErrorActionPreference = "Stop"

function Assert-Exists {
    param([Parameter(Mandatory = $true)][string]$PathToCheck)
    if (-not (Test-Path $PathToCheck)) {
        throw "Required path does not exist: $PathToCheck"
    }
}

function Resolve-ExecutablePath {
    param([Parameter(Mandatory = $true)][string]$Executable)

    if (Test-Path -LiteralPath $Executable -PathType Leaf) {
        return (Get-Item -LiteralPath $Executable).FullName
    }

    $command = Get-Command $Executable -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($command) {
        return $command.Source
    }

    return $null
}

function Test-IsWindowsStorePythonAlias {
    param([Parameter(Mandatory = $true)][string]$Executable)

    return $Executable -match '(?i)[\\/]Microsoft[\\/]WindowsApps[\\/]python(?:3)?(?:\.exe)?$'
}

function Resolve-BuildPython {
    param(
        [string]$RequestedPython,
        [Parameter(Mandatory = $true)][string]$RepositoryRoot
    )

    $candidates = New-Object System.Collections.Generic.List[object]
    if ($RequestedPython) {
        $candidates.Add([pscustomobject]@{
            Label = '-PythonExe'
            Executable = $RequestedPython
            PrefixArgs = @()
        }) | Out-Null
    }
    else {
        $repositoryParent = Split-Path -Parent $RepositoryRoot
        $candidates.Add([pscustomobject]@{
            Label = 'repository virtual environment'
            Executable = (Join-Path $RepositoryRoot '.venv\Scripts\python.exe')
            PrefixArgs = @()
        }) | Out-Null
        $candidates.Add([pscustomobject]@{
            Label = 'parent virtual environment'
            Executable = (Join-Path $repositoryParent '.venv\Scripts\python.exe')
            PrefixArgs = @()
        }) | Out-Null
        $candidates.Add([pscustomobject]@{
            Label = 'Python launcher (3.12)'
            Executable = 'py.exe'
            PrefixArgs = @('-3.12')
        }) | Out-Null
        $candidates.Add([pscustomobject]@{
            Label = 'PATH python.exe'
            Executable = 'python.exe'
            PrefixArgs = @()
        }) | Out-Null
    }

    # Windows PowerShell 5.1 rebuilds the native command line before invoking
    # python.exe. Keep this probe on one line and use only Python single-quoted
    # strings so embedded double quotes cannot be stripped during that step.
    $probeScript = "import importlib.util, sys; v=sys.version.split()[0]; required=('nuitka','exiftool','pillow_heif','_pillow_heif','reverse_geocoder'); missing=[name for name in required if importlib.util.find_spec(name) is None]; ok=sys.version_info >= (3, 12) and not missing; print(sys.executable); print(v); raise SystemExit(0 if ok else 'Python 3.12+ with Nuitka, PyExifTool, pillow-heif, and reverse-geocoder installed is required; missing: '+','.join(missing))"
    $attempts = New-Object System.Collections.Generic.List[string]

    foreach ($candidate in $candidates) {
        $resolvedExecutable = Resolve-ExecutablePath -Executable $candidate.Executable
        if (-not $resolvedExecutable) {
            $attempts.Add("$($candidate.Label): executable not found") | Out-Null
            continue
        }
        if (Test-IsWindowsStorePythonAlias -Executable $resolvedExecutable) {
            $attempts.Add("$($candidate.Label): rejected Microsoft Store App Execution Alias $resolvedExecutable") | Out-Null
            continue
        }

        [string[]]$prefixArgs = $candidate.PrefixArgs
        $previousErrorActionPreference = $ErrorActionPreference
        try {
            # A rejected candidate is expected to write to stderr. Do not let
            # Windows PowerShell convert that output into a terminating
            # NativeCommandError; capture it and continue to the next candidate.
            $ErrorActionPreference = 'Continue'
            $probeOutput = @(& $resolvedExecutable @prefixArgs -c $probeScript 2>&1)
            $probeExitCode = $LASTEXITCODE
        }
        finally {
            $ErrorActionPreference = $previousErrorActionPreference
        }
        if ($probeExitCode -eq 0 -and $probeOutput.Count -ge 2) {
            return [pscustomobject]@{
                Executable = $resolvedExecutable
                PrefixArgs = $prefixArgs
                PythonPath = [string]$probeOutput[$probeOutput.Count - 2]
                Version = [string]$probeOutput[$probeOutput.Count - 1]
            }
        }

        $reason = ($probeOutput | ForEach-Object { $_.ToString() }) -join ' '
        if (-not $reason) {
            $reason = "probe exited with code $probeExitCode"
        }
        $attempts.Add("$($candidate.Label): $reason") | Out-Null
    }

    $attemptSummary = $attempts -join [Environment]::NewLine
    throw @"
Unable to locate a usable Python 3.12+ interpreter with Nuitka, PyExifTool, pillow-heif, and reverse-geocoder installed.
$attemptSummary
Create a virtual environment and install Nuitka, or pass an explicit interpreter, for example:
  powershell -ExecutionPolicy Bypass -File scripts\build_nuitka_windows.ps1 -PythonExe "D:\python_code\iPhoto\.venv\Scripts\python.exe"
"@
}

function Sync-NativeRuntime {
    param(
        [Parameter(Mandatory = $true)][string]$SourceDir,
        [Parameter(Mandatory = $true)][string]$DestinationDir
    )

    $requiredFiles = @(
        'osmand_render_helper.exe',
        'osmand_native_widget.dll',
        'OsmAndCore_shared.dll',
        'OsmAndCoreTools_shared.dll'
    )

    foreach ($fileName in $requiredFiles) {
        Assert-Exists (Join-Path $SourceDir $fileName)
    }

    New-Item -ItemType Directory -Force -Path $DestinationDir | Out-Null
    foreach ($fileName in $requiredFiles) {
        Copy-Item -LiteralPath (Join-Path $SourceDir $fileName) -Destination $DestinationDir -Force
    }
    Get-ChildItem -Path $SourceDir -Filter '*.dll' -File | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination $DestinationDir -Force
    }
}

$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $repoRoot
$srcRoot = Join-Path $repoRoot 'src'
$mainScript = Join-Path $srcRoot 'entrypoint.py'
$nativeBuildScript = Join-Path $repoRoot 'tools\osmand_render_helper_native\build_native_widget_msvc.ps1'
$nativeDistDir = Join-Path $repoRoot 'tools\osmand_render_helper_native\dist-msvc'
$extensionBinDir = Join-Path $srcRoot 'maps\tiles\extension\bin'
$defaultIcon = Join-Path $repoRoot 'logo.png'

Assert-Exists $repoRoot
Assert-Exists $srcRoot
Assert-Exists $mainScript
Assert-Exists $nativeBuildScript

if (-not $IconPath) {
    $IconPath = $defaultIcon
}
elseif (-not [IO.Path]::IsPathRooted($IconPath)) {
    $IconPath = Join-Path $repoRoot $IconPath
}
if (-not (Test-Path -LiteralPath $IconPath -PathType Leaf)) {
    throw "Application icon does not exist: $IconPath"
}
$IconPath = (Get-Item -LiteralPath $IconPath).FullName
$iconExtension = [IO.Path]::GetExtension($IconPath)
if ($iconExtension -notin '.png', '.ico') {
    throw "Windows Nuitka icon must be a .png or .ico file: $IconPath"
}

$pythonInvocation = Resolve-BuildPython -RequestedPython $PythonExe -RepositoryRoot $repoRoot
$PythonExe = $pythonInvocation.Executable
[string[]]$pythonPrefixArgs = $pythonInvocation.PrefixArgs

# Resolve the database from the selected build interpreter, rather than relying
# on Nuitka's package-data discovery. The runtime opens this exact relative path.
$geocodingDataResolver = @'
from importlib.util import find_spec
from pathlib import Path

spec = find_spec('reverse_geocoder')
if spec is None or spec.origin is None:
    raise SystemExit('The build interpreter cannot locate reverse_geocoder.')
database = Path(spec.origin).parent / 'rg_cities1000.csv'
if not database.is_file() or database.stat().st_size == 0:
    raise SystemExit(f'Required offline geocoding database is missing or empty: {database}')
print(database.resolve())
'@
$geocodingDataSource = & $PythonExe @pythonPrefixArgs -B -c $geocodingDataResolver
if ($LASTEXITCODE -ne 0) {
    throw 'Cannot resolve the offline geocoding database from the build interpreter.'
}
$geocodingDataSource = [string]$geocodingDataSource
Assert-Exists $geocodingDataSource

if (-not [IO.Path]::IsPathRooted($OutputDir)) {
    $OutputDir = Join-Path $repoRoot $OutputDir
}
New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
$OutputDir = (Get-Item -LiteralPath $OutputDir).FullName
$compilationReport = Join-Path $OutputDir 'nuitka-compilation-report.xml'

& $PythonExe @pythonPrefixArgs (Join-Path $repoRoot 'tools\recognition_packaging.py') environment `
    --require-complete --check-native-inspector --profile $OrtProfile --output (Join-Path $OutputDir 'recognition-dependencies.json')
if ($LASTEXITCODE -ne 0) {
    throw 'Recognition build preflight failed. Check the PyTorch-free venv and native dependency inspector.'
}
$stagedModels = ""
if ($RecognitionModelDir) {
    $stagedModels = Join-Path $OutputDir ('.recognition-models-' + [guid]::NewGuid().ToString())
    & $PythonExe @pythonPrefixArgs (Join-Path $repoRoot 'tools\recognition_packaging.py') stage-models `
        --source $RecognitionModelDir --output $stagedModels
    if ($LASTEXITCODE -ne 0) { throw 'Recognition model staging failed.' }
}

Write-Host "Python interpreter: $($pythonInvocation.PythonPath)"
Write-Host "Python version: $($pythonInvocation.Version)"
Write-Host "Nuitka output directory: $OutputDir"
Write-Host "Application icon: $IconPath"

if ($iconExtension -ieq '.png') {
    $icoPath = Join-Path $OutputDir 'iphotron-build.ico'
    $pngToIcon = @'
from sys import argv

from PIL import Image

with Image.open(argv[1], formats=('PNG',)) as source:
    if min(source.size) < 16:
        raise SystemExit('The application icon must be at least 16 pixels on each side.')
    source.convert('RGBA').save(argv[2], format='ICO')
'@
    & $PythonExe @pythonPrefixArgs -B -c $pngToIcon $IconPath $icoPath
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to convert Windows application icon: $IconPath"
    }
    $IconPath = $icoPath
}

if ($RebuildNativeRuntime) {
    & $nativeBuildScript -BuildType Release -Jobs $Jobs
    if ($LASTEXITCODE -ne 0) {
        throw "Native runtime rebuild failed with exit code $LASTEXITCODE"
    }
}

if ($IncludeOptionalAssets -and -not $SkipNativeRuntimeSync) {
    Assert-Exists $nativeDistDir
    Sync-NativeRuntime -SourceDir $nativeDistDir -DestinationDir $extensionBinDir
    Write-Host "Synced native map runtime into: $extensionBinDir"
}

$arguments = @(
    '-u', '-m', 'nuitka',
    '--standalone',
    '--show-progress',
    "--jobs=$Jobs",
    '--msvc=latest',
    '--lto=yes',
    '--follow-imports',
    '--python-flag=no_site',
    '--enable-plugin=pyside6',
    '--include-qt-plugins=qml,multimedia,platforms,tls',
    "--windows-console-mode=$ConsoleMode",
    '--assume-yes-for-downloads',
    "--report=$compilationReport",
    '--nofollow-import-to=numba',
    '--nofollow-import-to=llvmlite',
    '--nofollow-import-to=albumentations',
    '--nofollow-import-to=albucore',
    '--nofollow-import-to=pydantic',
    '--nofollow-import-to=pydantic_core',
    '--nofollow-import-to=typing_inspection',
    # People only uses InsightFace detection, recognition, and face alignment.
    # Exclude the unused Face3D tree, which can otherwise be discovered from
    # both a shadow source directory and site-packages by Nuitka.
    '--nofollow-import-to=insightface.thirdparty.face3d',
    '--nofollow-import-to=iPhoto.tests',
    '--nofollow-import-to=pytest',
    # Keep dynamically resolved compatibility exports available. Nuitka does
    # not infer the module names assembled by package-level __getattr__ hooks.
    '--include-package=iPhoto',
    '--include-package=maps',
    '--include-package=OpenGL',
    # Cython imports between extensions are not all visible to static analysis.
    # In particular, arraydatatype needs formathandler in the frozen module table.
    '--include-package=OpenGL_accelerate',
    '--include-package=cv2',
    '--include-package=reverse_geocoder',
    # The geocoder reads this offline database relative to its package __file__.
    # Including Python modules alone does not collect the CSV.
    "--include-data-files=$geocodingDataSource=reverse_geocoder/rg_cities1000.csv",
    '--include-package=insightface',
    # PyExifTool is imported indirectly; freeze its Python package explicitly.
    '--include-package=exiftool',
    # pillow-heif is registered through a lazy import, so include both its
    # Python package and native extension explicitly.
    '--include-package=pillow_heif',
    '--include-module=_pillow_heif',
    '--include-package=onnxruntime',
    '--nofollow-import-to=onnxruntime.tools,onnxruntime.quantization,onnxruntime.transformers,onnxruntime.training',
    '--include-package=usearch',
    '--nofollow-import-to=torch,torchvision,torchaudio,triton',
    "--user-package-configuration-file=$(Join-Path $repoRoot 'packaging\recognition.nuitka-package.config.yml')",
    "--output-dir=$OutputDir",
    "--include-data-dir=$(Join-Path $srcRoot 'iPhoto\resources\i18n')=iPhoto/resources/i18n",
    "--include-data-file=$(Join-Path $srcRoot 'iPhoto\pets\model_manifest.json')=iPhoto/pets/model_manifest.json",
    "--include-data-file=$(Join-Path $srcRoot 'iPhoto\recognition\recognition_package.json')=iPhoto/recognition/recognition_package.json",
    "--include-data-dir=$(Join-Path $srcRoot 'iPhoto\schemas')=iPhoto/schemas",
    "--include-data-dir=$(Join-Path $srcRoot 'iPhoto\gui\ui\icon')=iPhoto/gui/ui/icon",
    "--include-data-dir=$(Join-Path $srcRoot 'iPhoto\gui\ui\qml')=iPhoto/gui/ui/qml",
    "--include-data-file=$(Join-Path $srcRoot 'iPhoto\gui\ui\widgets\gl_image_viewer.frag')=iPhoto/gui/ui/widgets/gl_image_viewer.frag",
    "--include-data-file=$(Join-Path $srcRoot 'iPhoto\gui\ui\widgets\gl_image_viewer.vert')=iPhoto/gui/ui/widgets/gl_image_viewer.vert",
    "--include-data-file=$(Join-Path $srcRoot 'iPhoto\gui\ui\widgets\image_viewer_rhi.frag')=iPhoto/gui/ui/widgets/image_viewer_rhi.frag",
    "--include-data-file=$(Join-Path $srcRoot 'iPhoto\gui\ui\widgets\image_viewer_rhi.frag.qsb')=iPhoto/gui/ui/widgets/image_viewer_rhi.frag.qsb",
    "--include-data-file=$(Join-Path $srcRoot 'iPhoto\gui\ui\widgets\image_viewer_rhi.vert')=iPhoto/gui/ui/widgets/image_viewer_rhi.vert",
    "--include-data-file=$(Join-Path $srcRoot 'iPhoto\gui\ui\widgets\image_viewer_rhi.vert.qsb')=iPhoto/gui/ui/widgets/image_viewer_rhi.vert.qsb",
    "--include-data-file=$(Join-Path $srcRoot 'iPhoto\gui\ui\widgets\image_viewer_overlay.frag')=iPhoto/gui/ui/widgets/image_viewer_overlay.frag",
    "--include-data-file=$(Join-Path $srcRoot 'iPhoto\gui\ui\widgets\image_viewer_overlay.frag.qsb')=iPhoto/gui/ui/widgets/image_viewer_overlay.frag.qsb",
    "--include-data-file=$(Join-Path $srcRoot 'iPhoto\gui\ui\widgets\image_viewer_overlay.vert')=iPhoto/gui/ui/widgets/image_viewer_overlay.vert",
    "--include-data-file=$(Join-Path $srcRoot 'iPhoto\gui\ui\widgets\image_viewer_overlay.vert.qsb')=iPhoto/gui/ui/widgets/image_viewer_overlay.vert.qsb",
    "--include-data-file=$(Join-Path $srcRoot 'iPhoto\gui\ui\widgets\video_renderer.frag')=iPhoto/gui/ui/widgets/video_renderer.frag",
    "--include-data-file=$(Join-Path $srcRoot 'iPhoto\gui\ui\widgets\video_renderer.frag.qsb')=iPhoto/gui/ui/widgets/video_renderer.frag.qsb",
    "--include-data-file=$(Join-Path $srcRoot 'iPhoto\gui\ui\widgets\video_renderer.vert')=iPhoto/gui/ui/widgets/video_renderer.vert",
    "--include-data-file=$(Join-Path $srcRoot 'iPhoto\gui\ui\widgets\video_renderer.vert.qsb')=iPhoto/gui/ui/widgets/video_renderer.vert.qsb",
    "--include-data-file=$(Join-Path $srcRoot 'maps\style.json')=maps/style.json",
    "--include-data-file=$(Join-Path $srcRoot 'maps\tiles\metadata.json')=maps/tiles/metadata.json",
    "--include-data-file=$(Join-Path $srcRoot 'maps\tiles\tiles.json')=maps/tiles/tiles.json",
    "--include-data-dir=$(Join-Path $srcRoot 'maps\map_widget\qml')=maps/map_widget/qml"
)

# Low-zoom tiles are required in the base package independently of the extension.
foreach ($zoom in 0..6) {
    $tileSource = Join-Path $srcRoot "maps\tiles\$zoom"
    $arguments += "--include-data-dir=$tileSource=maps/tiles/$zoom"
}

if ($IncludeOptionalAssets) {
    $arguments += "--include-data-dir=$(Join-Path $srcRoot 'maps\tiles\extension')=maps/tiles/extension"
}

if ($stagedModels) {
    $arguments += "--include-data-dir=$stagedModels=extension/models"
}

$arguments += "--windows-icon-from-ico=$IconPath"

$arguments += $mainScript

# Fail before compilation when required application data has not been staged.
foreach ($argument in $arguments) {
    if ($argument -match '^--include-data-(?:file|dir)=(.+)=[^=]+$') {
        Assert-Exists $Matches[1]
    }
}
foreach ($fileName in @('languages.json', 'iPhoto_zh_CN.qm', 'iPhoto_de.qm')) {
    Assert-Exists (Join-Path $srcRoot "iPhoto\resources\i18n\$fileName")
}

$pythonArguments = @($pythonPrefixArgs) + $arguments
$previousPythonPath = $env:PYTHONPATH
$previousUnbuffered = $env:PYTHONUNBUFFERED
try {
    # A shared venv may have an editable install pointing to another checkout.
    $env:PYTHONPATH = $srcRoot
    if ($previousPythonPath) {
        $env:PYTHONPATH += [IO.Path]::PathSeparator + $previousPythonPath
    }
    $env:PYTHONUNBUFFERED = '1'
    # Keep Python strings single-quoted for Windows PowerShell's native argument parsing.
    $sourceProbe = @'
import sys
from pathlib import Path

import iPhoto.bootstrap.startup_profile as startup_profile

expected = Path(sys.argv[1]).resolve()
actual = Path(startup_profile.__file__).resolve()
print(f'Startup profile source: {actual}')
if actual != expected:
    print(f'Build imported a different iPhoto checkout. Expected: {expected}', file=sys.stderr)
    sys.exit(1)
if not callable(getattr(startup_profile, 'configure', None)):
    print('Startup profile has no callable configure export.', file=sys.stderr)
    sys.exit(1)
'@
    & $PythonExe @pythonPrefixArgs -B -c $sourceProbe (Join-Path $srcRoot 'iPhoto\bootstrap\startup_profile.py')
    if ($LASTEXITCODE -ne 0) {
        throw "Build source preflight failed with exit code $LASTEXITCODE. Check the selected interpreter and editable installs."
    }
    $geocodingProbe = @'
from pathlib import Path
import reverse_geocoder

database = Path(reverse_geocoder.__file__).parent / 'rg_cities1000.csv'
if not database.is_file() or database.stat().st_size == 0:
    raise SystemExit(f'Required offline geocoding database is missing or empty: {database}')
# Check before instantiation: the upstream library tries to download missing data.
result = reverse_geocoder.RGeocoder(mode=1, verbose=False).query([(51.5074, -0.1278)])
if not result or not result[0].get('name'):
    raise SystemExit('Offline reverse geocoding preflight returned no place name.')
print(f'Offline geocoding database: {database}')
'@
    & $PythonExe @pythonPrefixArgs -B -c $geocodingProbe
    if ($LASTEXITCODE -ne 0) {
        throw 'Offline reverse geocoding preflight failed. Reinstall reverse-geocoder and its dependencies in the build environment.'
    }
    # Inherit stdout/stderr so Nuitka progress is visible throughout the build.
    & $PythonExe @pythonArguments
    if ($LASTEXITCODE -ne 0) {
        throw "Nuitka build failed with exit code $LASTEXITCODE"
    }
}
finally {
    $env:PYTHONPATH = $previousPythonPath
    $env:PYTHONUNBUFFERED = $previousUnbuffered
}

$builtExecutable = Join-Path $OutputDir 'entrypoint.dist\entrypoint.exe'
Assert-Exists $builtExecutable
$geocodingDatabase = Join-Path $OutputDir 'entrypoint.dist\reverse_geocoder\rg_cities1000.csv'
Assert-Exists $geocodingDatabase
if ((Get-Item -LiteralPath $geocodingDatabase).Length -eq 0) {
    throw "Packaged offline geocoding database is empty: $geocodingDatabase"
}
& $PythonExe @pythonPrefixArgs (Join-Path $repoRoot 'tools\recognition_packaging.py') artifact `
    --profile $OrtProfile --tree (Join-Path $OutputDir 'entrypoint.dist') `
    --nuitka-report $compilationReport --output (Join-Path $OutputDir 'recognition-artifact.json')
if ($LASTEXITCODE -ne 0) { throw 'Recognition standalone contract failed.' }
$manifestTool = Join-Path $repoRoot 'tools\build_manifest.py'
$manifestOutput = Join-Path $OutputDir 'build-manifest.json'
$manifestArguments = @(
    $manifestTool,
    '--root', $repoRoot,
    '--artifact', $builtExecutable,
    '--artifact-tree', (Join-Path $OutputDir 'entrypoint.dist'),
    '--build-driver', $PSCommandPath,
    '--build-flag', 'profile=windows',
    '--build-flag', 'lto=yes',
    '--build-flag', "recognition_runtime=onnx-$OrtProfile",
    '--build-flag', "jobs=$Jobs",
    '--build-flag', "console=$ConsoleMode",
    '--build-flag', "optional_assets=$([bool]$IncludeOptionalAssets)",
    '--native-runtime', $extensionBinDir,
    '--asset', (Join-Path $srcRoot 'maps\tiles'),
    '--asset', (Join-Path $srcRoot 'iPhoto\resources\i18n'),
    '--output', $manifestOutput
)
& $PythonExe @pythonPrefixArgs @manifestArguments
if ($LASTEXITCODE -ne 0) {
    throw "Build manifest generation failed with exit code $LASTEXITCODE"
}
Write-Host "Build manifest: $manifestOutput"
