#define MyAppName "Video Automation"
#define MyAppVersion GetEnv("VIDEO_AUTOMATION_INSTALLER_VERSION")
#if MyAppVersion == ""
  #define MyAppVersion "0.1.0"
#endif
#define MyAppPublisher "Video Automation"
#define MyAppExeName "VideoAutomationStandard.exe"
#define MySourceDir "..\dist\VideoAutomationStandard"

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

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: unchecked

[InstallDelete]
; Standard packages up to v0.2.26 shipped VideoAutomationLite.exe and DESKTOP_LITE_README.md.
; Remove them on upgrade; the shortcuts below are rewritten to point at the renamed executable.
Type: files; Name: "{app}\VideoAutomationLite.exe"
Type: files; Name: "{app}\DESKTOP_LITE_README.md"

[Files]
Source: "{#MySourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs; Excludes: ".env,.env.*,input\*,processing\*,logs\*,logs-runtime\*,*.log,desktop_app_error.log"

[Icons]
Name: "{group}\Video Automation"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\Video Automation"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch Video Automation"; Flags: nowait postinstall skipifsilent
