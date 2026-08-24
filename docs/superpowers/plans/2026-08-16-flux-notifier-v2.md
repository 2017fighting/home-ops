# Flux → Bark notifier v2 — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the bash polling watcher in `infrastructure/flux-notifier/` with an event-driven pipeline: notification-controller Alerts → generic Provider → stateless Go `bark-forwarder` → Bark, where a new `flux-canary` Kustomization (dependsOn all sibling Kustomizations) preserves v1's "one push when the whole cluster converges" semantics.

**Architecture:** Flux controllers emit events; two Alert CRs (error: all Flux CRs cluster-wide, info: only the canary filtered to `^Applied revision`) route through one generic Provider to the forwarder Deployment, which rewrites Flux's event JSON (`message` field) into Bark's shape (`title`/`body`/`group`) and POSTs to the in-cluster Bark service. Aggregation lives entirely in Flux's `dependsOn` graph.

**Tech Stack:** Go 1.26 (stdlib only, no deps), Docker multi-stage build → GHCR (`ghcr.io/2017fighting/bark-forwarder`), Kubernetes YAML (no Helm), Kustomize, SOPS/age (reuse existing secret), Flux notification API v1beta3. Formatter: prettier.

**Spec:** `docs/superpowers/specs/2026-08-16-flux-notifier-v2-notification-controller-design.md`

## Global Constraints

- Work on branch `feat/flux-notifier-v2` (created in Task 1); merge to `main` only in the deploy task.
- Formatter is **prettier** (`prettier --write`), never yamlfmt. Run on every new/changed YAML before commit (pre-commit hook enforces it).
- Leading `---` document marker on plain manifests; **no** `---` on `*.sops.yaml` files.
- `metadata.namespace` IS set on every namespaced resource we own.
- YAML key order follows `.agents/instructions/sorting.instructions.md`. Every manifest starts with a `#` comment block (after `---`) describing the resource.
- The forwarder uses **stdlib only** (`net/http`, `encoding/json`) — no external Go deps, no `go.sum`.
- **Never write the Bark device key to any committed file in plaintext.** The existing SOPS secret is reused untouched.
- Mutating live-cluster / outward-facing operations (`docker push`, `git push`) happen only in the deploy task and only after user confirmation.
- Image name is exactly `ghcr.io/2017fighting/bark-forwarder:v1.0.0` (public, same path pattern as `ghcr.io/2017fighting/autosubs`).
- notification-controller API version is `v1beta3` (verified live: CRDs at v1beta3, controller deployed by Flux Operator with `--watch-all-namespaces`).

---

### Task 1: Branch + Go forwarder with tests

**Files:**

- Create: `infrastructure/flux-notifier/forwarder/go.mod`
- Create: `infrastructure/flux-notifier/forwarder/main.go`
- Create: `infrastructure/flux-notifier/forwarder/main_test.go`

**Interfaces:**

- Consumes: nothing (first task).
- Produces: `func fluxToBark(ev fluxEvent, group string) barkPush` and `type forwarder struct` with `handler() http.Handler` — later tasks build the image from this exact code. Tests are the offline contract for the JSON mapping.

- [ ] **Step 1: Create branch**

```bash
git checkout -b feat/flux-notifier-v2
```

- [ ] **Step 2: Write go.mod**

Create `infrastructure/flux-notifier/forwarder/go.mod`:

```
module github.com/2017fighting/bark-forwarder

go 1.26
```

- [ ] **Step 3: Write the failing test**

Create `infrastructure/flux-notifier/forwarder/main_test.go`. The Flux event shape is verbatim from notification-controller's `Event` struct (verified in source: fields `involvedObject`, `severity`, `timestamp`, `message`, `reason`, `metadata`, `reportingController`, `reportingInstance`).

