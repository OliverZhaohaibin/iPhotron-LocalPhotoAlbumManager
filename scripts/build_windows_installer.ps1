param(
    [string]$BuildDir = "build",
    [string]$OutputDir = "dist\installer",
    [string]$IsccPath = "",
    [string]$IconPath = "",
    [string]$ChineseMessagesFile = "scripts\Languages\ChineseSimplified.isl"
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot

function Resolve-RepositoryPath([string]$Value) {
    if (-not [IO.Path]::IsPathRooted($Value)) {
        $Value = Join-Path $repoRoot $Value
    }
    return [IO.Path]::GetFullPath($Value)
}

$BuildDir = Resolve-RepositoryPath $BuildDir
$OutputDir = Resolve-RepositoryPath $OutputDir
$standaloneDir = Join-Path $BuildDir 'entrypoint.dist'
if (-not (Test-Path -LiteralPath (Join-Path $standaloneDir 'entrypoint.exe') -PathType Leaf)) {
    throw "Standalone executable missing in $standaloneDir. Run scripts\build_nuitka_windows.ps1 first."
}

# The project uses a literal, single-line PEP 621 version. Refuse ambiguous input.
$metadata = Get-Content -LiteralPath (Join-Path $repoRoot 'pyproject.toml') -Raw
$projectSection = [regex]::Match($metadata, '(?ms)^\[project\]\s*\r?\n(.*?)(?=^\[|\z)')
$versions = [regex]::Matches($projectSection.Groups[1].Value, '(?m)^\s*version\s*=\s*"([0-9]+(?:\.[0-9]+){1,3})"\s*$')
if ($versions.Count -ne 1) {
    throw 'Expected one numeric project.version in pyproject.toml.'
}
$version = $versions[0].Groups[1].Value

if (-not $IsccPath) {
    $compiler = Get-Command 'ISCC.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($compiler) {
        $IsccPath = $compiler.Source
    }
    else {
        foreach ($programDir in @(${env:ProgramFiles(x86)}, $env:ProgramFiles)) {
            if ($programDir) {
                $candidate = Join-Path $programDir 'Inno Setup 6\ISCC.exe'
                if (Test-Path -LiteralPath $candidate -PathType Leaf) {
                    $IsccPath = $candidate
                    break
                }
            }
        }
    }
}
if (-not $IsccPath -or -not (Test-Path -LiteralPath $IsccPath -PathType Leaf)) {
    throw 'Inno Setup 6.5+ compiler not found. Install it or pass -IsccPath with the full path to ISCC.exe.'
}

$compilerArguments = @(
    "/DMyAppVersion=$version",
    "/DStandaloneDir=$standaloneDir",
    "/DInstallerOutputDir=$OutputDir"
)
if (-not $IconPath) {
    $generatedIcon = Join-Path $BuildDir 'iphotron-build.ico'
    if (Test-Path -LiteralPath $generatedIcon -PathType Leaf) {
        $IconPath = $generatedIcon
    }
}
foreach ($optionalFile in @(
    @{ Value = $IconPath; Define = 'SetupIconPath' },
    @{ Value = $ChineseMessagesFile; Define = 'ChineseMessagesFile' }
)) {
    if ($optionalFile.Value) {
        $resolvedFile = Resolve-RepositoryPath $optionalFile.Value
        if (-not (Test-Path -LiteralPath $resolvedFile -PathType Leaf)) {
            throw "Installer resource missing: $resolvedFile"
        }
        $compilerArguments += "/D$($optionalFile.Define)=$resolvedFile"
    }
}
$compilerArguments += Join-Path $PSScriptRoot 'windows_installer.iss'
Write-Host "Building iPhotron $version installer from $standaloneDir"
& $IsccPath @compilerArguments
if ($LASTEXITCODE -ne 0) {
    throw "Inno Setup compilation failed (exit $LASTEXITCODE)."
}
$installer = Join-Path $OutputDir "iPhotron-$version-windows-x64-setup.exe"
if (-not (Test-Path -LiteralPath $installer -PathType Leaf)) {
    throw "Compiler succeeded but installer is missing: $installer"
}
Write-Host "Installer: $installer"
