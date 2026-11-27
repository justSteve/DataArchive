#!/bin/bash
# May and June 2012 Paragon sets: rebuild image -> mount ro -> harvest what Z lacks -> unmount -> drop staging image.
S=$(cd "$(dirname "$0")" && pwd); B=/mnt/d/backup; ST=/mnt/z/Harvest/_image-staging
cd /root/projects/DataArchive
# (no wait loop: a pgrep -f here matched its own launcher and stalled the 2026-11-27 run)
run() { label=$1; desc=$2; shift 2; img=$ST/$label.img
  echo "=== $label: rebuilding"; $S/pbf2raw $img $((0x69d9)) "$@" 2>&1 | tail -3
  mkdir -p /mnt/pimg; ntfs-3g -o ro,norecover,loop $img /mnt/pimg || { echo "MOUNT FAILED $label"; return; }
  ls /mnt/pimg/Users | tr '\n' ' '; echo
  python3 tools/image_harvest.py /mnt/pimg $label "$desc" 2>&1 | tee data/logs/tera1a-$label-harvest.log | head -14
  umount /mnt/pimg && rm -f $img && echo "$label staging image removed"; }
run paragon-20120515 'D:\backup\arc_150512025752827 (Paragon PBF, 2012-05-15)' $B/arc_150512025752827/arc_150512025752827_0001p.00?
run paragon-clientpc-20120615 'D:\backup\ClientPC\arc_150612041250043 (Paragon PBF, client-PC 2012-06-15)' $B/ClientPC/arc_150612041250043/img_0_150612_041356026.pbf $B/ClientPC/arc_150612041250043/img_0_150612_041356026.00?
