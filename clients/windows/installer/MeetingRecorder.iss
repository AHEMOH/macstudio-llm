; Meeting Recorder — Windows installer (Inno Setup 6). Built by ..\build-installer.ps1, which
; publishes the self-contained app into ..\dist\app first and passes /DAppVersion=<x.y.z>.
; Per-user install (no admin rights): %LOCALAPPDATA%\Programs\MeetingRecorder.

#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppId={{6C3E2A54-7B1F-4E7D-9F3A-5B2E8D1C4A90}
AppName=Meeting Recorder
AppVersion={#AppVersion}
AppVerName=Meeting Recorder {#AppVersion}
AppPublisher=MacStudio LLM
DefaultDirName={localappdata}\Programs\MeetingRecorder
DefaultGroupName=Meeting Recorder
DisableProgramGroupPage=yes
DisableDirPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=MeetingRecorder-Setup-{#AppVersion}
SetupIconFile=..\MeetingRecorder\app.ico
UninstallDisplayIcon={app}\MeetingRecorder.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; a running copy (tray app, no window) is closed by PrepareToInstall below and started again
; at the end — no "please close the application" dialog
CloseApplications=no

[Languages]
Name: "en"; MessagesFile: "compiler:Default.isl"
Name: "de"; MessagesFile: "compiler:Languages\German.isl"

[CustomMessages]
en.AutoStart=Start Meeting Recorder automatically with Windows
de.AutoStart=Meeting Recorder automatisch mit Windows starten
en.ServerTitle=Meeting service
de.ServerTitle=Meeting-Dienst
en.ServerHint=Address of the meeting service on the Mac Studio (recordings are sent there).
de.ServerHint=Adresse des Meeting-Dienstes auf dem Mac Studio (dorthin werden die Aufnahmen gesendet).
en.ServerLabel=Server address:
de.ServerLabel=Server-Adresse:

[Tasks]
Name: "autostart"; Description: "{cm:AutoStart}"
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\dist\app\MeetingRecorder.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\Meeting Recorder"; Filename: "{app}\MeetingRecorder.exe"
Name: "{group}\Uninstall Meeting Recorder"; Filename: "{uninstallexe}"
Name: "{userdesktop}\Meeting Recorder"; Filename: "{app}\MeetingRecorder.exe"; Tasks: desktopicon

[Registry]
; same value the app's own "Start with Windows" menu item uses
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "MeetingRecorder"; ValueData: """{app}\MeetingRecorder.exe"""; Tasks: autostart; Flags: uninsdeletevalue

[Run]
; interactive: a ticked "Launch" checkbox; silent (/VERYSILENT, e.g. updates): started again if it was running
Filename: "{app}\MeetingRecorder.exe"; Description: "{cm:LaunchProgram,Meeting Recorder}"; Flags: nowait postinstall skipifsilent
Filename: "{app}\MeetingRecorder.exe"; Flags: nowait; Check: WasRunningAndSilent

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM MeetingRecorder.exe"; Flags: runhidden; RunOnceId: "StopApp"

[UninstallDelete]
; the app may have added the Run value itself
Type: files; Name: "{app}\MeetingRecorder.exe"

[Code]
var
  ServerPage: TInputQueryWizardPage;
  WasRunning: Boolean;

{ close a running copy before the files are replaced (a recording in progress loses at most
  its last few seconds; queued chunks stay on disk and are sent by the new version) }
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
begin
  Result := '';
  WasRunning := Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM MeetingRecorder.exe', '', SW_HIDE,
                     ewWaitUntilTerminated, Code) and (Code = 0);
  if WasRunning then Sleep(800);
end;

function WasRunningAndSilent(): Boolean;
begin
  Result := WasRunning and WizardSilent();
end;

function ConfigFile(): String;
begin
  Result := ExpandConstant('{userappdata}\MeetingRecorder\config.json');
end;

{ the server address from an existing config.json (simple text search, no JSON parser) }
function ExistingServer(): String;
var
  S: AnsiString;
  P, Q: Integer;
begin
  Result := '';
  if LoadStringFromFile(ConfigFile(), S) then
  begin
    P := Pos('"Server": "', S);
    if P > 0 then
    begin
      S := Copy(S, P + 11, 300);
      Q := Pos('"', S);
      if Q > 1 then Result := Copy(S, 1, Q - 1);
    end;
  end;
end;

procedure InitializeWizard();
var
  Current: String;
begin
  ServerPage := CreateInputQueryPage(wpSelectTasks, CustomMessage('ServerTitle'), CustomMessage('ServerHint'), '');
  ServerPage.Add(CustomMessage('ServerLabel'), False);
  Current := ExistingServer();
  if Current = '' then Current := 'http://mac.home.arpa:8765';
  ServerPage.Values[0] := Current;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Server, S: String;
  Lines: TArrayOfString;
  I: Integer;
begin
  if CurStep <> ssPostInstall then Exit;
  Server := Trim(ServerPage.Values[0]);
  while (Length(Server) > 0) and (Server[Length(Server)] = '/') do
    Server := Copy(Server, 1, Length(Server) - 1);
  if Server = '' then Exit;
  ForceDirectories(ExpandConstant('{userappdata}\MeetingRecorder'));
  if not FileExists(ConfigFile()) then
    SaveStringToFile(ConfigFile(), '{' + #13#10 + '  "Server": "' + Server + '"' + #13#10 + '}' + #13#10, False)
  else if LoadStringsFromFile(ConfigFile(), Lines) then
  begin
    { keep all other settings, replace only the server line }
    S := '';
    for I := 0 to GetArrayLength(Lines) - 1 do
    begin
      if Pos('"Server":', Lines[I]) > 0 then
        Lines[I] := '  "Server": "' + Server + '",';
      S := S + Lines[I] + #13#10;
    end;
    SaveStringToFile(ConfigFile(), S, False);
  end;
end;
