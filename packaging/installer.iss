; Скрипт установщика Inno Setup 6 для Windows-приложения yt-to-rutube.
; Файл хранится в UTF-8 с BOM для корректного отображения русского интерфейса на любом раннере.

#ifndef MyAppVersion
  #define MyAppVersion "1.1.0"
#endif

#ifndef MyAppName
  #define MyAppName "yt-to-rutube"
#endif

#ifndef SourceDir
  #define SourceDir "..\dist\yt-to-rutube"
#endif

#ifndef OutputDir
  #define OutputDir "..\dist\release"
#endif

#define MyAppExeName "yt-to-rutube.exe"
#define MyAppMutex "Local\YtToRutubeAppRunning"
#define MyAppURL "https://github.com/Ozimnadius/yt-to-rutube"

[Setup]
; Фиксированный GUID обеспечивает бесшовное обновление поверх предыдущей версии
AppId={{8F6E2A14-4C93-4D6C-9B2B-9B7A12E9C401}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher=yt-to-rutube
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={localappdata}\Programs\yt-to-rutube
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=commandline
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
AppMutex={#MyAppMutex}
CloseApplications=yes
CloseApplicationsFilter=*.exe
; RestartApplications=no выбран намеренно: в тихом режиме (/VERYSILENT) старый экземпляр
; сам завершается до замены файлов, а перезапуск гарантируется явной строкой в [Run]
; с флагом skipifnotsilent (без двойного старта; при внешнем /RESTARTAPPLICATIONS сработает single-instance).
RestartApplications=no
SetupIconFile=..\src\yt2rutube\static\favicon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
OutputDir={#OutputDir}
OutputBaseFilename=yt-to-rutube-Setup-{#MyAppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ChangesEnvironment=no

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
russian.CreateDesktopIcon=Создать ярлык на Рабочем столе
english.CreateDesktopIcon=Create a desktop shortcut
russian.AutoStartTask=Запускать вместе с Windows (свёрнутым в трей)
english.AutoStartTask=Start with Windows (minimized to tray)
russian.LaunchAfterInstall=Запустить yt-to-rutube
english.LaunchAfterInstall=Launch yt-to-rutube

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "autostart"; Description: "{cm:AutoStartTask}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
; Копируем всю собранную папку PyInstaller (onedir), включая _internal\ и bin\ (ffmpeg.exe, ffprobe.exe, yt-dlp.exe)
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
; Запись автозапуска строго совпадает с форматом src/yt2rutube/autostart.py для frozen-сборки
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "yt-to-rutube"; ValueData: """{app}\{#MyAppExeName}"" tray --minimized"; Flags: uninsdeletevalue; Tasks: autostart

[Run]
; Интерактивная установка: галочка запуска после завершения мастера
Filename: "{app}\{#MyAppExeName}"; Parameters: "tray"; Description: "{cm:LaunchAfterInstall}"; Flags: nowait postinstall skipifsilent
; Тихое автообновление (/VERYSILENT): гарантированный запуск новой версии после замены файлов
Filename: "{app}\{#MyAppExeName}"; Parameters: "tray"; Flags: nowait skipifnotsilent

[Code]
procedure WaitForAppMutexRelease(MaxWaitMs: Integer);
var
  WaitedMs: Integer;
begin
  WaitedMs := 0;
  while (WaitedMs < MaxWaitMs) and CheckForMutexes('{#MyAppMutex}') do
  begin
    Sleep(250);
    WaitedMs := WaitedMs + 250;
  end;
end;

function InitializeSetup(): Boolean;
begin
  // В тихом режиме обновления (/VERYSILENT) мягко ждём до 12 с, пока старый экземпляр
  // остановит uvicorn/QueueWorker и освободит Win32 Mutex до проверки AppMutex.
  if WizardSilent then
    WaitForAppMutexRelease(12000);
  Result := True;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  // Повторное мягкое ожидание перед заменой файлов в тихом режиме
  if WizardSilent then
    WaitForAppMutexRelease(12000);
  Result := '';
end;
