package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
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

func TestFluxToBarkConverged(t *testing.T) {
	ev := fluxEvent{
		InvolvedObject: objectRef{Kind: "Kustomization", Name: "flux-canary", Namespace: "flux-system"},
		Severity:       "info",
		Reason:         "ReconciliationSucceeded",
		Message:        "Reconciliation finished in 1.19s, next run in 8760h0m0s",
		Metadata:       map[string]string{"kustomize.toolkit.fluxcd.io/revision": "refs/heads/main@sha1:00fca15b2a4a7442029e9c0196a78261b067e327"},
	}
	p := fluxToBark(ev, "Flux")
	if p.Title != "✅ ReconciliationSucceeded" {
		t.Errorf("title = %q, want %q", p.Title, "✅ ReconciliationSucceeded")
	}
	if !strings.Contains(p.Body, "main@00fca15") {
		t.Errorf("body should carry short sha from metadata: %q", p.Body)
	}
}

func TestFluxToBarkDepsNotReady(t *testing.T) {
	ev := fluxEvent{
		InvolvedObject: objectRef{Kind: "Kustomization", Name: "flux-canary", Namespace: "flux-system"},
		Severity:       "info",
		Reason:         "DependencyNotReady",
		Message:        "Dependencies do not meet ready condition, retrying in 5s",
		Metadata:       map[string]string{"kustomize.toolkit.fluxcd.io/revision": "refs/heads/main@sha1:00fca15b2a4a7442029e9c0196a78261b067e327"},
	}
	p := fluxToBark(ev, "Flux")
	if p.Title != "⚠️ DependencyNotReady" {
		t.Errorf("title = %q, want %q", p.Title, "⚠️ DependencyNotReady")
	}
	if !strings.Contains(p.Body, "main@00fca15") {
		t.Errorf("body should carry short sha from metadata: %q", p.Body)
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
		"involvedObject": {"kind":"Kustomization","name":"flux-canary","namespace":"flux-system"},
		"severity":"info","message":"Reconciliation finished in 1.19s, next run in 8760h0m0s",
		"reason":"ReconciliationSucceeded",
		"metadata":{"kustomize.toolkit.fluxcd.io/revision":"refs/heads/main@sha1:00fca15b2a4a7442029e9c0196a78261b067e327"}
	}`))
	if err != nil {
		t.Fatal(err)
	}
	if resp.StatusCode != 200 {
		t.Errorf("status = %d, want 200", resp.StatusCode)
	}
	if got.Title != "✅ ReconciliationSucceeded" {
		t.Errorf("forwarded title = %q", got.Title)
	}
	if !strings.Contains(got.Body, "main@00fca15") {
		t.Errorf("forwarded body should carry short sha from metadata: %q", got.Body)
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

// dedupKey covers kind/namespace/name + reason so distinct failure modes on the
// same object still alert separately.
func TestDedupKey(t *testing.T) {
	ev := fluxEvent{
		InvolvedObject: objectRef{Kind: "HelmRepository", Name: "cnpg", Namespace: "flux-system"},
		Reason:         "ReconcilerError",
	}
	want := "HelmRepository/flux-system/cnpg/ReconcilerError"
	if got := dedupKey(ev); got != want {
		t.Errorf("dedupKey = %q, want %q", got, want)
	}
}

// TestDedup suppresses a repeated error within the window but not a first-time
// error, a different object's error, or any info event.
func TestDedup(t *testing.T) {
	pushes := 0
	bark := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		pushes++
		w.WriteHeader(200)
	}))
	defer bark.Close()

	f := &forwarder{
		barkURL: bark.URL + "/devkey",
		group:   "Flux",
		client:  http.DefaultClient,
		dedup:   newDedup(5 * time.Minute),
	}
	ts := httptest.NewServer(f.handler())
	defer ts.Close()

	post := func(body string) int {
		resp, err := http.Post(ts.URL+"/hook", "application/json", strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		return resp.StatusCode
	}

	cnpgErr := `{"involvedObject":{"kind":"HelmRepository","name":"cnpg","namespace":"flux-system"},
		"severity":"error","message":"failed to fetch Helm repository index: EOF","reason":"ReconcilerError"}`
	traefikErr := `{"involvedObject":{"kind":"HelmRepository","name":"traefik","namespace":"flux-system"},
		"severity":"error","message":"failed to fetch Helm repository index: no such host","reason":"ReconcilerError"}`
	cnpgInfo := `{"involvedObject":{"kind":"HelmRepository","name":"cnpg","namespace":"flux-system"},
		"severity":"info","message":"stored artifact: revision 'sha256:abc'","reason":"ArtifactUpToDate"}`

	if code := post(cnpgErr); code != 200 {
		t.Fatalf("first error should push, status = %d", code)
	}
	if code := post(cnpgErr); code != 200 {
		t.Fatalf("duplicate error should be swallowed (200), status = %d", code)
	}
	if pushes != 1 {
		t.Errorf("pushes after duplicate = %d, want 1", pushes)
	}
	if code := post(traefikErr); code != 200 {
		t.Fatalf("different object error should push, status = %d", code)
	}
	if code := post(cnpgInfo); code != 200 {
		t.Fatalf("info event should push, status = %d", code)
	}
	if code := post(cnpgInfo); code != 200 {
		t.Fatalf("repeated info event should still push (never deduped), status = %d", code)
	}
	if pushes != 4 {
		t.Errorf("pushes = %d, want 4 (first error, other object, 2x info)", pushes)
	}
}

// After the window elapses the same error must alert again — a persistent
// failure should not be silenced forever.
func TestDedupWindowExpiry(t *testing.T) {
	pushes := 0
	bark := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		pushes++
		w.WriteHeader(200)
	}))
	defer bark.Close()

	f := &forwarder{
		barkURL: bark.URL + "/devkey",
		group:   "Flux",
		client:  http.DefaultClient,
		dedup:   newDedup(1 * time.Millisecond),
	}
	ts := httptest.NewServer(f.handler())
	defer ts.Close()

	body := `{"involvedObject":{"kind":"HelmRepository","name":"cnpg","namespace":"flux-system"},
		"severity":"error","message":"EOF","reason":"ReconcilerError"}`
	http.Post(ts.URL+"/hook", "application/json", strings.NewReader(body))
	time.Sleep(10 * time.Millisecond)
	http.Post(ts.URL+"/hook", "application/json", strings.NewReader(body))

	if pushes != 2 {
		t.Errorf("pushes after window expiry = %d, want 2", pushes)
	}
}
