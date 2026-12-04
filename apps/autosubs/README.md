# autosubs

Auto Chinese subtitles for the Jellyfin `JAV` library, via the ChickenRice transcription tool. See [`docs/adr/0004-auto-jav-subtitles-webhook-gpu-job.md`](../../docs/adr/0004-auto-jav-subtitles-webhook-gpu-job.md) for the design and the alternatives that were rejected.

## How it works

1. A new item lands in the `JAV` library → Jellyfin's `jellyfin-plugin-webhook` fires an `Item Added` notification to the receiver.
2. The receiver (`docker/receiver.py`, built from the ChickenRice repo into `ghcr.io/2017fighting/autosubs`) resolves the item with **one** read-only Jellyfin API call and applies the filter:
   - path is under `JAV_ROOT` (`/media/JAV`),
   - `SKIP_TAG` (`中文字幕`) is **not** in the item's Tags **or** Genres,
   - no `<basename>.srt` already sits next to the video.
3. If it passes, the receiver creates a **serial** GPU `Job` on cp-1 (Tesla P4, `int8`, translation mode `ja→zh`) that writes `<basename>.srt` next to the video on the shared media NFS, then refreshes the Jellyfin item. The Job exits, releasing VRAM back to emby/immich. Concurrency is 1 (one Job at a time), so it never OOMs the shared, time-sliced GPU.

## Bring-up (one-time, manual)

### 1. Build & push the image

From the ChickenRice repo (`Faster-Whisper-TransWithAI-ChickenRice`):

```bash
docker build -t ghcr.io/2017fighting/autosubs:latest .
docker push ghcr.io/2017fighting/autosubs:latest
```

Public ghcr package, like the other `ghcr.io/2017fighting/*` images. Pin `IMAGE_TAG` in `configmap.yaml` to a real tag instead of `latest` for GitOps reproducibility.

### 2. Populate the models PVC

The `autosubs-models` claim (`autosubs-models-pvc.yaml`, `snap14d`, ADR-0055) must hold the ChickenRice translation model + the onnx ASMR VAD + the whisper-base feature extractor (same layout as the release `models/` dir). Run a one-off pod that mounts it RW and runs `download_models.py` into it, then the Job mounts it read-only:

```bash
kubectl -n autosubs apply -f - <<'EOF'
apiVersion: batch/v1
kind: Job
metadata:
  name: populate-models
spec:
  template:
    spec:
      restartPolicy: Never
      nodeSelector: { proxy: "true" }
      containers:
        - name: populate
          image: ghcr.io/2017fighting/autosubs:latest
          command: ["python3", "/app/download_models.py"]
          volumeMounts:
            - { name: models, mountPath: /models }
      volumes:
        - name: models
          persistentVolumeClaim: { claimName: autosubs-models }
EOF
```

(Adjust `/app/download_models.py` args so the translate model lands at `/models` root — that's what `MODEL_PATH=/models` points `--model_name_or_path` at.)

### 3. Jellyfin API key + webhook secret

- Dashboard → Administration → **API Keys** → create a key; put it in `autosubs-secret.sops.yaml` as `JELLYFIN_TOKEN`.
- Pick a random shared secret for `WEBHOOK_TOKEN` (same value goes in the webhook URL below).
- Encrypt: `sops --encrypt --in-place apps/autosubs/autosubs-secret.sops.yaml` (Flux decrypts via `sops-age`).

### 4. Install & configure `jellyfin-plugin-webhook`

- Dashboard → Plugins → install **Webhook** (the `jellyfin-plugin-webhook` plugin), restart Jellyfin, then open its config.
- Add a **Generic** destination with the event **Item Added**, pointing at:

  ```
  http://autosubs.autosubs.svc.cluster.local:8000/webhook?token=<WEBHOOK_TOKEN>
  ```

  (in-cluster ClusterIP — no ingress/HTTPRoute needed).

- Set its message format / template to emit `ItemId` (the receiver only needs `ItemId`; `Genres`/`ItemType`/`Name` are handy for logs):

  ```handlebars
  { "NotificationType": "{{NotificationType}}", "ItemId": "{{ItemId}}", "ItemType": "{{ItemType}}", "Name": "{{{Name}}}",
  "Genres": "{{Genres}}" }
  ```

## Verify

```bash
# receiver healthy
kubectl -n autosubs get pod,svc
kubectl -n autosubs logs deploy/autosubs

# after adding a JAV video, watch the Job appear, run, and clean up
kubectl -n autosubs get jobs -w
kubectl -n autosubs logs job/autosubs-<itemid>
```

The `<basename>.srt` appears next to the video on the NFS (visible to Jellyfin + all hardlink-substrate apps); the item refresh makes Jellyfin pick it up.