```go
package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestFluxToBarkError(t *testing.T) {
	ev := fluxEvent{
		InvolvedObject: objectRef{Kind: "Kustomization", Name: "jellyfin", Namespace: "flux-system"},
		Severity:       "error",
		Message:        "Health check failed after 5m0s, timeout waiting for [Deployment/jellyfin]",
		Reason:         "HealthCheckFailed",
	}
	p := fluxToBark(ev, "Flux")
	if p.Title != "❌ HealthCheckFailed" {
		t.Errorf("title = %q, want %q", p.Title, "❌ HealthCheckFailed")
	}
	if !strings.Contains(p.Body, "Health check failed after 5m0s") {
		t.Errorf("body missing message: %q", p.Body)
	}
	if !strings.Contains(p.Body, "Kustomization flux-system/jellyfin") {
		t.Errorf("body missing object ref: %q", p.Body)
	}
	if p.Group != "Flux" {
		t.Errorf("group = %q, want Flux", p.Group)
	}
}

func TestFluxToBarkInfoApplied(t *testing.T) {
	ev := fluxEvent{
		InvolvedObject: objectRef{Kind: "Kustomization", Name: "flux-canary", Namespace: "flux-system"},
		Severity:       "info",
		Message:        "Applied revision: refs/heads/main@sha1:00fca15b2a4a7442029e9c0196a78261b067e327",
		Reason:         "AppliedRevision",
	}
	p := fluxToBark(ev, "Flux")
	if p.Title != "✅ AppliedRevision" {
		t.Errorf("title = %q, want %q", p.Title, "✅ AppliedRevision")
	}
	if !strings.Contains(p.Body, "main@00fca15") {
		t.Errorf("body should carry short sha: %q", p.Body)
	}
}

func TestHandlerForwards(t *testing.T) {
	var got barkPush
	bark := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.URL.Path, "/devkey") {
			t.Errorf("path = %q, want /devkey prefix", r.URL.Path)
		}
		json.NewDecoder(r.Body).Decode(&got)
		w.WriteHeader(200)
	}))
	defer bark.Close()

	f := &forwarder{barkURL: bark.URL + "/devkey", group: "Flux", client: http.DefaultClient}
	ts := httptest.NewServer(f.handler())
	defer ts.Close()

	resp, err := http.Post(ts.URL+"/hook", "application/json", strings.NewReader(`{
		"involvedObject": {"kind":"HelmRelease","name":"bark","namespace":"bark"},
		"severity":"error","message":"install retries exhausted","reason":"InstallFailed"
	}`))
	if err != nil {
		t.Fatal(err)
	}
	if resp.StatusCode != 200 {
		t.Errorf("status = %d, want 200", resp.StatusCode)
	}
	if got.Title != "❌ InstallFailed" {
		t.Errorf("forwarded title = %q", got.Title)
	}
}

func TestHandlerRejectsBarkFailure(t *testing.T) {
	bark := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(500)
	}))
	defer bark.Close()

	f := &forwarder{barkURL: bark.URL + "/devkey", group: "Flux", client: http.DefaultClient}
	ts := httptest.NewServer(f.handler())
	defer ts.Close()

	resp, err := http.Post(ts.URL+"/hook", "application/json", strings.NewReader(`{"severity":"error","message":"x","reason":"y"}`))
	if err != nil {
		t.Fatal(err)
	}
	if resp.StatusCode == 200 {
		t.Errorf("non-2xx from Bark must propagate so notification-controller retries")
	}
}
```

- [ ] **Step 4: Run test to verify it fails**

Run: `cd infrastructure/flux-notifier/forwarder && go test ./...` Expected: FAIL — `undefined: fluxEvent` / `undefined: forwarder` (build error).

- [ ] **Step 5: Write minimal implementation**

Create `infrastructure/flux-notifier/forwarder/main.go`:

