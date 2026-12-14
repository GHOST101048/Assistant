# Dump launchable apps/games as JSON for assistant.py
# Sources: Start menu, Desktop shortcuts, Steam libraries, Epic manifests, E:\Games folders
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$shell = New-Object -ComObject WScript.Shell
$out = New-Object System.Collections.ArrayList
$seen = @{}
$junkName = '(?i)uninstall|ถอนการติดตั้ง|manual|documentation|docs$|release notes|what is new|website|help$|faq|readme|license|module docs|online documentation|^1$|^database$|htdocs|TALING_TIME|Console RAR'
$junkExt = '(?i)\.(txt|html?|chm|url|pdf|zip|rar|7z)$'
$junkName2 = '(?i)^install additional|support center|^steam support'
function Add-App($name, $appid, $exe, $launch, $src) {
    if (-not $name) { return }
    if ($name -match $junkName -or $name -match $junkName2) { return }
    if ($exe -and $exe -match $junkExt -and -not $launch) { return }
    if ($exe -and -not ($exe -match '\.\w+$') -and -not $appid -and -not $launch) { return }  # folders
    $k = $name.ToLower().Trim()
    if ($seen.ContainsKey($k)) {
        # already known (e.g. Steam game in Start menu): just fill in a missing exe for closing
        $e = $seen[$k]; if (-not $e.exe -and $exe) { $e.exe = $exe }
        return
    }
    $o = [pscustomobject]@{ name = $name; appid = $appid; exe = $exe; launch = $launch; source = $src }
    $seen[$k] = $o
    [void]$out.Add($o)
}
function Get-MainExe($dir) {
    if (-not (Test-Path $dir)) { return $null }
    Get-ChildItem $dir -Recurse -Depth 3 -Filter *.exe -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -notmatch 'unins|uninstall|crash|setup|install|inst\.exe|update|redist|vc_|dxsetup|helper|report|bugtrap|UnityCrash|cef|webhelper|useless|_sys' -and $_.DirectoryName -notmatch '\\update' } |
        Sort-Object Length -Descending | Select-Object -First 1 -ExpandProperty FullName
}

# 1) Start menu
$lnk = @{}
foreach ($d in "$env:ProgramData\Microsoft\Windows\Start Menu\Programs", "$env:APPDATA\Microsoft\Windows\Start Menu\Programs") {
    Get-ChildItem $d -Recurse -Filter *.lnk -ErrorAction SilentlyContinue | ForEach-Object {
        try { $t = $shell.CreateShortcut($_.FullName).TargetPath; if ($t) { $lnk[$_.BaseName] = $t } } catch {}
    }
}
Get-StartApps | ForEach-Object {
    $exe = $null
    if ($lnk.ContainsKey($_.Name)) { $exe = $lnk[$_.Name] } elseif ($_.AppID -like '*.exe') { $exe = $_.AppID }
    Add-App $_.Name $_.AppID $exe $null 'start'
}

# 2) Desktop shortcuts (.lnk / .url)
foreach ($d in [Environment]::GetFolderPath('Desktop'), "$env:PUBLIC\Desktop") {
    Get-ChildItem $d -File -ErrorAction SilentlyContinue | Where-Object { $_.Extension -in '.lnk', '.url' } | ForEach-Object {
        $exe = $null
        if ($_.Extension -eq '.lnk') { try { $exe = $shell.CreateShortcut($_.FullName).TargetPath } catch {} }
        $name = $_.BaseName -replace ' - Shortcut$', '' -replace ' - ทางลัด$', ''
        Add-App $name $null $exe $_.FullName 'desktop'
    }
}

