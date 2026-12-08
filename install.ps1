<#
.SYNOPSIS
  Installs the private runtime of the servers in this folder (cad-eye, cad-hand or both) into
  .\runtime: portable Python, Python packages, CADCraft and CJK fonts. Nothing is written
  outside this folder: no PATH, registry, system Python or system font changes.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File install.ps1
#>
param(
    [switch]$Force   # re-download and re-extract everything
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is very slow with the progress bar
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Root = $PSScriptRoot
$Runtime = Join-Path $Root 'runtime'
$Downloads = Join-Path $Runtime 'downloads'
$lock = Get-Content (Join-Path $Root 'runtime.lock.json') -Raw -Encoding UTF8 | ConvertFrom-Json

switch ($env:PROCESSOR_ARCHITECTURE) {
    'AMD64' { $Platform = 'windows-x64' }
    'ARM64' { $Platform = 'windows-arm64' }
    default { throw "Unsupported Windows architecture: $($env:PROCESSOR_ARCHITECTURE)" }
}

function Step($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }

# The servers this folder holds: one, cad-eye or cad-hand (cad-eye-mcp and cad-hand-mcp keep
# this installer the same).
$Servers = @(@(
    @{ Name = 'cad-eye'; Module = 'cad_eye_mcp'; Launcher = 'cad-eye-mcp.cmd'
       What = 'the viewer: it looks at DXF, DWG and Gerber files, and never changes them' },
    @{ Name = 'cad-hand'; Module = 'cad_hand'; Launcher = 'cad-hand-mcp.cmd'
       What = 'the editor: it creates and edits DXF drawings, keeping every version' }
) | Where-Object { Test-Path (Join-Path $Root "src\$($_.Module)\__init__.py") })
if ($Servers.Count -eq 0) { throw "No server in $Root\src: download cad-eye or cad-hand again" }

# Runtime folders the installer no longer uses (an older Python or CADCraft) are moved to
# Delete\, for a person to delete; the installer itself never deletes them.
$Retired = Join-Path $Root 'Delete'
$script:RetiredAny = $false
function Retire($path, $label) {
    New-Item -ItemType Directory -Force $Retired | Out-Null
    $dest = Join-Path $Retired "$label-$(Get-Date -Format 'yyyyMMdd-HHmmss')"
    Move-Item -LiteralPath $path -Destination $dest -ErrorAction Stop
    $script:RetiredAny = $true
}

function Get-Pinned($url, $sha256, $fileName) {
    New-Item -ItemType Directory -Force $Downloads | Out-Null
    $dest = Join-Path $Downloads $fileName
    if ((Test-Path $dest) -and -not $Force) {
        if ((Get-FileHash $dest -Algorithm SHA256).Hash -eq $sha256.ToUpper()) { return $dest }
    }
    Write-Host "    downloading $fileName"
    Invoke-WebRequest -Uri $url -OutFile $dest -UseBasicParsing
    $actual = (Get-FileHash $dest -Algorithm SHA256).Hash
    if ($actual -ne $sha256.ToUpper()) {
        Remove-Item -LiteralPath $dest
        throw "SHA-256 mismatch for $fileName`n  expected $sha256`n  actual   $actual"
    }
    return $dest
}

# 1. Portable Python (python-build-standalone). The archive's top-level folder is "python/";
#    tar.exe ships with Windows 10 1803+. Another version (or a forced reinstall) replaces the
#    whole folder: packages built for the old interpreter must not stay behind.
$PyDir = Join-Path $Runtime 'python'
$PyExe = Join-Path $PyDir 'python.exe'
$PyMarker = Join-Path $PyDir ".version-$($lock.python.version)"
if ($Force -or -not (Test-Path $PyMarker)) {
    Step "Python $($lock.python.version) ($Platform)"
    $a = $lock.python.assets.$Platform
    $archive = Get-Pinned $a.url $a.sha256 "python-$($lock.python.version)-$Platform.tar.gz"
    if (Test-Path $PyDir) {
        $was = @(Get-ChildItem $PyDir -Filter '.version-*' -File | ForEach-Object { $_.Name.Substring(9) })[0]
        # a move fails as a whole while a cad-eye or cad-hand server still runs from the folder
        try { Retire $PyDir "runtime-python-$was" }
        catch { throw "Cannot replace $PyDir while it is in use: close the MCP clients that run cad-eye or cad-hand, then run the installer again." }
    }
    & tar.exe -xzf $archive -C $Runtime
    if ($LASTEXITCODE -ne 0) { throw 'tar failed to extract Python' }
    New-Item -ItemType File -Force $PyMarker | Out-Null
}

# 2. Python packages, installed into the private interpreter only
Step 'Python packages'
& $PyExe -I -m pip install --isolated --disable-pip-version-check --no-warn-script-location `
    --quiet -r (Join-Path $Root 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'pip install failed' }
# Make the package importable from source without installing a copy of it. UTF-8 (Python reads
# .pth files as UTF-8, BOM accepted), so a folder with Chinese or Japanese in its path works.
$site = Join-Path $Runtime 'python\Lib\site-packages'   # python-build-standalone's layout on Windows
Set-Content -Path (Join-Path $site 'cad_eye_mcp_src.pth') -Value (Join-Path $Root 'src') -Encoding UTF8

# 3. CADCraft (headless CLI used as the view engine), one folder per version
$CcDir = Join-Path $Runtime "cadcraft\$($lock.cadcraft.version)"
$CcMarker = Join-Path $CcDir '.complete'
if ($Force -or -not (Test-Path $CcMarker)) {
    Step "CADCraft $($lock.cadcraft.version) ($Platform)"
    $a = $lock.cadcraft.assets.$Platform
    $archive = Get-Pinned $a.url $a.sha256 ([IO.Path]::GetFileName($a.url))
    Expand-Archive -Path $archive -DestinationPath $CcDir -Force
    New-Item -ItemType File -Force $CcMarker | Out-Null
}
# the server starts the version pinned in the lock file; other versions are no longer used
foreach ($old in Get-ChildItem (Join-Path $Runtime 'cadcraft') -Directory) {
    if ($old.Name -ne $lock.cadcraft.version) {
        try { Retire $old.FullName "runtime-cadcraft-$($old.Name)" }
        catch { Write-Host "    CADCraft $($old.Name) is still in use; it stays in $($old.FullName)" }
    }
}

# 4. CJK fonts (Noto Sans TC/HK/SC/JP). CADCraft only looks fonts up by name in the system and
#    per-user font folders, so the server points LOCALAPPDATA at runtime\fonthome for the
#    CADCraft process only.
Step 'Fonts'
$FontDir = Join-Path $Runtime 'fonthome\Microsoft\Windows\Fonts'
New-Item -ItemType Directory -Force $FontDir | Out-Null
foreach ($f in $lock.fonts.files) {
    $target = Join-Path $FontDir $f.name
    if ($Force -or -not (Test-Path $target)) {
        $src = Get-Pinned $f.url $f.sha256 $f.name
        Copy-Item $src $target -Force
    }
}

# 5. Smoke test
Step 'Checking the installation'
foreach ($s in $Servers) {
    & $PyExe -I -m $s.Module --check
    if ($LASTEXITCODE -ne 0) { throw "$($s.Name) self-check failed" }
}

if ($script:RetiredAny) {
    Write-Host ''
    Write-Host "Replaced runtime parts were moved to $Retired; delete that folder when no MCP client runs them any more."
}

Write-Host ''
$them = if ($Servers.Count -eq 1) { 'it' } else { 'them' }
Write-Host "Installed. Register $them with your MCP client, for example:" -ForegroundColor Green
$entries = [ordered]@{}
foreach ($s in $Servers) {
    $launcher = Join-Path $Root $s.Launcher
    Write-Host "  claude mcp add $($s.Name) -- `"$launcher`"      # $($s.What)"
    $entries[$s.Name] = @{ command = $launcher; args = @() }
}
Write-Host 'or add to your client''s JSON config:'
Write-Host (@{ mcpServers = $entries } | ConvertTo-Json -Depth 5)
Write-Host ''
if ($Servers.Count -eq 1) {
    $other = if ($Servers[0].Name -eq 'cad-eye') { 'cad-hand (to create and edit drawings: https://github.com/trajis-tech/cad-hand-mcp)' } else { 'cad-eye (to look at drawings and compare revisions: https://github.com/trajis-tech/cad-eye-mcp)' }
    Write-Host "$($Servers[0].Name) works on its own. If you also install $other and enable both in one client, they find each other by themselves."
} else {
    Write-Host 'Each works on its own; with both enabled in one client they find each other by themselves.'
}
