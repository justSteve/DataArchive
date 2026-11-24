#Requires -Version 5.1
# Harvest Executor - Stage 2 of the harvest engine (the one Windows copy step).
# Reads a JSONL manifest from python/harvest_plan.py, copies files to staging with
# resume support, size verification, and progress logging.
#
# Source of truth: scripts/windows/harvest-execute.ps1 in the WSL repo.
# Deployed to C:\Tools\DataArchive by scripts/shell/deploy-to-windows.sh.
#
# Progress and log files go to <harvester root>\progress, where the harvester
# root is the parent of the manifest's folder (C:\Tools\DataArchive\Harvester).
#
# -DryRun lists what would be copied and writes nothing: no progress records,
# no log, no destination folders.
#
# Usage (elevated PowerShell), or use C:\Tools\harvest.cmd <LABEL>:
#   Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
#   & C:\Tools\DataArchive\harvest-execute.ps1 -Manifest C:\Tools\DataArchive\Harvester\manifests\harvest-WWYY.jsonl
#   & C:\Tools\DataArchive\harvest-execute.ps1 -Manifest C:\Tools\DataArchive\Harvester\manifests\harvest-WWYY.jsonl -DryRun
#
# Drives that were live Windows installs with OneDrive Files-On-Demand: if this
# reports mass "The file cannot be accessed by the system" errors, use the WSL
# twin Harvester/harvest-execute-wsl.py instead (proven on SVNK, 2026-07-21).
param(
    [Parameter(Mandatory=$true)][string]$Manifest,
    [switch]$DryRun
)

$ErrorActionPreference = "Continue"

if (-not (Test-Path -LiteralPath $Manifest)) {
    Write-Error "Manifest not found: $Manifest"
    exit 1
}
if ($Manifest.StartsWith("\\wsl")) {
    Write-Warning "Manifest is on a \\wsl path. Elevated sessions often cannot read these; use C:\Tools\DataArchive\Harvester\manifests."
}

# -- Derive paths --
$manifestName = [System.IO.Path]::GetFileNameWithoutExtension($Manifest)
$harvesterRoot = Split-Path (Split-Path $Manifest -Parent) -Parent
$progressDir = Join-Path $harvesterRoot "progress"
$progressFile = Join-Path $progressDir "${manifestName}.progress.jsonl"
$logFile = Join-Path $progressDir "${manifestName}.log"

$startTime = Get-Date
Write-Host "Harvest executor started: $startTime"
Write-Host "Manifest: $Manifest"
Write-Host "Progress: $progressFile"
if ($DryRun) { Write-Host "[DRY RUN - no files will be copied, nothing will be written]" }

# -- Load prior progress for resume --
$done = @{}
if (Test-Path -LiteralPath $progressFile) {
    foreach ($line in [System.IO.File]::ReadLines($progressFile)) {
        $line = $line.Trim()
        if (-not $line) { continue }
        try {
            $rec = $line | ConvertFrom-Json
            if ($rec.status -eq "done" -or $rec.status -eq "covered") { $done[$rec.src] = $true }  # covered = identical copy already on Z
        } catch {}
    }
    Write-Host "Resuming: $($done.Count) files already completed"
}

# -- Read manifest, filter to copy actions --
Write-Host "Reading manifest..."
$copyEntries = [System.Collections.Generic.List[PSCustomObject]]::new()
$totalManifest = 0
foreach ($line in [System.IO.File]::ReadLines($Manifest)) {
    $line = $line.Trim()
    if (-not $line) { continue }
    $totalManifest++
    try {
        $entry = $line | ConvertFrom-Json
        if ($entry.action -eq "copy") { $copyEntries.Add($entry) }
    } catch {}
}

$pending = [System.Collections.Generic.List[PSCustomObject]]::new()
foreach ($e in $copyEntries) {
    if (-not $done.ContainsKey($e.src)) { $pending.Add($e) }
}
$alreadyDone = $copyEntries.Count - $pending.Count
$pendingBytes = [long]0
foreach ($e in $pending) { $pendingBytes += [long]$e.size }

Write-Host "Manifest: $totalManifest entries, $($copyEntries.Count) to copy, $alreadyDone already done, $($pending.Count) pending"
Write-Host "Pending size: $([math]::Round($pendingBytes/1GB, 2)) GB"
Write-Host ""

if ($pending.Count -eq 0) {
    Write-Host "Nothing to do - all files already copied."
    return
}

