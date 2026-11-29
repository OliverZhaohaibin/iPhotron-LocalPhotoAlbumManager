; Windows installer for the maintained Nuitka standalone build.
; Use build_windows_installer.ps1 to read the version from pyproject.toml.
#define ProjectRoot SourcePath + "\.."
#define MyAppName "iPhotron"
#define MyAppURL "https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager"
#define MyAppExeName "entrypoint.exe"
#ifndef MyAppVersion
  #error MyAppVersion is required. Run scripts\build_windows_installer.ps1.
#endif
#ifndef StandaloneDir
  #define StandaloneDir ProjectRoot + "\build\entrypoint.dist"
#endif
#ifndef ChineseMessagesFile
  #define ChineseMessagesFile SourcePath + "\Languages\ChineseSimplified.isl"
#endif
#ifndef InstallerOutputDir
  #define InstallerOutputDir ProjectRoot + "\dist\installer"
#endif
#if !FileExists(StandaloneDir + "\" + MyAppExeName)
  #error Standalone executable is missing. Build with build_nuitka_windows.ps1 first.
#endif

[Setup]
; Preserve the personal installer's identity so existing installs upgrade in place.
AppId={{EDABED0E-8055-45E6-9841-2A1FFA1C0573}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher=OliverZhaohaibin
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
; Keep the historical directory; Inno also remembers an existing installation.
DefaultDirName={autopf}\iPhoto
UninstallDisplayIcon={app}\{#MyAppExeName}
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
PrivilegesRequired=admin
DisableProgramGroupPage=yes
LicenseFile={#ProjectRoot}\LICENSE
OutputDir={#InstallerOutputDir}
OutputBaseFilename=iPhotron-{#MyAppVersion}-windows-x64-setup
#ifdef SetupIconPath
SetupIconFile={#SetupIconPath}
#endif
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ShowLanguageDialog=yes
LanguageDetectionMethod=none
UsePreviousLanguage=no
SetupLogging=yes
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
Name: "chinesesimp"; MessagesFile: "{#ChineseMessagesFile}"; LicenseFile: "{#SourcePath}\Languages\License.zh-CN.txt"
Name: "german"; MessagesFile: "compiler:Languages\German.isl"; LicenseFile: "{#SourcePath}\Languages\License.de.txt"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
; Copy the complete standalone tree, including native DLLs, QSBs and catalogs.
Source: "{#StandaloneDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent runasoriginaluser

; Extension installation/recovery is owned by the app. Never remove the user's
; libraries, settings or managed extensions during upgrade or uninstall.
; .ipo files are edit sidecars; the GUI has no shell-open sidecar entry point.