```go
// bark-forwarder: rewrites Flux notification-controller event JSON into Bark
// push JSON. Stateless; the entire behavior is fluxToBark + an HTTP handler.
package main

import (
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"os"
	"strings"
	"time"
)

type objectRef struct {
	Kind      string `json:"kind"`
	Name      string `json:"name"`
	Namespace string `json:"namespace"`
}

type fluxEvent struct {
	InvolvedObject objectRef `json:"involvedObject"`
	Severity       string    `json:"severity"`
	Message        string    `json:"message"`
	Reason         string    `json:"reason"`
}

type barkPush struct {
	Title string `json:"title"`
	Body  string `json:"body"`
	Group string `json:"group"`
}

var sevEmoji = map[string]string{"error": "❌", "info": "✅"}

// shortSha: "Applied revision: refs/heads/main@sha1:<40hex>" -> "main@<7hex>"
func shortSha(msg string) string {
	i := strings.Index(msg, "@sha1:")
	if i < 0 || len(msg) < i+18 {
		return ""
	}
	return msg[strings.LastIndex(msg[:i], "/")+1:i] + "@" + msg[i+6:i+13]
}

func fluxToBark(ev fluxEvent, group string) barkPush {
	emoji := sevEmoji[ev.Severity]
	if emoji == "" {
		emoji = "⚠️"
	}
	body := ev.Message
	if sha := shortSha(ev.Message); sha != "" {
		body = fmt.Sprintf("%s\n(%s 全部收敛)", ev.Message, sha)
	}
	if ev.InvolvedObject.Kind != "" {
		body += fmt.Sprintf("\n%s %s/%s", ev.InvolvedObject.Kind, ev.InvolvedObject.Namespace, ev.InvolvedObject.Name)
	}
	return barkPush{Title: emoji + " " + ev.Reason, Body: body, Group: group}
}

type forwarder struct {
	barkURL string // full URL incl. device key path: http://host:port/<key>
	group   string
	client  *http.Client
}

func (f *forwarder) handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/hook" {
			http.NotFound(w, r)
			return
		}
		var ev fluxEvent
		if err := json.NewDecoder(r.Body).Decode(&ev); err != nil {
			http.Error(w, "bad json: "+err.Error(), 400)
			return
		}
		payload, _ := json.Marshal(fluxToBark(ev, f.group))
		resp, err := f.client.Post(f.barkURL, "application/json; charset=utf-8",
			strings.NewReader(string(payload)))
		if err != nil {
			http.Error(w, "bark unreachable: "+err.Error(), 502)
			return
		}
		resp.Body.Close()
		if resp.StatusCode >= 300 {
			// propagate failure so notification-controller retries the delivery
			http.Error(w, fmt.Sprintf("bark returned %d", resp.StatusCode), 502)
			return
		}
		w.WriteHeader(200)
	})
}

func main() {
	host := envOr("BARK_HOST", "http://bark.bark.svc.cluster.local:8080")
	key := os.Getenv("BARK_KEY")
	if key == "" {
		log.Fatal("BARK_KEY is required")
	}
	f := &forwarder{
		barkURL: host + "/" + key,
		group:   envOr("BARK_GROUP", "Flux"),
		client:  &http.Client{Timeout: 10 * time.Second},
	}
	log.Println("bark-forwarder listening on :8080")
	log.Fatal(http.ListenAndServe(":8080", f.handler()))
}

func envOr(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}
```

- [ ] **Step 6: Run test to verify it passes**

Run: `cd infrastructure/flux-notifier/forwarder && go test ./...` Expected: `ok github.com/2017fighting/bark-forwarder` — all 4 tests PASS.

- [ ] **Step 7: Commit**

```bash
git add infrastructure/flux-notifier/forwarder/
git commit -m "feat(flux-notifier): bark-forwarder — stateless Flux event → Bark JSON rewriter"
```

---

### Task 2: Dockerfile + local build + push to GHCR

**Files:**

- Create: `infrastructure/flux-notifier/forwarder/Dockerfile`

**Interfaces:**

- Consumes: Task 1's `main.go` (module `github.com/2017fighting/bark-forwarder`).
- Produces: image `ghcr.io/2017fighting/bark-forwarder:v1.0.0` in GHCR (public) — Task 3's Deployment references this exact tag.

- [ ] **Step 1: Write Dockerfile**

Create `infrastructure/flux-notifier/forwarder/Dockerfile`:

```dockerfile
# Multi-stage: build with Go, ship a distroless static runtime (nonroot user,
# no shell — matches restricted PodSecurity).
FROM golang:1.26-alpine AS build
WORKDIR /src
COPY go.mod ./
COPY . .
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /bark-forwarder .

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /bark-forwarder /bark-forwarder
USER nonroot:nonroot
ENTRYPOINT ["/bark-forwarder"]
```

- [ ] **Step 2: Build locally**

```bash
cd infrastructure/flux-notifier/forwarder
docker build -t ghcr.io/2017fighting/bark-forwarder:v1.0.0 .
```

Expected: build succeeds. If the base-image pull fails (DPI — same class as the SSH-443 problem, see memory), pull through the Harbor proxy and retag:

```bash
docker pull harbor.example.com:8443/dockerio/library/golang:1.26-alpine
docker tag harbor.example.com:8443/dockerio/library/golang:1.26-alpine golang:1.26-alpine
# same for gcr.io/distroless/static-debian12:nonroot via the quay/k8s proxy if needed,
# then rebuild
```

- [ ] **Step 3: Smoke-test the image locally**

```bash
docker run --rm -d --name bf-test -p 18081:8080 \
  -e BARK_KEY=devkey -e BARK_HOST=http://192.0.2.1:1 ghcr.io/2017fighting/bark-forwarder:v1.0.0
sleep 1
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:18081/hook \
  -H 'Content-Type: application/json' \
  -d '{"severity":"info","message":"Applied revision: refs/heads/main@sha1:00fca15b2a4a7442029e9c0196a78261b067e327","reason":"AppliedRevision"}'
docker logs bf-test 2>&1 | head -3
docker rm -f bf-test
```

Expected: HTTP `502` (Bark unreachable at the dummy IP — correct propagation for retry), logs show `bark-forwarder listening on :8080`.

- [ ] **Step 4: Push to GHCR (confirm with user first — outward-facing)**

```bash
gh auth token | docker login ghcr.io -u 2017fighting --password-stdin
docker push ghcr.io/2017fighting/bark-forwarder:v1.0.0
# first push is private by default; make public (matches autosubs pattern):
gh api -X PATCH /user/packages/container/bark-forwarder -f visibility=public
gh api user/packages/container/bark-forwarder --jq .visibility   # expect: public
```

- [ ] **Step 5: Commit**

```bash
git add infrastructure/flux-notifier/forwarder/Dockerfile
git commit -m "build(flux-notifier): distroless Dockerfile for bark-forwarder"
```

---

### Task 3: Rework flux-notifier manifests (delete v1, add v2)

**Files:**

- Delete: `infrastructure/flux-notifier/configmap.yaml`, `infrastructure/flux-notifier/rbac.yaml`
- Rewrite: `infrastructure/flux-notifier/deployment.yaml` (forwarder Deployment + Service)
- Create: `infrastructure/flux-notifier/provider.yaml`
- Create: `infrastructure/flux-notifier/alert-error.yaml`
- Create: `infrastructure/flux-notifier/alert-info.yaml`
- Modify: `infrastructure/flux-notifier/kustomization.yaml`
- Unchanged: `namespace.yaml`, `secret.sops.yaml` (BARK_KEY reused as-is)

**Interfaces:**

- Consumes: image `ghcr.io/2017fighting/bark-forwarder:v1.0.0` (Task 2); existing Secret `flux-notifier` key `BARK_KEY`.
- Produces: Service `bark-forwarder` port `http` 8080 in ns `flux-notifier`; Provider `bark` (same ns) at `http://bark-forwarder.flux-notifier.svc.cluster.local:8080/hook`; Alerts `flux-error` / `flux-converged` referencing `providerRef: bark`. Task 4's info Alert references Kustomization `flux-canary` by name.

- [ ] **Step 1: Delete v1 files**

```bash
git rm infrastructure/flux-notifier/configmap.yaml infrastructure/flux-notifier/rbac.yaml
```

- [ ] **Step 2: Rewrite deployment.yaml (forwarder Deployment + Service)**

Replace `infrastructure/flux-notifier/deployment.yaml` entirely:

```yaml
---
# bark-forwarder: stateless Flux event → Bark JSON rewriter. notification-
# controller POSTs Flux event JSON here (Provider/bark); we re-map message →
# Bark's title/body/group and POST to the in-cluster Bark service. Replaces the
# v1 bash polling watcher (configmap.yaml + rbac.yaml, deleted). No RBAC and
# no ServiceAccount token (automount off). Image built from forwarder/ in this
# dir; pinned tag, bump per release. BARK_KEY from the SOPS secret.
apiVersion: apps/v1
kind: Deployment
metadata:
  name: bark-forwarder
  namespace: flux-notifier
spec:
  replicas: 1
  selector:
    matchLabels:
      app.kubernetes.io/name: bark-forwarder
  template:
    metadata:
      labels:
        app.kubernetes.io/name: bark-forwarder
    spec:
      automountServiceAccountToken: false
      securityContext:
        runAsNonRoot: true
        runAsUser: 65532
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: forwarder
          image: ghcr.io/2017fighting/bark-forwarder:v1.0.0
          imagePullPolicy: IfNotPresent
          ports:
            - name: http
              containerPort: 8080
          env:
            - name: BARK_KEY
              valueFrom:
                secretKeyRef:
                  name: flux-notifier
                  key: BARK_KEY
            - name: BARK_HOST
              value: http://bark.bark.svc.cluster.local:8080
            - name: BARK_GROUP
              value: Flux
          securityContext:
            allowPrivilegeEscalation: false
            capabilities:
              drop:
                - ALL
          resources:
            requests:
              cpu: 10m
              memory: 16Mi
            limits:
              memory: 32Mi
---
apiVersion: v1
kind: Service
metadata:
  name: bark-forwarder
  namespace: flux-notifier
spec:
  selector:
    app.kubernetes.io/name: bark-forwarder
  ports:
    - name: http
      port: 8080
      targetPort: http
```