if ($DryRun) {
    $shown = 0
    foreach ($e in $pending) {
        if ($shown -ge 20) { break }
        Write-Host "[DRY] $($e.src) -> $($e.dst)"
        $shown++
    }
    if ($pending.Count -gt $shown) { Write-Host "[DRY] ... and $($pending.Count - $shown) more" }
    $dstRoots = $pending | ForEach-Object { $_.dst.Substring(0, [math]::Min(3, $_.dst.Length)) } | Sort-Object -Unique
    $srcRoots = $pending | ForEach-Object { $_.src.Substring(0, [math]::Min(3, $_.src.Length)) } | Sort-Object -Unique
    Write-Host ""
    Write-Host "Dry run complete: $($pending.Count) files ($([math]::Round($pendingBytes/1GB, 2)) GB) would be copied."
    Write-Host "Source roots: $($srcRoots -join ', ')   Destination roots: $($dstRoots -join ', ')"
    return
}

if (-not (Test-Path $progressDir)) { New-Item -ItemType Directory $progressDir -Force | Out-Null }
"Harvest started: $startTime | Manifest: $Manifest" | Out-File $logFile -Append -Encoding UTF8

# -- Execute copies --
$copied = 0
$errors = 0
$bytesCopied = [long]0
$errorList = [System.Collections.Generic.List[string]]::new()
$progressWriter = [System.IO.StreamWriter]::new($progressFile, $true, [System.Text.UTF8Encoding]::new($false))

foreach ($entry in $pending) {
    $src = $entry.src
    $dst = $entry.dst
    $expectedSize = $entry.size

    try {
        $dstDir = Split-Path $dst -Parent
        if (-not (Test-Path -LiteralPath $dstDir)) {
            New-Item -ItemType Directory $dstDir -Force | Out-Null
        }

        # Long-path prefix for paths near or over 260 chars
        $srcLP = if ($src.Length -ge 240) { "\\?\$src" } else { $src }
        $dstLP = if ($dst.Length -ge 240) { "\\?\$dst" } else { $dst }

        Copy-Item -LiteralPath $srcLP -Destination $dstLP -Force -ErrorAction Stop

        # -Force: hidden/system files (desktop.ini, Thumbs.db) are invisible to Get-Item without it
        $actualSize = (Get-Item -LiteralPath $dstLP -Force -ErrorAction Stop).Length
        if ($actualSize -ne $expectedSize) {
            throw "Size mismatch: expected $expectedSize, got $actualSize"
        }

        $rec = @{ src = $src; dst = $dst; status = "done"; bytes = $actualSize }
        if ($entry.hash) { $rec["hash"] = $entry.hash }
        $progressWriter.WriteLine(($rec | ConvertTo-Json -Compress))
        $copied++
        $bytesCopied += $actualSize
    }
    catch {
        $errMsg = $_.Exception.Message
        $rec = @{ src = $src; dst = $dst; status = "error"; error = $errMsg }
        if ($entry.hash) { $rec["hash"] = $entry.hash }
        $progressWriter.WriteLine(($rec | ConvertTo-Json -Compress))
        $errors++
        $errorList.Add("$src : $errMsg")
    }

    $total = $copied + $errors
    if ($total -gt 0 -and $total % 500 -eq 0) {
        $elapsed = (Get-Date) - $startTime
        $rate = if ($elapsed.TotalMinutes -gt 0) { [math]::Round($total / $elapsed.TotalMinutes, 0) } else { 0 }
        $pct = [math]::Round($total / $pending.Count * 100, 1)
        Write-Host "$pct% - $copied copied - $errors errors - $([math]::Round($bytesCopied/1GB, 2)) GB - $rate/min"
        $progressWriter.Flush()
    }
}

$progressWriter.Flush()
$progressWriter.Close()

$elapsed = (Get-Date) - $startTime
$summary = @"

Harvest complete: $(Get-Date)
Manifest:     $Manifest
Elapsed:      $([math]::Round($elapsed.TotalMinutes, 1)) minutes
Files copied: $copied
Resumed:      $alreadyDone
Errors:       $errors
Total size:   $([math]::Round($bytesCopied/1GB, 2)) GB
Progress log: $progressFile
"@

Write-Host $summary
$summary | Out-File $logFile -Append -Encoding UTF8

if ($errors -gt 0) {
    Write-Host "`nFirst 20 errors:"
    $errorList | Select-Object -First 20 | ForEach-Object { Write-Host "  $_" }
    "`nAll errors:" | Out-File $logFile -Append -Encoding UTF8
    $errorList | Out-File $logFile -Append -Encoding UTF8
    Write-Host "`nRe-run this command to retry failed files."
}
