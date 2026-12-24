#ifndef MyAppVersion
  #define MyAppVersion "3.7.0"
#endif

[Setup]
AppId=FreefallWindows
AppName=Freefall Windows
AppVersion={#MyAppVersion}
VersionInfoVersion={#MyAppVersion}
VersionInfoProductVersion={#MyAppVersion}
PrivilegesRequired=lowest
DefaultDirName={localappdata}\FreefallWindows
DisableProgramGroupPage=yes
UninstallDisplayName=Freefall Windows
UninstallDisplayIcon={app}\FreefallWindows.exe
OutputDir=..\dist\installer
OutputBaseFilename=FreefallWindows-Setup-{#MyAppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Languages]
Name: "chinesesimplified"; MessagesFile: "ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
chinesesimplified.DesktopShortcut=创建桌面快捷方式
english.DesktopShortcut=Create a desktop shortcut
chinesesimplified.MenuShortcut=创建开始菜单快捷方式
english.MenuShortcut=Create a Start Menu shortcut
chinesesimplified.LaunchFreefall=立即启动 Freefall Windows
english.LaunchFreefall=Launch Freefall Windows
chinesesimplified.GuideMode=引导模式（仅指路）
english.GuideMode=Guide Mode
chinesesimplified.RemoveModels=是否同时删除已下载的本地语音模型？
english.RemoveModels=Also delete downloaded speech models?

[Tasks]
Name: "desktopicon"; Description: "{cm:DesktopShortcut}"; Flags: unchecked
Name: "startmenuicon"; Description: "{cm:MenuShortcut}"

[Files]
Source: "..\dist\FreefallWindows\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\Freefall Windows\Freefall Windows"; Filename: "{app}\FreefallWindows.exe"; Tasks: startmenuicon
Name: "{userprograms}\Freefall Windows\Freefall Windows - {cm:GuideMode}"; Filename: "{app}\FreefallWindows.exe"; Parameters: "--guide"; Tasks: startmenuicon
Name: "{userprograms}\Freefall Windows\{cm:UninstallProgram,Freefall Windows}"; Filename: "{uninstallexe}"; Tasks: startmenuicon
Name: "{userdesktop}\Freefall Windows"; Filename: "{app}\FreefallWindows.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\FreefallWindows.exe"; Description: "{cm:LaunchFreefall}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{localappdata}\freefall-windows\runs"
Type: filesandordirs; Name: "{localappdata}\freefall-windows\config"
Type: filesandordirs; Name: "{localappdata}\freefall-windows\cache"
Type: dirifempty; Name: "{app}"

[Code]
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir, Models: String;
  Remove: Boolean;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    DataDir := ExpandConstant('{localappdata}\freefall-windows');
    Models := DataDir + '\models';
    if DirExists(Models) then
    begin
      Remove := UninstallSilent;
      if not Remove then
        Remove := MsgBox(CustomMessage('RemoveModels'), mbConfirmation, MB_YESNO) = IDYES;
      if Remove then
        DelTree(Models, True, True, True);
    end;
    RemoveDir(DataDir);
  end;
end;
