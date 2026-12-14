# Remove the voice assistant from this PC: stop it, remove its Startup shortcut; uninstall.bat (folder การใช้งาน) then deletes
# the folder. Nothing else is installed (no registry, no Program Files). Exit 1 = nothing done.
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$dir = $PSScriptRoot

# safety: only ever touch a folder that really is this program
foreach ($f in 'launcher.py', 'assistant.py', 'install.ps1') {
    if (-not (Test-Path (Join-Path $dir $f))) {
        Write-Host "ไม่พบไฟล์ของโปรแกรมในโฟลเดอร์นี้ ($dir) — ไม่ได้ลบอะไร"
        exit 1
    }
}

Write-Host "=== ลบผู้ช่วยสั่งงานด้วยเสียงออกจากเครื่อง ==="
Write-Host ""
Write-Host "จะทำสิ่งนี้:"
Write-Host "  1. ปิดโปรแกรม (ถ้าเปิดอยู่)"
Write-Host "  2. ลบทางลัด 'เปิดเองตอนเปิดเครื่อง' (ถ้ามี)"
Write-Host "  3. ลบทั้งโฟลเดอร์: $dir"
Write-Host "     (รวมโมเดลฟังเสียง คำที่สอนไว้ และการตั้งค่าทั้งหมด)"
Write-Host ""
Write-Host -NoNewline "พิมพ์ y แล้วกด Enter เพื่อยืนยัน: "
$ans = [Console]::In.ReadLine()
if ("$ans".Trim() -ne 'y') {
    Write-Host "ยกเลิกแล้ว ไม่ได้ลบอะไร"
    exit 1
}

Write-Host ""
Write-Host "[1/3] ปิดโปรแกรม..."
Get-CimInstance Win32_Process |
    Where-Object { $_.Name -like 'python*' -and $_.CommandLine -and
                   $_.CommandLine.IndexOf($dir, [StringComparison]::OrdinalIgnoreCase) -ge 0 } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 2

Write-Host "[2/3] ลบทางลัดตอนเปิดเครื่อง..."
$sh = New-Object -ComObject WScript.Shell
Get-ChildItem ([Environment]::GetFolderPath('Startup')) -Filter *.lnk | ForEach-Object {
    $l = $sh.CreateShortcut($_.FullName)        # only shortcuts that point into THIS folder
    if (("$($l.Arguments) $($l.WorkingDirectory)").IndexOf($dir, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
        Remove-Item $_.FullName -Force
        Write-Host "      ลบ $($_.Name)"
    }
}

Write-Host "[3/3] ลบโฟลเดอร์โปรแกรม..."
Write-Host ""
Write-Host "เสร็จแล้ว — กดปุ่มใดก็ได้ แล้วโฟลเดอร์จะหายไปในไม่กี่วินาที"
Write-Host "(ถ้าไม่ใช้ Python ทำอย่างอื่น ถอนได้ที่ Settings > Apps > Python 3.12)"
exit 0