- [ ] **Step 3: Create provider.yaml**

Create `infrastructure/flux-notifier/provider.yaml`:

```yaml
---
# generic webhook Provider → bark-forwarder. notification-controller POSTs the
# full Flux event JSON; the forwarder converts to Bark shape (direct Bark
# delivery is impossible — Bark ignores Flux's `message` field, verified
# empirically). Lives in flux-notifier ns so Alert→providerRef (namespace-local)
# and the forwarder Service are all co-located.
apiVersion: notification.toolkit.fluxcd.io/v1beta3
kind: Provider
metadata:
  name: bark
  namespace: flux-notifier
spec:
  type: generic
  address: http://bark-forwarder.flux-notifier.svc.cluster.local:8080/hook
  timeout: 10s
```

- [ ] **Step 4: Create alert-error.yaml**

Create `infrastructure/flux-notifier/alert-error.yaml`:

```yaml
---
# Immediate failure alerts: error-severity events from any Flux CR that matters.
# Kustomizations + GitRepository live in flux-system; HelmReleases live in app
# namespaces (hence namespace: '*'). Replaces v1's 15-min stuck summary with
# per-object pushes — a broken push typically yields 1–3 (HR, its Ks, maybe a
# dependent's DependencyNotReady).
apiVersion: notification.toolkit.fluxcd.io/v1beta3
kind: Alert
metadata:
  name: flux-error
  namespace: flux-notifier
spec:
  providerRef:
    name: bark
  eventSeverity: error
  eventSources:
    - kind: Kustomization
      name: "*"
      namespace: flux-system
    - kind: HelmRelease
      name: "*"
      namespace: "*"
    - kind: GitRepository
      name: flux-system
      namespace: flux-system
```

- [ ] **Step 5: Create alert-info.yaml**

Create `infrastructure/flux-notifier/alert-info.yaml`:

```yaml
---
# Converged push: the ONLY info events forwarded are flux-canary's "Applied
# revision" events. The canary reconciles only after all sibling Ks are Ready at
# the new revision (dependsOn in clusters/home/main.yaml), so one Applied event
# == whole cluster converged. inclusionList drops the canary's periodic
# no-change reconciles ("Reconciliation finished in ...").
apiVersion: notification.toolkit.fluxcd.io/v1beta3
kind: Alert
metadata:
  name: flux-converged
  namespace: flux-notifier
spec:
  providerRef:
    name: bark
  eventSeverity: info
  inclusionList:
    - ^Applied revision
  eventSources:
    - kind: Kustomization
      name: flux-canary
      namespace: flux-system
```

- [ ] **Step 6: Update kustomization.yaml**

Replace `infrastructure/flux-notifier/kustomization.yaml`:

```yaml
---
resources:
  - namespace.yaml
  - secret.sops.yaml
  - deployment.yaml
  - provider.yaml
  - alert-error.yaml
  - alert-info.yaml
```

- [ ] **Step 7: Validate the rendered output**

```bash
kubectl kustomize infrastructure/flux-notifier > /tmp/fn-rendered.yaml
kubectl apply --dry-run=client -f /tmp/fn-rendered.yaml
prettier --check infrastructure/flux-notifier/
```

Expected: dry-run reports the 7 resources created (dry run) with no errors; prettier clean (fix with `--write` if needed — prettier is SOPS-safe per repo memory, but do not hand-edit the sops file).

