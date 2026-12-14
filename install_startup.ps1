# Start the assistant when Windows starts (Startup shortcut). Remove: install_startup.ps1 -Remove
param([switch]$Remove)
$here = $PSScriptRoot
$lnk = Join-Path ([Environment]::GetFolderPath('Startup')) 'Voice Assistant.lnk'
if ($Remove) { Remove-Item $lnk -ErrorAction SilentlyContinue; "Removed $lnk"; return }
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
$s.TargetPath = Join-Path $here '.venv\Scripts\pythonw.exe'
$s.Arguments = '"' + (Join-Path $here 'launcher.py') + '"'
$s.WorkingDirectory = $here
$s.Description = 'Voice assistant'
$s.Save()
"Created $lnk"
