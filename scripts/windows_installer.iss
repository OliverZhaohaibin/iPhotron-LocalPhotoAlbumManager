; Windows installer for the maintained Nuitka standalone build.
; Use build_windows_installer.ps1 to read the version from pyproject.toml.
#define ProjectRoot SourcePath + "\.."
#define MyAppName "iPhotron"
#define MyAppURL "https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager"
#define MyAppExeName "entrypoint.exe"
#define RecognitionArchive "iphotron-recognition-models-v2.zip"
#define RecognitionURL "https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/People%26Pets-models-v2/iphotron-recognition-models-v2.zip"
#define RecognitionSHA256 "a8ac03fb0b60b44c6187defadf3311c08440a7a306cc4b9bee10b0f1cb2b8d5c"
#define RecognitionExpandedSize 108116480
#define MapsArchive "extension.zip"
#define MapsURL "https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/v5.0.0/extension.zip"
#define MapsSHA256 "bebc4885c8c96c82f5701c5ffc6bb064ae53b6e9c42e523abdfe1c6d945506b8"
; An initial space/progress estimate; Inno adjusts it while extracting the ZIP.
#define MapsExpandedSize 1077841856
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
UsePreviousAppDir=yes
DisableDirPage=no
AlwaysShowDirOnReadyPage=yes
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
ArchiveExtraction=full
WizardStyle=modern
WizardSizePercent=120,120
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
Name: "downloadmapextension"; Description: "{cm:MapTask}"; GroupDescription: "{cm:OptionalDownloads}"; Flags: unchecked
Name: "downloadrecognition"; Description: "{cm:RecognitionTask}"; GroupDescription: "{cm:OptionalDownloads}"; Flags: unchecked

