#define MyAppName "Video Automation"
#define MyAppVersion GetEnv("VIDEO_AUTOMATION_INSTALLER_VERSION")
#if MyAppVersion == ""
  #define MyAppVersion "0.1.0"
#endif
#define MyAppPublisher "Video Automation"
#define MyAppExeName "VideoAutomationStandard.exe"
#define MyFinishedLabel "Setup has installed [name].%n%nOpen Health before your first job. CPU transcription can take longer than the video. See README_DESKTOP.md for GPU setup.%n%n首次处理前请打开「健康检查」。CPU 转写耗时可能超过视频时长，GPU 设置见 README_DESKTOP.md。"
#define MySourceDir "..\dist\VideoAutomationStandard"
#if !FileExists(AddBackslash(SourcePath) + MySourceDir + "\README_DESKTOP.md")
  #error The bundle has no README_DESKTOP.md. Build with tools\build_installer.ps1, which renders the guide first.
#endif

[Setup]
; Keep this AppId: installs of the VideoAutomationLite-named Standard packages (v0.2.26 and earlier)
; upgrade in place only while it stays the same.
AppId={{B342CFB7-DC9D-4E3C-9D40-5B4E13DB1197}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\Video Automation
DefaultGroupName=Video Automation
DisableProgramGroupPage=yes
OutputDir=..\dist\installers
OutputBaseFilename=VideoAutomationStandard-Setup-{#MyAppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
UninstallDisplayIcon={app}\{#MyAppExeName}
SetupLogging=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Messages]
FinishedLabel={#MyFinishedLabel}
FinishedLabelNoIcons={#MyFinishedLabel}

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: unchecked

[Files]
Source: "{#MySourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs; Excludes: ".env,.env.*,input\*,processing\*,logs\*,logs-runtime\*,*.log,desktop_app_error.log,\README_DESKTOP.md"
; The guide is installed last: rollback does not restore overwritten files, so an interrupted upgrade
; keeps the guide that matches the executable it leaves behind.
Source: "{#MySourceDir}\README_DESKTOP.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\Video Automation"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\Video Automation"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch Video Automation"; Flags: nowait postinstall skipifsilent

[Code]
// Standard packages up to v0.2.26 shipped VideoAutomationLite.exe and DESKTOP_LITE_README.md.
// Remove them only after the upgrade has finished, when the files are in place and the
// shortcuts point to {#MyAppExeName}. If setup is cancelled or fails before that point,
// the old executable and the shortcuts that still use it are left untouched.
procedure RemoveObsoleteFile(const FileName: String);
var
  Path: String;
begin
  Path := ExpandConstant('{app}\' + FileName);
  if FileExists(Path) then
  begin
    if DeleteFile(Path) then
      Log('Removed obsolete file: ' + Path)
    else
      Log('Could not remove obsolete file: ' + Path);
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    RemoveObsoleteFile('VideoAutomationLite.exe');
    RemoveObsoleteFile('DESKTOP_LITE_README.md');
  end;
end;