- [ ] **Step 8: Commit**

```bash
git add -A infrastructure/flux-notifier/
git commit -m "feat(flux-notifier): v2 manifests — Provider/Alerts + forwarder, drop polling script & RBAC"
```

---

### Task 4: flux-canary Kustomization + main.yaml registration

**Files:**

- Create: `infrastructure/flux-notifier/canary/kustomization.yaml`
- Modify: `clusters/home/main.yaml` (append one Kustomization doc at the end)

**Interfaces:**

- Consumes: nothing from Tasks 1–3 (pure Flux wiring), but the Alert `flux-converged` (Task 3) references the name `flux-canary` — this task creates it.
- Produces: Kustomization `flux-canary` (ns `flux-system`) whose `Applied revision` events are the converged signal.

- [ ] **Step 1: Create canary dir**

Create `infrastructure/flux-notifier/canary/kustomization.yaml`:

```yaml
---
# Empty canary: applies nothing (resources: [] is valid kustomize — verified).
# Its only job is to reconcile AFTER all sibling Kustomizations are Ready at
# the latest flux-system revision; the dependsOn wiring lives on the Ks object
# in clusters/home/main.yaml. The "Applied revision" event it then emits is
# forwarded by Alert/flux-converged to Bark as the convergence push.
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources: []
```

- [ ] **Step 2: Append flux-canary Ks to main.yaml**

