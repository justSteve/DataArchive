#Requires -Version 5.1
# Harvest Plan - calls the Python manifest generator in WSL.
#
# Thin Windows wrapper. The logic lives in python/harvest_plan.py in the WSL
# repo, which reads archive.db (Linux-only writer) and the config in
# Harvester/configs/<Label>.json, and writes the manifest to
# C:\Tools\DataArchive\Harvester\manifests\harvest-<Label>.jsonl.
#
# Source of truth: scripts/windows/ in the WSL repo; deployed to C:\Tools\DataArchive.
#
# Usage:
#   & C:\Tools\DataArchive\harvest-plan.ps1 -Label WWYY
#   & C:\Tools\DataArchive\harvest-plan.ps1 -Label Tera1A -Staging G:
param(
    [Parameter(Mandatory=$true)][string]$Label,
    [string]$Staging = "Z:\Harvest"
)

$repo = "/root/projects/DataArchive"
$wslConfig = "Harvester/configs/${Label}.json"

wsl --cd $repo -- test -f $wslConfig
if ($LASTEXITCODE -ne 0) {
    Write-Error "Config not found in the WSL repo: $repo/$wslConfig"
    exit 1
}

Write-Host "Generating harvest manifest for $Label..."
Write-Host "Config: $repo/$wslConfig"
Write-Host ""

wsl --cd $repo -- python3 python/harvest_plan.py --config $wslConfig --staging $Staging

if ($LASTEXITCODE -ne 0) {
    Write-Error "Manifest generation failed"
    exit 1
}

Write-Host ""
Write-Host "-- Next step: execute in elevated PowerShell (or: C:\Tools\harvest $Label --DryRun) --"
Write-Host "Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass"
Write-Host "& `"C:\Tools\DataArchive\harvest-execute.ps1`" -Manifest `"C:\Tools\DataArchive\Harvester\manifests\harvest-${Label}.jsonl`""
