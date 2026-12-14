# Install the voice assistant (first time only): a Python 3.12 venv in .venv + the libraries.
# Called by install.bat and start.bat (folder การใช้งาน) when .venv is missing. Exit 1 = not installed.
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Set-Location $PSScriptRoot
Write-Host "=== ติดตั้งผู้ช่วยสั่งงานด้วยเสียง (ครั้งแรกครั้งเดียว) ==="

$null = & py -3.12 --version 2>&1
if ($LASTEXITCODE -ne 0) {
    Write-Host ""
    Write-Host "ต้องติดตั้ง Python 3.12 ก่อน: https://www.python.org/downloads/"
    Write-Host "(ตอนติดตั้งให้ติ๊ก 'Add python.exe to PATH') แล้วเปิดไฟล์นี้อีกครั้ง"
    exit 1
}

if (-not (Test-Path .venv\Scripts\python.exe)) {
    Write-Host "สร้างที่เก็บไลบรารี (.venv)..."
    & py -3.12 -m venv .venv
    if ($LASTEXITCODE -ne 0) { Write-Host "สร้าง .venv ไม่สำเร็จ"; exit 1 }
}
$py = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'

Write-Host "ติดตั้งไลบรารี (ใช้เวลาประมาณ 5-10 นาที)..."
& $py -m pip install --upgrade pip
& $py -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) {
    Write-Host ""
    Write-Host "ติดตั้งไม่สำเร็จ — เช็คอินเทอร์เน็ต แล้วเปิดไฟล์นี้อีกครั้ง"
    exit 1
}

if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
    Write-Host "พบการ์ดจอ NVIDIA: ติดตั้งไลบรารีการ์ดจอ..."
    & $py -m pip install -r requirements-gpu.txt
    if ($LASTEXITCODE -ne 0) { Write-Host "(ไลบรารีการ์ดจอติดตั้งไม่สำเร็จ — โปรแกรมจะใช้ CPU แทน)" }
}

Write-Host ""
Write-Host "ติดตั้งเสร็จแล้ว: ดับเบิลคลิก start.bat (ในโฟลเดอร์ การใช้งาน) เพื่อเปิดใช้งาน"
Write-Host "(เปิดครั้งแรกจะดาวน์โหลดโมเดลฟังเสียง 0.5-1.6 GB มีแถบบอกเปอร์เซ็นต์)"
exit 0