# 3) Steam libraries
$steam = 'C:\Program Files (x86)\Steam'
$libs = @("$steam\steamapps")
$vdf = "$steam\steamapps\libraryfolders.vdf"
if (Test-Path $vdf) {
    Select-String -Path $vdf -Pattern '"path"\s+"([^"]+)"' | ForEach-Object { $libs += ($_.Matches[0].Groups[1].Value -replace '\\\\', '\') + '\steamapps' }
}
foreach ($lib in ($libs | Select-Object -Unique)) {
    Get-ChildItem $lib -Filter appmanifest_*.acf -ErrorAction SilentlyContinue | ForEach-Object {
        $c = Get-Content $_.FullName -Raw
        if ($c -match '"appid"\s+"(\d+)"') { $id = $Matches[1] } else { return }
        if ($c -match '"name"\s+"([^"]+)"') { $nm = $Matches[1] } else { return }
        if ($nm -match 'Redistributable|Steamworks') { return }
        $dir = ''; if ($c -match '"installdir"\s+"([^"]+)"') { $dir = Join-Path "$lib\common" $Matches[1] }
        $nm = $nm -replace '[:™®]', ''
        Add-App $nm $null (Get-MainExe $dir) "steam://rungameid/$id" 'steam'
    }
}

# 4) Epic Games
Get-ChildItem 'C:\ProgramData\Epic\EpicGamesLauncher\Data\Manifests' -Filter *.item -ErrorAction SilentlyContinue | ForEach-Object {
    try {
        $j = Get-Content $_.FullName -Raw | ConvertFrom-Json
        Add-App $j.DisplayName $null (Join-Path $j.InstallLocation $j.LaunchExecutable) "com.epicgames.launcher://apps/$($j.AppName)?action=launch&silent=true" 'epic'
    } catch {}
}

# 5) Game folders (one main exe per top-level folder)
foreach ($root in 'E:\Games') {
    Get-ChildItem $root -Directory -ErrorAction SilentlyContinue | ForEach-Object {
        $dir = $_.FullName
        $word = ($_.Name -replace '(?i)games?', '').Trim().ToLower()
        # skip folders already covered by a Start-menu/Desktop shortcut
        $covered = $out | Where-Object { ($_.exe -and $_.exe.StartsWith($dir, 'OrdinalIgnoreCase')) -or ($word -and $_.name.ToLower().Contains($word)) }
        if ($covered) { return }
        $exe = Get-MainExe $dir
        if ($exe) { Add-App $_.Name $null $exe $exe 'folder' }
    }
}

# 6) Installed programs (registry) not reachable via any shortcut above
$skipReg = '(?i)redistributable|runtime|driver|update|sdk|\.net|visual c\+\+|framework|helper|service|component|bonjour|webview|vcpp|directx|physx|kb\d|language|proofing|tools for|python \d|launcher plugin|plug-?in|codec|bootstrap|installer|setup|click-to-run|licens|manager$|nvidia (graphics|hd audio|physx|usbc|frameview|install)|amd (chipset|install)|realtek|intel|asus (system|smart|framework)|microsoft (edge|update|office|365)|git$|node\.js|xampp|teams'
$regPaths = 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*',
            'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*',
            'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*'
Get-ItemProperty $regPaths -ErrorAction SilentlyContinue |
    Where-Object { $_.DisplayName -and $_.SystemComponent -ne 1 -and -not $_.ParentKeyName -and $_.DisplayName -notmatch $skipReg } |
    ForEach-Object {
        $exe = $null
        if ($_.DisplayIcon) { $i = ($_.DisplayIcon -split ',')[0].Trim('"'); if ($i -match '\.exe$' -and $i -notmatch '(?i)unins|setup|install' -and (Test-Path $i)) { $exe = $i } }
        if (-not $exe -and $_.InstallLocation) { $exe = Get-MainExe $_.InstallLocation.Trim('"') }
        if (-not $exe) { return }
        if ($_.DisplayName -match '(?i)wifi|autoinstall|photos') { return }
        $nm = ($_.DisplayName -replace '\s+\(?(x64|x86|64-bit|32-bit)\)?', '' -replace '(?i)\s+(version\s*)?v?\d+(\.\d+)+.*$', '' -replace '(?i)\s+version$', '').Trim()
        $exeDir = Split-Path $exe
        # already covered: same exe, same folder as a known app, or same name
        $covered = $out | Where-Object { ($_.exe -and ($_.exe -ieq $exe -or (Split-Path $_.exe -ErrorAction SilentlyContinue) -ieq $exeDir)) -or $_.name -ieq $nm }
        if (-not $covered) { Add-App $nm $null $exe $exe 'registry' }
    }

$out | ConvertTo-Json -Compress
