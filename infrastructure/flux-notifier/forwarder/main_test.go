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