[Files]
; InitializeWizard reads these before the wizard is visible. Keep them first
; and outside the large solid-compressed application stream.
Source: "{#ProjectRoot}\docs\picture\without_extension.png"; Flags: dontcopy noencryption nocompression
Source: "{#ProjectRoot}\docs\picture\maps_extension.png"; Flags: dontcopy noencryption nocompression
; Copy the complete standalone tree, including native DLLs, QSBs and catalogs.
Source: "{#StandaloneDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; These are immutable package fallbacks shared by all Windows users. Never
; write an elevated Setup account's LocalAppData or touch managed user installs.
; ZIPs are verified before extraction; Inno owns errors and uninstall tracking.
Source: "{#RecognitionURL}"; DestDir: "{app}\extension\models"; DestName: "{#RecognitionArchive}"; ExternalSize: {#RecognitionExpandedSize}; Hash: "{#RecognitionSHA256}"; Flags: external download extractarchive ignoreversion recursesubdirs createallsubdirs; Tasks: downloadrecognition
; The map ZIP already contains its top-level extension/ directory.
Source: "{#MapsURL}"; DestDir: "{app}\maps\tiles"; DestName: "{#MapsArchive}"; ExternalSize: {#MapsExpandedSize}; Hash: "{#MapsSHA256}"; Flags: external download extractarchive ignoreversion recursesubdirs createallsubdirs; Tasks: downloadmapextension

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent runasoriginaluser; Check: CanLaunchApplication

; Managed extension installation/recovery is owned by the app. Never remove the
; user's libraries, settings or managed extensions during upgrade or uninstall.
; .ipo files are edit sidecars; the GUI has no shell-open sidecar entry point.

[CustomMessages]
english.OptionalDownloads=Optional downloads (available to all Windows users):
english.MapTask=Download and install the map extension (~514 MB)
english.RecognitionTask=Download and install People & Pets v2 models (~96 MB)
english.MapPreview=Map extension preview
english.MapComparison=The optional extension adds detailed roads, labels, and offline map data.
english.WithoutExtension=Without extension
english.WithExtension=With extension
english.GitHubNotice=Optional packages are downloaded from GitHub. If a download fails, check your proxy or VPN, or deselect it and install it later from Settings.
english.OptionalInstallFailed=iPhotron was installed, but a selected optional package is incomplete. Automatic launch is disabled. Run Setup again to retry, or install the package from Settings after opening iPhotron.
english.OptionalInstallFailedHeading=Optional package installation incomplete
english.RecognitionVerifyFailed=People & Pets model verification failed.
english.MapVerifyFailed=Map extension verification failed.
english.UpgradeNotice=An existing iPhotron installation was found. Replace application files in %2 with version %1? Choose No to select an installation folder instead. Your photo libraries and settings will be kept.

chinesesimp.OptionalDownloads=可选下载（供所有 Windows 用户使用）：
chinesesimp.MapTask=下载并安装地图扩展（约 514 MB）
chinesesimp.RecognitionTask=下载并安装人物与宠物 v2 模型（约 96 MB）
chinesesimp.MapPreview=地图扩展预览
chinesesimp.MapComparison=可选扩展提供详细道路、标签和离线地图数据。
chinesesimp.WithoutExtension=未安装扩展
chinesesimp.WithExtension=已安装扩展
chinesesimp.GitHubNotice=可选包从 GitHub 下载。下载失败时，请检查代理或 VPN，或取消勾选并稍后从应用设置中安装。
chinesesimp.OptionalInstallFailed=iPhotron 已安装，但选中的可选包不完整。已禁用自动启动。请重新运行安装程序重试，或打开 iPhotron 后从设置中安装该包。
chinesesimp.OptionalInstallFailedHeading=可选包安装未完成
chinesesimp.RecognitionVerifyFailed=人物与宠物模型校验失败。
chinesesimp.MapVerifyFailed=地图扩展校验失败。
chinesesimp.UpgradeNotice=检测到已有 iPhotron 安装。是否使用版本 %1 覆盖安装到 %2？选择“否”可改为选择安装位置。照片图库和设置将保留。

german.OptionalDownloads=Optionale Downloads (für alle Windows-Benutzer verfügbar):
german.MapTask=Kartenerweiterung herunterladen und installieren (ca. 514 MB)
german.RecognitionTask=V2-Modelle für Personen und Haustiere herunterladen und installieren (ca. 96 MB)
german.MapPreview=Vorschau der Kartenerweiterung
german.MapComparison=Die optionale Erweiterung bietet detaillierte Straßen, Beschriftungen und Offline-Kartendaten.
german.WithoutExtension=Ohne Erweiterung
german.WithExtension=Mit Erweiterung
german.GitHubNotice=Optionale Pakete werden von GitHub heruntergeladen. Prüfen Sie bei einem Fehler Ihren Proxy oder Ihr VPN, oder wählen Sie den Download ab und installieren Sie das Paket später über die Einstellungen.
german.OptionalInstallFailed=iPhotron wurde installiert, aber ein ausgewähltes optionales Paket ist unvollständig. Der automatische Start ist deaktiviert. Führen Sie Setup erneut aus oder installieren Sie das Paket nach dem Öffnen von iPhotron über die Einstellungen.
german.OptionalInstallFailedHeading=Installation optionaler Pakete unvollständig
german.RecognitionVerifyFailed=Die Prüfung der Personen- und Haustiermodelle ist fehlgeschlagen.
german.MapVerifyFailed=Die Prüfung der Kartenerweiterung ist fehlgeschlagen.
german.UpgradeNotice=Eine vorhandene iPhotron-Installation wurde gefunden. Sollen die Anwendungsdateien in %2 durch Version %1 ersetzt werden? Wählen Sie Nein, um stattdessen einen Installationsordner auszuwählen. Ihre Fotobibliotheken und Einstellungen bleiben erhalten.

[Code]
var
  OptionalInstallFailed: Boolean;
  OverwriteExistingInstallation: Boolean;
  MapPreviewTitle, MapPreviewText, DownloadNotice: TNewStaticText;
  WithoutLabel, WithLabel: TNewStaticText;
  WithoutImage, WithImage: TBitmapImage;

function HasExistingInstallation(): Boolean;
var
  UninstallKey: string;
begin
  // Derive the key from the actual AppId, including its escaped opening brace.
  UninstallKey := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\' +
    ExpandConstant('{#SetupSetting("AppId")}_is1');
  Result := RegKeyExists(HKLM32, UninstallKey) or RegKeyExists(HKCU32, UninstallKey);
  if IsWin64 then
    Result := Result or RegKeyExists(HKLM64, UninstallKey) or RegKeyExists(HKCU64, UninstallKey);
end;

procedure ShowUpgradeNotice;
begin
  if not HasExistingInstallation() then Exit;
  Log('Existing iPhotron installation detected; selected version: {#MyAppVersion}');
  if WizardSilent then
  begin
    OverwriteExistingInstallation := True;
    Exit;
  end;
  OverwriteExistingInstallation := SuppressibleMsgBox(
    FmtMessage(CustomMessage('UpgradeNotice'), ['{#MyAppVersion}', WizardDirValue]),
    mbConfirmation, MB_YESNO or MB_DEFBUTTON2, IDNO) = IDYES;
  if OverwriteExistingInstallation then
    Log('Existing installation overwrite accepted.')
  else
    Log('Overwrite declined; continuing to installation folder selection.');
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  // Declining the overwrite keeps the normal destination page available.
  Result := (PageID = wpSelectDir) and OverwriteExistingInstallation;
end;

function CanLaunchApplication(): Boolean;
begin
  Result := not OptionalInstallFailed;
end;

function ValidateRecognitionModels(const Root: string): Boolean;
begin
  Result := False;
  if not FileExists(Root + '\manifest.json') then Exit;
  Result :=
    (GetSHA256OfFile(Root + '\buffalo_s\det_500m.onnx') = '5e4447f50245bbd7966bd6c0fa52938c61474a04ec7def48753668a9d8b4ea3a') and
    (GetSHA256OfFile(Root + '\buffalo_s\w600k_mbf.onnx') = '9cc6e4a75f0e2bf0b1aed94578f144d15175f357bdc05e815e5c4a02b319eb4f') and
    (GetSHA256OfFile(Root + '\pets\detector\yolox_nano_coco.onnx') = 'c789161ed43c8269fcd4e67c67eeeb4e80c622da2eb296a20bc6007bd18a0b7d') and
    (GetSHA256OfFile(Root + '\pets\embedding\dinov2_vits14\dinov2_vits14.onnx') = '51f35f4a30a06dfa789eef2df2dcb82ecf0d8b071a3b88ce32dc9686819f452e') and
    (GetSHA256OfFile(Root + '\pets\embedding\dinov2_vits14\dinov2_vits14.onnx.metadata.json') = '7e034294ff8b563f9508fb0f6c693ad4be674c6bae84d2f63051d9b96307c579');
end;

function ValidateMapExtension(const Root: string): Boolean;
begin
  Result := FileExists(Root + '\World_basemap_2.obf') and
    FileExists(Root + '\search\geonames.sqlite3') and
    (FileExists(Root + '\bin\osmand_render_helper.exe') or
     FileExists(Root + '\bin\osmand_render_helper_sdk.exe')) and
    FileExists(Root + '\bin\osmand_native_widget.dll') and
    FileExists(Root + '\bin\OsmAndCore_shared.dll') and
    FileExists(Root + '\bin\OsmAndCoreTools_shared.dll') and
    FileExists(Root + '\bin\Qt6Core.dll') and
    FileExists(Root + '\rendering_styles\snowmobile.render.xml');
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep <> ssPostInstall then Exit;
  if WizardIsTaskSelected('downloadrecognition') then
  begin
    try
      if not ValidateRecognitionModels(ExpandConstant('{app}\extension\models')) then
        RaiseException(CustomMessage('RecognitionVerifyFailed'));
      Log('People & Pets bundled models installed and verified successfully.');
    except
      OptionalInstallFailed := True;
      Log('People & Pets bundled model installation failed: ' + GetExceptionMessage);
    end;
  end;
  if WizardIsTaskSelected('downloadmapextension') then
  begin
    try
      if not ValidateMapExtension(ExpandConstant('{app}\maps\tiles\extension')) then
        RaiseException(CustomMessage('MapVerifyFailed'));
      Log('Bundled map extension installed and verified successfully.');
    except
      OptionalInstallFailed := True;
      Log('Bundled map extension installation failed: ' + GetExceptionMessage);
    end;
  end;
end;

function GetCustomSetupExitCode(): Integer;
begin
  if OptionalInstallFailed then Result := 1 else Result := 0;
end;

procedure LayoutMapPreview;
var
  TasksHeight, ItemIndex, ItemHeight, ContentWidth, Gap: Integer;
  ImageWidth, ImageHeight, ImageTop, AvailableHeight, ImageLeft: Integer;
begin
  TasksHeight := ScaleY(4);
  for ItemIndex := 0 to WizardForm.TasksList.Items.Count - 1 do
  begin
    ItemHeight := SendMessage(WizardForm.TasksList.Handle, $01A1, ItemIndex, 0);
    if ItemHeight < WizardForm.TasksList.MinItemHeight then
      ItemHeight := WizardForm.TasksList.MinItemHeight;
    TasksHeight := TasksHeight + ItemHeight;
  end;
  WizardForm.TasksList.Height := TasksHeight;
  ContentWidth := WizardForm.SelectTasksPage.Width - WizardForm.TasksList.Left * 2;
  MapPreviewTitle.Left := WizardForm.TasksList.Left;
  MapPreviewTitle.Top := WizardForm.TasksList.Top + TasksHeight + ScaleY(8);
  MapPreviewText.Left := WizardForm.TasksList.Left;
  MapPreviewText.Top := MapPreviewTitle.Top + MapPreviewTitle.Height + ScaleY(4);
  MapPreviewText.Width := ContentWidth;
  MapPreviewText.AdjustHeight;
  DownloadNotice.Left := WizardForm.TasksList.Left;
  DownloadNotice.Width := ContentWidth;
  DownloadNotice.AdjustHeight;
  DownloadNotice.Top := WizardForm.SelectTasksPage.Height - DownloadNotice.Height;
  WithoutLabel.Top := MapPreviewText.Top + MapPreviewText.Height + ScaleY(4);
  WithLabel.Top := WithoutLabel.Top;
  ImageTop := WithoutLabel.Top + WithoutLabel.Height + ScaleY(4);
  Gap := ScaleX(16);
  ImageWidth := (ContentWidth - Gap) div 2;
  ImageHeight := (ImageWidth * 1182) div 1899;
  AvailableHeight := DownloadNotice.Top - ImageTop - ScaleY(8);
  if ImageHeight > AvailableHeight then
  begin
    ImageHeight := AvailableHeight;
    ImageWidth := (ImageHeight * 1899) div 1182;
  end;
  // Hide the preview images if translated text leaves no usable image area.
  WithoutImage.Visible := ImageHeight > ScaleY(24);
  WithImage.Visible := WithoutImage.Visible;
  WithoutLabel.Visible := WithoutImage.Visible;
  WithLabel.Visible := WithoutImage.Visible;
  if not WithoutImage.Visible then Exit;
  ImageLeft := WizardForm.TasksList.Left + (ContentWidth - ImageWidth * 2 - Gap) div 2;
  WithoutLabel.Left := ImageLeft;
  WithLabel.Left := ImageLeft + ImageWidth + Gap;
  WithoutImage.SetBounds(ImageLeft, ImageTop, ImageWidth, ImageHeight);
  WithImage.SetBounds(ImageLeft + ImageWidth + Gap, ImageTop, ImageWidth, ImageHeight);
end;

procedure InitializeWizard;
begin
  // The language has been selected before the localized wizard is initialized.
  ShowUpgradeNotice;
  Log('Initializing installation wizard preview resources.');
  WizardForm.TasksList.MinItemHeight := ScaleY(24);
  WizardForm.TasksList.Offset := ScaleX(12);
  WizardForm.RunList.MinItemHeight := ScaleY(24);
  WizardForm.RunList.Offset := ScaleX(12);
  MapPreviewTitle := TNewStaticText.Create(WizardForm);
  MapPreviewTitle.Parent := WizardForm.SelectTasksPage;
  MapPreviewTitle.Caption := CustomMessage('MapPreview');
  MapPreviewText := TNewStaticText.Create(WizardForm);
  MapPreviewText.Parent := WizardForm.SelectTasksPage;
  MapPreviewText.AutoSize := False;
  MapPreviewText.WordWrap := True;
  MapPreviewText.Caption := CustomMessage('MapComparison');
  DownloadNotice := TNewStaticText.Create(WizardForm);
  DownloadNotice.Parent := WizardForm.SelectTasksPage;
  DownloadNotice.AutoSize := False;
  DownloadNotice.WordWrap := True;
  DownloadNotice.Caption := CustomMessage('GitHubNotice');
  WithoutLabel := TNewStaticText.Create(WizardForm);
  WithoutLabel.Parent := WizardForm.SelectTasksPage;
  WithoutLabel.Caption := CustomMessage('WithoutExtension');
  WithLabel := TNewStaticText.Create(WizardForm);
  WithLabel.Parent := WizardForm.SelectTasksPage;
  WithLabel.Caption := CustomMessage('WithExtension');
  ExtractTemporaryFile('without_extension.png');
  ExtractTemporaryFile('maps_extension.png');
  WithoutImage := TBitmapImage.Create(WizardForm);
  WithoutImage.Parent := WizardForm.SelectTasksPage;
  WithoutImage.Stretch := True;
  WithoutImage.PngImage.LoadFromFile(ExpandConstant('{tmp}\without_extension.png'));
  WithImage := TBitmapImage.Create(WizardForm);
  WithImage.Parent := WizardForm.SelectTasksPage;
  WithImage.Stretch := True;
  WithImage.PngImage.LoadFromFile(ExpandConstant('{tmp}\maps_extension.png'));
  Log('Installation wizard preview resources ready.');
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if CurPageID = wpSelectTasks then LayoutMapPreview;
  if (CurPageID = wpFinished) and OptionalInstallFailed then
  begin
    WizardForm.FinishedHeadingLabel.Caption := CustomMessage('OptionalInstallFailedHeading');
    WizardForm.FinishedLabel.Caption := CustomMessage('OptionalInstallFailed');
    if WizardForm.RunList.Items.Count > 0 then WizardForm.RunList.Checked[0] := False;
    WizardForm.RunList.Enabled := False;
  end;
end;
