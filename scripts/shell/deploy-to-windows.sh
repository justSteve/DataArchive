#!/bin/bash
# Deploy the Windows side of DataArchive to its one Windows home, C:\Tools\DataArchive.
# Run from WSL after any change to scripts/windows/* or python/scan_drive_win.py.
#
#   C:\Tools\DataArchive\            scripts (overwritten from the repo on every deploy)
#   C:\Tools\DataArchive\Harvester\  runtime data: manifests\ progress\ smart\
#                                    (never touched by this script; one copy only)
#   C:\Tools\harvest.cmd             launcher (scripts/windows/harvest.cmd)
#
# C:\Tools\da-mcp.cmd is maintained separately and is not touched here.
#
# Usage:
#   ./scripts/shell/deploy-to-windows.sh
#   ./scripts/shell/deploy-to-windows.sh --dry-run

set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
SRC="$REPO/scripts/windows"
TOOLS="/mnt/c/Tools"
DST="$TOOLS/DataArchive"

DRY_RUN=false
if [[ "${1:-}" == "--dry-run" ]]; then
    DRY_RUN=true
    echo "[DRY RUN]"
fi

if [[ ! -d "$TOOLS" ]]; then
    echo "ERROR: $TOOLS not found (is C: mounted?)" >&2
    exit 1
fi

if [[ "$DRY_RUN" == false ]]; then
    mkdir -p "$DST/Harvester/manifests" "$DST/Harvester/progress" "$DST/Harvester/smart"
fi

copied=0
skipped=0

deploy() {  # deploy <src_file> <dst_file>
    local src_file="$1" dst_file="$2"
    if [ -f "$dst_file" ] && cmp -s "$src_file" "$dst_file"; then
        skipped=$((skipped + 1))
        return
    fi
    echo "  -> ${dst_file#/mnt/c/}"
    if [[ "$DRY_RUN" == false ]]; then
        cp "$src_file" "$dst_file"
    fi
    copied=$((copied + 1))
}

for src_file in "$SRC"/*.ps1 "$SRC"/*.bat; do
    [ -f "$src_file" ] || continue
    deploy "$src_file" "$DST/$(basename "$src_file")"
done

# Windows-native scanner: stdlib-only, run with Windows Python.
deploy "$REPO/python/scan_drive_win.py" "$DST/scan_drive_win.py"

# Launcher lives on C:\Tools so "C:\Tools\harvest <LABEL>" works.
deploy "$SRC/harvest.cmd" "$TOOLS/harvest.cmd"

echo ""
echo "Deployed: $copied files updated, $skipped unchanged"
echo "Target: $DST (launcher: $TOOLS/harvest.cmd)"
