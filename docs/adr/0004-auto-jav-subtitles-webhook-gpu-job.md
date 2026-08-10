# Auto Chinese subtitles for JAV: webhook + ephemeral GPU Job

Status: Accepted (2026-07-30)

When a new video lands in the `JAV` library without a `中文字幕` tag/genre, generate Chinese subtitles automatically with the ChickenRice tool (faster-whisper + ctranslate2, translation mode ja→zh). A non-GPU webhook receiver, triggered by the `jellyfin-plugin-webhook` plugin's ItemAdded event, resolves the item's path/tags/genres via one read-only Jellyfin API call, applies the filter, and spawns a serial GPU Job on cp-1 (Tesla P4, int8) that writes `<basename>.srt` next to the video on the Hardlink Substrate and refreshes the item. The Job exits on completion, releasing VRAM back to emby/immich between runs.

## Considered Options

- **Jellyfin plugin** — rejected: Jellyfin plugins are C# and run in-process with Jellyfin; they cannot host the Python/ctranslate2/torch stack, and a heavy transcription would compete with Jellyfin's own NVENC inside the same process.
- **Webhook payload only, zero Jellyfin API** — rejected: the ItemAdded payload exposes `ItemId`/`Genres`/media-stream languages but not the file `Path`, not `Tags`, and not the library name ([jellyfin-plugin-webhook#303](https://github.com/jellyfin/jellyfin-plugin-webhook/issues/303) still open) — so neither the path nor the tag/library filter can be satisfied from the payload alone.
- **MoviePilot trigger** — rejected: JAV is not ingested via moviepilot, so it is not the upstream event for this library.
- **Filesystem watcher on the NFS library** — rejected: loses the tag/genre/library filter (NFS exposes no Jellyfin metadata), and inotify over NFS is unreliable (would need polling); also must handle "file still copying" settling.
- **Resident GPU worker (Deployment, warm model)** — rejected: the P4 is time-sliced ×4 with emby + immich and time-slicing does not isolate VRAM; a resident ~3 GB whisper model would permanently squeeze the shared 8 GB. New-video volume is ~3/week, so per-file cold start (~15–30 s) is negligible and keeping VRAM free between runs is worth more than warm latency.

## Consequences

- New app namespace `autosubs`: webhook receiver Deployment (no GPU) + a GPU Job template built at runtime by the receiver + a `media` PV/PVC pair to the shared `nova/data/media` Hardlink Substrate (in the app dir, per the storage-deadlock convention in [ADR-0001](0001-hybrid-storage-model.md)) + a read-only models PVC + a SOPS secret for the Jellyfin API token and webhook shared secret.
- The receiver needs minimal RBAC: `create/get/list/watch jobs` in its own namespace. Serialization is enforced by an in-process single worker that runs one Job at a time (concurrency = 1, OOM-safe on the shared GPU); a lost in-memory queue on receiver restart is recovered by the next Jellyfin rescan (idempotent via the `.srt`-exists dedup).
- One container image (`ghcr.io/2017fighting/autosubs`, base `nvidia/cuda:12.2.2-runtime-ubuntu22.04` + cu122 ctranslate2/faster-whisper + ffmpeg + the ChickenRice code + a small FastAPI receiver; models on PVC, not baked in). Kyverno rewrites the pull through Harbor as usual.
- Dedup is file-existence-based (`<basename>.srt` present ⇒ skip), so retries/rescans are idempotent without extra state; the `中文字幕` tag/genre is input-only (never written back).
