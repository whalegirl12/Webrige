#ifndef StageRoot
  #define StageRoot "stage"
#endif

[Setup]
AppId={{6FC1C8AC-DD8B-445D-8F32-F75F11A322B0}
AppName=Webrige
AppVersion=1.0
AppPublisher=whalegirl12
DefaultDirName={localappdata}\Programs\Webrige
DisableDirPage=no
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
WizardStyle=modern
Compression=lzma2/fast
SolidCompression=yes
SetupIconFile=Webrige.ico
UninstallDisplayIcon={app}\Webrige.exe
OutputBaseFilename=Webrige-1.0-Setup-x64
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Default.isl,ChineseSimplified.isl"

[Files]
Source: "{#StageRoot}\*"; DestDir: "{app}"; Excludes: "\data,\state,\wechatauto_logs,*\__pycache__\*,*.pyc"; Flags: ignoreversion recursesubdirs createallsubdirs

[InstallDelete]
Type: files; Name: "{app}\qwen_client.py"
Type: filesandordirs; Name: "{app}\python\Lib\site-packages\wechatauto"
Type: filesandordirs; Name: "{app}\python\Lib\site-packages\wechatauto_replica-1.2.9.dist-info"
Type: filesandordirs; Name: "{app}\python\Lib\site-packages\wechatauto_replica-1.2.10.dist-info"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; Flags: unchecked

[Icons]
Name: "{autoprograms}\Webrige"; Filename: "{app}\Webrige.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\Webrige"; Filename: "{app}\Webrige.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\Webrige.exe"; Description: "打开 Webrige"; Flags: nowait postinstall skipifsilent
