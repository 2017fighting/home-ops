package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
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

// TestDedup suppresses a repeated error within the window but not a first-time
// error, a different object's error, or any info event.

// aggregator-based handler test: errors coalesce into one push per window
// (single object -> its event; multiple objects -> summary), then silence for
// the dedup window; info events bypass aggregation and push immediately.
func TestAggregation(t *testing.T) {
	var mu sync.Mutex
	var pushes []barkPush
	bark := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var p barkPush
		json.NewDecoder(r.Body).Decode(&p)
		mu.Lock()
		pushes = append(pushes, p)
		mu.Unlock()
		w.WriteHeader(200)
	}))
	defer bark.Close()

	f := &forwarder{
		barkURL: bark.URL + "/devkey",
		group:   "Flux",
		client:  http.DefaultClient,
		agg:     newAggregator(50*time.Millisecond, 150*time.Millisecond),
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
	errEvent := func(name, msg string) string {
		return `{"involvedObject":{"kind":"HelmRepository","name":"` + name + `","namespace":"flux-system"},
			"severity":"error","message":"` + msg + `","reason":"ReconcilerError"}`
	}
	cnpgInfo := `{"involvedObject":{"kind":"HelmRepository","name":"cnpg","namespace":"flux-system"},
		"severity":"info","message":"stored artifact: revision 'sha256:abc'","reason":"ArtifactUpToDate"}`

	// Burst of 3 objects inside the coalesce window -> one summary push.
	if code := post(errEvent("cnpg", "failed to fetch index: EOF")); code != 200 {
		t.Fatalf("error while coalescing must be acked 200, got %d", code)
	}
	post(errEvent("traefik", "TLS handshake timeout"))
	post(errEvent("jetstack", "no such host"))
	// Info events must not be held back by the aggregation window.
	post(cnpgInfo)
	time.Sleep(100 * time.Millisecond) // coalesce (50ms) elapses, summary fires

	mu.Lock()
	if len(pushes) != 2 {
		mu.Unlock()
		t.Fatalf("pushes = %d, want 2 (immediate info + delayed summary); got %+v", len(pushes), pushes)
	}
	// Arrival order is info (synchronous, t=0) then summary (t=50ms timer);
	// identify by title rather than assuming order.
	var summary, info *barkPush
	for i := range pushes {
		if strings.Contains(pushes[i].Title, "✅") {
			info = &pushes[i]
		} else {
			summary = &pushes[i]
		}
	}
	if info == nil || info.Title != "✅ ArtifactUpToDate" {
		t.Errorf("info push should bypass aggregation (immediate), got %+v", info)
	}
	if summary == nil {
		t.Fatalf("no summary push arrived; pushes = %+v", pushes)
	}
	if !strings.Contains(summary.Title, "3") {
		t.Errorf("summary title should mention object count: %q", summary.Title)
	}
	for _, name := range []string{"cnpg", "traefik", "jetstack"} {
		if !strings.Contains(summary.Body, name) {
			t.Errorf("summary body should list %s: %q", name, summary.Body)
		}
	}
	if !strings.Contains(summary.Body, "EOF") {
		t.Errorf("summary body should include the first error message: %q", summary.Body)
	}
	mu.Unlock()

	// Silence window (150ms) still open: another error must not open a new
	// cycle nor push.
	mu.Lock()
	pushes = nil
	mu.Unlock()

	post(errEvent("nvidia", "EOF"))
	time.Sleep(100 * time.Millisecond)
	mu.Lock()
	defer mu.Unlock()
	if len(pushes) != 0 {
		t.Errorf("errors within the silence window must not push, got %d", len(pushes))
	}
}

// A lone error (no other object failing) still alerts, verbatim after the
// coalesce window — aggregation must not swallow single-object failures.
func TestAggregationSingleObject(t *testing.T) {
	var mu sync.Mutex
	var pushes []barkPush
	bark := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var p barkPush
		json.NewDecoder(r.Body).Decode(&p)
		mu.Lock()
		pushes = append(pushes, p)
		mu.Unlock()
		w.WriteHeader(200)
	}))
	defer bark.Close()

	f := &forwarder{
		barkURL: bark.URL + "/devkey",
		group:   "Flux",
		client:  http.DefaultClient,
		agg:     newAggregator(50*time.Millisecond, 150*time.Millisecond),
	}
	ts := httptest.NewServer(f.handler())
	defer ts.Close()

	body := `{"involvedObject":{"kind":"Kustomization","name":"jellyfin","namespace":"flux-system"},
		"severity":"error","message":"Health check failed after 5m0s","reason":"HealthCheckFailed"}`
	resp, err := http.Post(ts.URL+"/hook", "application/json", strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	time.Sleep(100 * time.Millisecond)

	mu.Lock()
	defer mu.Unlock()
	if len(pushes) != 1 {
		t.Fatalf("pushes = %d, want 1 (the error itself, delayed by coalesce)", len(pushes))
	}
	if pushes[0].Title != "❌ HealthCheckFailed" {
		t.Errorf("single-error push title = %q, want the verbatim event title", pushes[0].Title)
	}
	if !strings.Contains(pushes[0].Body, "Health check failed") {
		t.Errorf("single-error push body should be the verbatim event: %q", pushes[0].Body)
	}
}

// After silence + coalesce windows fully elapse, a new error starts a fresh
// cycle — persistent failures keep re-alerting, just slowly.
func TestAggregationCycleRestart(t *testing.T) {
	var mu sync.Mutex
	pushes := 0
	bark := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		pushes++
		mu.Unlock()
		w.WriteHeader(200)
	}))
	defer bark.Close()

	f := &forwarder{
		barkURL: bark.URL + "/devkey",
		group:   "Flux",
		client:  http.DefaultClient,
		agg:     newAggregator(30*time.Millisecond, 60*time.Millisecond),
	}
	ts := httptest.NewServer(f.handler())
	defer ts.Close()

	body := `{"involvedObject":{"kind":"HelmRepository","name":"cnpg","namespace":"flux-system"},
		"severity":"error","message":"EOF","reason":"ReconcilerError"}`
	http.Post(ts.URL+"/hook", "application/json", strings.NewReader(body))
	time.Sleep(50 * time.Millisecond) // cycle 1 push fires
	time.Sleep(50 * time.Millisecond) // silence (60ms) fully elapses
	http.Post(ts.URL+"/hook", "application/json", strings.NewReader(body))
	time.Sleep(80 * time.Millisecond) // cycle 2 push fires

	mu.Lock()
	defer mu.Unlock()
	if pushes != 2 {
		t.Errorf("pushes after full cycle restart = %d, want 2", pushes)
	}
}
