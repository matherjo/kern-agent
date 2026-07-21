; KERN Local Agent - Windows double-click installer (cv/log 2026-07-21, JM directive).
;
; This does NOT replace windows.ps1 -- it's a thin GUI wrapper around it so a
; non-technical exec never has to open PowerShell. It collects the tenant
; token via a wizard page, then runs the exact same tested windows.ps1
; bootstrap (download+verify+scheduled-task+self-test+telemetry) that the
; terminal path already uses. No logic is duplicated or re-implemented here.
;
; Unsigned build (Phase 0, no Authenticode cert yet): double-clicking this
; .exe triggers Windows SmartScreen ("Windows protected your PC"). The user
; clicks "More info" -> "Run anyway" -- a one-time GUI click-through, not a
; terminal. This is documented on the install page, not hidden.
;
; Compiled by CI by an Inno Setup 6 (ISCC.exe), preinstalled on GitHub's
; windows-latest hosted runner image -- no extra toolchain to provision.

#define MyAppName "KERN Local Agent"
#define MyAppVersion "1.0"
#define MyAppPublisher "KERN"

[Setup]
AppId={{B4F6C9A2-3E7D-4A1B-9C5E-1F2A3B4C5D6E}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\KERN
DisableProgramGroupPage=yes
DisableDirPage=yes
DisableReadyPage=yes
DisableFinishedPage=no
PrivilegesRequired=lowest
OutputDir=Output
OutputBaseFilename=KERN-Agent-Setup
Compression=lzma
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible arm64
UninstallDisplayName={#MyAppName}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Code]
var
  TokenPage: TInputQueryWizardPage;
  InstallResultCode: Integer;

procedure InitializeWizard;
begin
  TokenPage := CreateInputQueryPage(wpWelcome,
    'Connect this computer to KERN',
    'Paste the personal token from your KERN onboarding email',
    'This token links the agent to your KERN account. It is single-use per ' +
    'machine and safe to paste here.');
  TokenPage.Add('KERN token:', False);
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if CurPageID = TokenPage.ID then
  begin
    if Trim(TokenPage.Values[0]) = '' then
    begin
      MsgBox('Please paste your KERN token before continuing. Check your ' +
        'onboarding email, or contact KERN support if you cannot find it.',
        mbError, MB_OK);
      Result := False;
    end;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  ResultCode: Integer;
  PSCommand: String;
  Token: String;
begin
  if CurStep = ssPostInstall then
  begin
    Token := TokenPage.Values[0];
    PSCommand := '-NoProfile -ExecutionPolicy Bypass -Command ' +
      '"& ([scriptblock]::Create((irm https://app.kernai.org/local-agent/windows.ps1))) ' +
      '-Token ''' + Token + '''"';

    WizardForm.StatusLabel.Caption := 'Connecting to KERN and installing the agent (this can take a minute)...';
    WizardForm.Update;

    if Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
      PSCommand, '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    begin
      InstallResultCode := ResultCode;
    end
    else
    begin
      InstallResultCode := -1;
    end;

    if InstallResultCode <> 0 then
    begin
      MsgBox('The KERN agent install did not complete successfully (exit code ' +
        IntToStr(InstallResultCode) + '). Contact KERN support -- your token ' +
        'and this code will help us diagnose it quickly.', mbError, MB_OK);
    end;
  end;
end;

function InitializeSetup(): Boolean;
begin
  Result := True;
end;

[Run]
; No [Run] entries -- the actual install happens in CurStepChanged above so we
; can surface a real success/failure dialog instead of a silent [Run] step.
