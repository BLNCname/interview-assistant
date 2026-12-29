; Included in both per-user installers. Portable installations share this profile.
#ifndef AssistantDataRoot
  #define AssistantDataRoot "{localappdata}\InterviewAssistant"
#endif
#ifndef AssistantService
  #define AssistantService "InterviewAssistant"
#endif

[Messages]
UninstallAppRunningError=%1 is still running, possibly in the background.%n%nChoose Quit on the assistant panel and wait for speech preparation to finish. Then click OK to retry, or Cancel to keep the application.
ConfirmUninstall=Remove %1 and its downloaded model and installer caches?%n%nPortable copies use the same cache and may need to download models again.

[Code]
function AssistantAttributes(const Path: String): LongWord;
  external 'GetFileAttributesW@kernel32.dll stdcall uninstallonly';
function DeleteAssistantCredential(const Target: String; Kind, Flags: LongWord): Boolean;
  external 'CredDeleteW@advapi32.dll stdcall uninstallonly';

procedure RemoveAssistantToken(const Target: String; var Clean: Boolean);
begin
  if not DeleteAssistantCredential(Target, 1, 0) then
    if DLLGetLastError <> 1168 then Clean := False;  { ERROR_NOT_FOUND is fine. }
end;

procedure CurUninstallStepChanged(Step: TUninstallStep);
var
  Root, Profile, Service, SettingsKey: String;
  RemoveProfile, Clean, KeysClean: Boolean;
begin
  if Step <> usPostUninstall then Exit;
  if ExpandConstant('{param:KEEPDATA|0}') = '1' then begin
    Log('Interview Assistant cleanup finished (data retained)');
    Exit;
  end;
  Root := ExpandConstant('{#AssistantDataRoot}');
  Profile := Root + '\InterviewAssistant';
  Service := '{#AssistantService}';
  RemoveProfile := ExpandConstant('{param:PURGEDATA|0}') = '1';
  if not UninstallSilent then
    RemoveProfile := MsgBox('Also delete your settings, hotkeys and saved API keys?' + #13#10 +
      'These are shared with portable copies. Choose No to keep them for reinstallation.',
      mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES;

  { Never follow a redirected data root. DelTree skips nested reparse points. }
  Clean := True;
  if DirExists(Root) then begin
    if (AssistantAttributes(Root) and $400) <> 0 then
      Clean := False
    else begin
      if DirExists(Root + '\Cache') then
        if not DelTree(Root + '\Cache', True, True, True) then Clean := False;
      if DirExists(Root + '\InstallerCache') then
        if not DelTree(Root + '\InstallerCache', True, True, True) then Clean := False;
      if DirExists(Profile) then begin
        if (AssistantAttributes(Profile) and $400) <> 0 then
          Clean := False
        else begin
          { A hardware receipt is stale once the model files have been removed. }
          if not DelTree(Profile + '\config.stt-hardware.json', False, True, False) then Clean := False;
          if not DelTree(Profile + '\config.stt-hardware.json.lock', False, True, False) then Clean := False;
          if RemoveProfile then begin
            if not DelTree(Profile + '\config.stt-deferred.json', False, True, False) then Clean := False;
            if not DelTree(Profile + '\config.yaml', False, True, False) then Clean := False;
          end;
          RemoveDir(Profile);
        end;
      end;
      RemoveDir(Root);
    end;
  end;
  if RemoveProfile then begin
    SettingsKey := 'Software\' + Service;
    if RegKeyExists(HKCU, SettingsKey + '\' + Service) then
      if not RegDeleteKeyIncludingSubkeys(HKCU, SettingsKey + '\' + Service) then Clean := False;
    RegDeleteKeyIfEmpty(HKCU, SettingsKey);
    KeysClean := True;
    RemoveAssistantToken(Service, KeysClean);
    RemoveAssistantToken('lmstudio_api_token@' + Service, KeysClean);
    RemoveAssistantToken('openrouter_api_key@' + Service, KeysClean);
    RemoveAssistantToken('firecrawl_api_key@' + Service, KeysClean);
    RemoveAssistantToken('context7_api_key@' + Service, KeysClean);
    if not KeysClean then
      SuppressibleMsgBox('Could not remove all saved keys. Check Windows Credential Manager.',
        mbError, MB_OK, IDOK);
  end;
  if not Clean then
    SuppressibleMsgBox('Some Interview Assistant settings or files could not be removed. Check ' + Root,
      mbError, MB_OK, IDOK);
  Log('Interview Assistant cleanup finished');
end;
