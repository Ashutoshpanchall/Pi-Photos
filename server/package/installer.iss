; Inno Setup script for PiPhotos Windows Desktop & Self-Hosted Vault Server
; Produces PiPhotos-Server-Setup.exe bundling the PyInstaller one-folder PiPhotos.exe distribution.

#define MyAppName "PiPhotos"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "PiPhotos"
#define MyAppExeName "PiPhotos.exe"
#define MyDistDir "..\dist\PiPhotos"

[Setup]
AppId={{8E92D64A-4B53-4E9B-83A1-7D52F9A4E100}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog commandline
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
DisableProgramGroupPage=yes
OutputDir=..\dist
OutputBaseFilename=PiPhotos-Server-Setup
SetupIconFile=piphotos.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no
AppMutex=Local\PiPhotosDesktop,Global\PiPhotosDesktop

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "autostart"; Description: "Launch PiPhotos minimized to tray when signing in to Windows"; GroupDescription: "Startup Options"

[Files]
Source: "{#MyDistDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon; IconFilename: "{app}\{#MyAppExeName}"

[Registry]
; Clean per-user Windows login autostart (uses HKCU, never deletes user photos/config on uninstall)
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "PiPhotosDesktop"; ValueData: """{app}\{#MyAppExeName}"" --tray"; Flags: uninsdeletevalue; Tasks: autostart

[Run]
; Clean up legacy Scheduled Task if present and authorized, without deleting %LOCALAPPDATA%\PiPhotos data
Filename: "schtasks.exe"; Parameters: "/End /TN ""PiPhotos Server"""; Flags: runhidden waituntilterminated skipifdoesntexist; Check: IsAdminInstallMode
Filename: "schtasks.exe"; Parameters: "/Change /TN ""PiPhotos Server"" /DISABLE"; Flags: runhidden waituntilterminated skipifdoesntexist; Check: IsAdminInstallMode
; Add Windows Defender Firewall rule for private LAN phone backups when installing elevated
Filename: "netsh.exe"; Parameters: "advfirewall firewall delete rule name=""PiPhotos Desktop"""; Flags: runhidden waituntilterminated; Check: IsAdminInstallMode
Filename: "netsh.exe"; Parameters: "advfirewall firewall add rule name=""PiPhotos Desktop"" dir=in action=allow program=""{app}\{#MyAppExeName}"" enable=yes profile=private,domain"; Flags: runhidden waituntilterminated; Check: IsAdminInstallMode
; Launch non-elevated desktop app immediately on finish
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent runasoriginaluser

[UninstallRun]
Filename: "netsh.exe"; Parameters: "advfirewall firewall delete rule name=""PiPhotos Desktop"""; Flags: runhidden waituntilterminated; Check: IsAdminInstallMode; RunOnceId: "RemoveFirewallRule"

[Code]
function HasWebView2Runtime(): Boolean;
var
  Ver: String;
begin
  Result :=
    RegQueryStringValue(HKLM, 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', Ver) or
    RegQueryStringValue(HKCU, 'Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', Ver) or
    RegQueryStringValue(HKLM, 'SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', Ver);
end;

function InitializeSetup(): Boolean;
begin
  Result := True;
  if not HasWebView2Runtime() then
  begin
    if MsgBox(
      'Microsoft Edge WebView2 Runtime was not detected on this PC. ' +
      'PiPhotos Desktop uses Windows WebView2 to display your photo vault.' + #13#10 + #13#10 +
      'Continue installation anyway?',
      mbConfirmation, MB_YESNO
    ) = IDNO then
    begin
      Result := False;
    end;
  end;
end;