Append this document to the very end of `clusters/home/main.yaml` (after the `lancache` doc — lancache is currently last of the 46). dependsOn lists **every other Kustomization** in the file (46 entries: today's 46 Ks including `flux-notifier` itself, excluding only `flux-canary`):

```yaml
---
# flux-canary — convergence canary for the Bark notifier. Empty dir (applies
# nothing); reconciles only after ALL sibling Ks are Ready at the latest
# flux-system revision, so its "Applied revision" event == whole cluster
# converged. Alert/flux-converged (infrastructure/flux-notifier/alert-info.yaml)
# forwards exactly that event to Bark.
# MAINTENANCE: every new Kustomization added to this file MUST also be added to
# flux-canary's dependsOn — a missing entry means the convergence push may
# arrive before that app finishes (failures still alert immediately via
# Alert/flux-error).
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: flux-canary
  namespace: flux-system
spec:
  path: ./infrastructure/flux-notifier/canary
  sourceRef:
    kind: GitRepository
    name: flux-system
  interval: 1h
  retryInterval: 10s
  timeout: 5m
  prune: true
  wait: true
  dependsOn:
    - name: infra-sources
    - name: cilium
    - name: kyverno
    - name: metrics-server
    - name: descheduler
    - name: kyverno-policies
    - name: reloader
    - name: gateway-api-crds
    - name: cert-manager
    - name: cluster-issuers
    - name: k8tz
    - name: traefik
    - name: traefik-config
    - name: monitoring
    - name: flux-webhook
    - name: snapshot-controller
    - name: storage
    - name: infra-database
    - name: infra-database-cluster
    - name: authelia
    - name: whoami
    - name: speedtest
    - name: glance
    - name: bark
    - name: vaultwarden
    - name: hapi-hub
    - name: headlamp
    - name: peerbanhelper
    - name: openlist
    - name: gitea
    - name: outline
    - name: hath
    - name: qbittorrent-private
    - name: iyuu
    - name: moviepilot
    - name: mdcng
    - name: lanraragi
    - name: neokikoeru
    - name: syncthing
    - name: gpu-operator
    - name: jellyfin
    - name: autosubs
    - name: immich
    - name: lldap
    - name: flux-notifier
    - name: lancache
```

Notes baked into the decision: `gateway-api-crds` is included even though it sources `GitRepository/gateway-api` — it is still a real convergence dependency (its CRDs gate Traefik routes). `flux-notifier` is included so the forwarder itself is applied before the canary fires — otherwise the first push after this very commit would have no sink.

- [ ] **Step 3: Drift guard — verify dependsOn covers exactly all siblings**

Run in repo root:

```bash
python3 - <<'EOF'
import yaml
docs = list(yaml.safe_load_all(open('clusters/home/main.yaml')))
names = [d['metadata']['name'] for d in docs if d and d.get('kind') == 'Kustomization']
canary = next(d for d in docs if d and d.get('kind') == 'Kustomization' and d['metadata']['name'] == 'flux-canary')
deps = [x['name'] for x in canary['spec']['dependsOn']]
assert 'flux-canary' not in deps, "self-dependency!"
missing = [n for n in names if n != 'flux-canary' and n not in deps]
extra = [n for n in deps if n not in names]
assert not missing and not extra, f"drift: missing={missing} extra={extra}"
print(f"OK: {len(deps)} deps, all {len(names)} Ks covered")
EOF
```

Expected: `OK: 46 deps, all 47 Ks covered`.

- [ ] **Step 4: Validate + commit**

```bash
prettier --check clusters/home/main.yaml infrastructure/flux-notifier/canary/kustomization.yaml
git add clusters/home/main.yaml infrastructure/flux-notifier/canary/
git commit -m "feat(flux-notifier): flux-canary Ks — dependsOn all siblings; Applied event = converged"
```

(prettier fix with `--write` first if it complains.)

---

### Task 5: Rollout (merge, push, live verification)

**Files:** none (operations only)

**Interfaces:**

- Consumes: branch `feat/flux-notifier-v2` with Tasks 1–4 committed; image already in GHCR (Task 2).
- Produces: live v2 notifier; verified ✅ push; clean v1 teardown.

- [ ] **Step 1: Confirm with user, then merge and push**

Ask the user before pushing (outward-facing; triggers live reconciliation).

```bash
git checkout main
git merge --no-ff feat/flux-notifier-v2
GIT_CONFIG_GLOBAL=/dev/null git push https://github.com/2017fighting/home-ops.git main
```

(HTTPS+token push per repo memory — the global insteadOf forces SSH which is DPI-blocked. If `git remote get-url origin` already shows an HTTPS URL with embedded auth or push works plainly, plain `git push origin main` is fine.)

- [ ] **Step 2: Watch convergence live**

```bash
flux get kustomizations -A --watch
```

Watch for: `flux-notifier` applies with the old ConfigMap/SA/ClusterRole pruned (`prune: true` handles it — objects were owned by the same Ks path); `flux-canary` goes Ready **after** all siblings. The first convergence of this commit should push one ✅ with the new sha (the canary's first-ever Applied counts). Then verify the sink:

```bash
kubectl -n flux-notifier get pods,svc
kubectl -n flux-notifier get provider,alert
kubectl -n flux-notifier logs deploy/bark-forwarder --tail=10
```

Expected: pod Running; Provider `bark` Ready True; Alerts `flux-error` + `flux-converged` Ready True; log shows POSTs from notification-controller (or is quiet until the next event).

- [ ] **Step 3: Confirm v1 teardown**

```bash
kubectl -n flux-notifier get deploy,sa,configmap 2>/dev/null
kubectl get clusterrole,clusterrolebinding 2>/dev/null | grep flux-notifier || echo "cluster-scoped v1 RBAC gone"
```

Expected: only Deployment `bark-forwarder`; old `flux-notifier` Deployment, SA, ConfigMap `flux-notifier-script` gone; no flux-notifier ClusterRole/Binding. If the ConfigMap lingers, inspect `kubectl get kustomization -n flux-system flux-notifier` for prune errors.

- [ ] **Step 4: Error-path verification**

Live negative injection (breaking a real Ks) is disproportionate for a homelab; the error path is verified by: (a) the Alert specs being schema-valid and Ready, (b) the forwarder's 502-propagation test (Task 1) proving failed deliveries reach notification-controller's retry loop. The first real failure exercises the path — note this in the final report. Optional with user opt-in: `kubectl -n bark scale deploy/bark --replicas=0`, force any Flux error (or wait for one), observe the retry in `kubectl -n flux-system logs deploy/notification-controller`, then scale back.

- [ ] **Step 5: Final report + memory**

Report: what shipped (files + commits + image), evidence of the ✅ push (phone + forwarder log line), teardown state, known blind spot (the forwarder is its own sink — a crash-loop silences alerts, same single-point as v1). Then save a memory: canary maintenance rule (new Ks in main.yaml → add one line to flux-canary dependsOn) and forwarder image workflow (source at `infrastructure/flux-notifier/forwarder/`, manual `docker build` + `docker push` + `gh api PATCH visibility=public`, tag pinned in deployment.yaml).
