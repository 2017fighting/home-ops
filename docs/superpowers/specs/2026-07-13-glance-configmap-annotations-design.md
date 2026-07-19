---
title: Glance ConfigMap Migration + Annotation Sync
date: 2026-07-13
status: approved
---

# Glance ConfigMap Migration + Annotation Sync

> **Update (2026-07-19):** The dashboard manifest referenced below as `apps/glance/helmrelease.yaml` has since been **renamed to `apps/glance/glance-helmrelease.yaml`** for naming symmetry with `glance-k8s-helmrelease.yaml`. The two are distinct apps (dashboard + k8s widget backend), not a duplicate deployment. Paths below are unchanged from the original 2026-07-13 record; read the current file at the new name.

## Overview

Two changes to the glance dashboard deployment in home-ops:

1. Extract glance config (glance.yml, startpage.yml) from the PVC into a version-controlled ConfigMap
2. Add `glance/*` annotations to the glance Service so the glance-k8s companion can display the correct name/icon, and filter out non-example.com apps

## Part 1: ConfigMap Extraction

### Current state

- Glance reads config from PVC mounted at `/app/config/` containing `glance.yml`, `startpage.yml`, and an unused `home.yml`
- Binary assets (icons, favicons) remain on a separate PVC at `/app/assets/`

### Change

- Create `apps/glance/configmap.yaml` with keys `glance.yml` and `startpage.yml`, holding the verbatim text of each file
- In `apps/glance/helmrelease.yaml`, change `persistence.config` from `type: persistentVolumeClaim` to `type: configMap` / `name: glance-config`
- Keep `persistence.assets` as-is (PVC, binary files)
- Register the new file in `apps/glance/kustomization.yaml`

The `!include: startpage.yml` directive in glance.yml works because both files land at `/app/config/` from the same ConfigMap.

### Show-if filter update

In `startpage.yml`, widen the `show-if` expression to also:

- Require `glance/url` to contain `example.com` (hide apps without a domain URL)
- Check `glance/hide` annotation (support hiding individual entries)

```yaml
show-if: |
  namespace not in ["kube-system", "kube-node-lease", "kube-public", "flux-system", "cert-manager", "database", "gpu-operator", "networking", "storage", "truenas-csi", "harbor", "dls", "drawio"] and
  ("glance/hide" not in annotations || annotations["glance/hide"] != "true") and
  ("glance/url" in annotations && annotations["glance/url"] contains "example.com")
```

## Part 2: Service Annotations

### Change

Add annotations to the glance Service via app-template's `service.main.annotations`:

```yaml
service:
  main:
    annotations:
      glance/name: Glance
      glance/icon: /assets/icon_huge.png
      glance/url: https://home.example.com
      glance/hide: "true"
      glance/same-tab: "true"
      glance/description: Self-hosted dashboard.
```

- `glance/hide: "true"` ensures glance doesn't appear in its own apps widget
- `glance/name`, `glance/icon`, `glance/url` define how it would look if someone removes the hide flag

## Files

| Action | File                                                                         |
| ------ | ---------------------------------------------------------------------------- |
| Create | `apps/glance/configmap.yaml`                                                 |
| Modify | `apps/glance/helmrelease.yaml` — persistence + service annotations + show-if |
| Modify | `apps/glance/kustomization.yaml` — add configmap.yaml resource               |
