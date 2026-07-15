#!/bin/sh
set -e

echo "[$(date)] Starting rsync backup to TrueNAS..."
rsync -a --delete /source/ /target/qbittorrent-private/
echo "[$(date)] Backup complete."
du -sh /target/qbittorrent-private/
