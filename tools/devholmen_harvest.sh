#!/bin/bash
# DevHolmen Paragon set (2014-10-08 backup of the dev PC, kept on RRTI): rebuild the main
# partition image -> mount read-only -> copy to Z what Z lacks -> unmount. [da-plp]
# The staging image is KEPT (Z:\_image-staging\devholmen-2014.img) so the next session can
# go back for folders this pass leaves out; delete it once that is settled.
# Run inside tmux: it takes hours and must outlive the Claude session.
S=$(cd "$(dirname "$0")" && pwd); cd /root/projects/DataArchive || exit 1
SET=/mnt/z/Harvest/RRTI/Backups/DevHolmen/arc_081014204857725
IMG=/mnt/z/_image-staging/devholmen-2014.img; MNT=/mnt/pimg; LABEL=devholmen-2014
echo "=== $(date '+%F %T') rebuilding $IMG"
# first PB record sits at 0x78c5 in this set (0x69d9 in the 2012 sets); volumes in name order
"$S/pbf2raw" "$IMG" 0x78c5 "$SET"/arc_081014204857725_0101p.0?? || echo "CONVERTER REPORTED PROBLEMS (see line above); trying the mount anyway"
ls -la "$IMG"
mkdir -p $MNT
ntfs-3g -o ro,norecover,loop "$IMG" $MNT || { echo "MOUNT FAILED $(date '+%F %T')"; exit 1; }
echo "=== $(date '+%F %T') mounted; root:"; ls -la $MNT
echo "=== Users:"; ls $MNT/Users
echo "=== SQL Server data folders (not harvested in this pass; listed for the next session):"
find "$MNT/Program Files/Microsoft SQL Server" "$MNT/Program Files (x86)/Microsoft SQL Server" -type d \( -iname DATA -o -iname Backup \) -exec sh -c 'echo "$1"; ls -la "$1" | head -60' _ {} \; 2>/dev/null
# everything at the root except Windows, programs and system folders (recycle bins are not kept)
mapfile -t TOPS < <(cd $MNT && for d in */; do d=${d%/}; case "${d,,}" in
  windows|"program files"|"program files (x86)"|programdata|'$recycle.bin'|"system volume information"|recovery|perflogs|msocache|config.msi|'$windows.~bt'|"documents and settings"|boot) ;; *) echo "$d";; esac; done)
echo "=== $(date '+%F %T') harvesting: ${TOPS[*]}"
python3 tools/image_harvest.py $MNT $LABEL 'Z:\Harvest\RRTI\Backups\DevHolmen\arc_081014204857725 (Paragon PBF, DevHolmen dev PC 2014-10-08)' "${TOPS[@]}"
echo "=== $(date '+%F %T') harvest exit $?"
umount $MNT && echo "unmounted; staging image kept at $IMG"
echo "=== DONE $(date '+%F %T')"
