# Every installed program for "สแกนเครื่อง" (scanner.py): Programs & Features (registry) + Microsoft Store apps.
# Unlike list_apps.ps1 (launchable apps only) nothing is filtered out here except updates/hidden entries;
# scanner.py marks runtimes/drivers as "system" so the window can hide them.
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$out = New-Object System.Collections.ArrayList
$regPaths = 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*',
            'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*',
            'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*'
Get-ItemProperty $regPaths -ErrorAction SilentlyContinue |
    Where-Object { $_.DisplayName -and $_.SystemComponent -ne 1 -and -not $_.ParentKeyName -and -not $_.ReleaseType } |
    ForEach-Object {
        $size = 0; if ($_.EstimatedSize) { $size = [int64]$_.EstimatedSize }   # KB
        [void]$out.Add([pscustomobject]@{
            name = "$($_.DisplayName)".Trim(); version = "$($_.DisplayVersion)"; publisher = "$($_.Publisher)".Trim()
            date = "$($_.InstallDate)"; size_kb = $size; location = "$($_.InstallLocation)".Trim('"', ' '); key = $_.PSChildName; source = 'registry'
        })
    }
try {
    Get-AppxPackage -PackageTypeFilter Main -ErrorAction Stop |
        Where-Object { $_.SignatureKind -eq 'Store' -and -not $_.IsFramework } |
        ForEach-Object {
            $nm = $_.Name
            try { $d = (Get-AppxPackageManifest $_).Package.Properties.DisplayName; if ($d -and $d -notmatch '^ms-resource:') { $nm = $d } } catch {}
            [void]$out.Add([pscustomobject]@{
                name = $nm; version = "$($_.Version)"; publisher = ($_.Publisher -replace '^CN=([^,]+).*$', '$1')
                date = ''; size_kb = 0; location = "$($_.InstallLocation)"; key = ''; source = 'store'
            })
        }
} catch {}
$out | ConvertTo-Json -Compress
