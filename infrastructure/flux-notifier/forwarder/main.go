// bark-forwarder: rewrites Flux notification-controller event JSON into Bark
// push JSON. Stateless; the entire behavior is fluxToBark + an HTTP handler.
package main

import (
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"os"
	"sort"
	"strings"
	"sync"
	"time"
)

type objectRef struct {
	Kind      string `json:"kind"`
	Name      string `json:"name"`
	Namespace string `json:"namespace"`
}

type fluxEvent struct {
	InvolvedObject objectRef         `json:"involvedObject"`
	Severity       string            `json:"severity"`
	Message        string            `json:"message"`
	Reason         string            `json:"reason"`
	Metadata       map[string]string `json:"metadata,omitempty"`
}

type barkPush struct {
	Title string `json:"title"`
	Body  string `json:"body"`
	Group string `json:"group"`
}

var sevEmoji = map[string]string{"error": "❌", "info": "✅"}

// reasonEmoji overrides sevEmoji by event reason (e.g. DependencyNotReady is
// severity=info but semantically a warning, not a success).
var reasonEmoji = map[string]string{"DependencyNotReady": "⚠️"}

// shortSha: "refs/heads/main@sha1:<40hex>" -> "main@<7hex>". Works whether the
// input is the metadata revision value or a message embedding it.
func shortSha(msg string) string {
	i := strings.Index(msg, "@sha1:")
	if i < 0 || len(msg) < i+18 {
		return ""
	}
	return msg[strings.LastIndex(msg[:i], "/")+1:i] + "@" + msg[i+6:i+13]
}

// eventRevision: kustomize-controller carries the revision in event metadata
// (key below); fall back to grepping the message for older/other emitters.
func eventRevision(ev fluxEvent) string {
	const revisionKey = "kustomize.toolkit.fluxcd.io/revision"
	if v := ev.Metadata[revisionKey]; v != "" {
		return v
	}
	return ev.Message
}

func fluxToBark(ev fluxEvent, group string) barkPush {
	emoji := reasonEmoji[ev.Reason]
	if emoji == "" {
		emoji = sevEmoji[ev.Severity]
	}
	if emoji == "" {
		emoji = "⚠️"
	}
	body := ev.Message
	if sha := shortSha(eventRevision(ev)); sha != "" {
		body = fmt.Sprintf("%s\n(%s 全部收敛)", ev.Message, sha)
	}
	if ev.InvolvedObject.Kind != "" {
		body += fmt.Sprintf("\n%s %s/%s", ev.InvolvedObject.Kind, ev.InvolvedObject.Namespace, ev.InvolvedObject.Name)
	}
	return barkPush{Title: emoji + " " + ev.Reason, Body: body, Group: group}
}

// aggregator coalesces error-severity events into one push per cycle: the
// first error opens a COALESCE_WINDOW collection timer; at expiry one push
// goes out — the verbatim event for a single object, or a summary (count +
// object list + first message) when several objects failed together (the
// router-outage signature). A DEDUP_WINDOW silence period follows, after
// which the next error starts a fresh cycle. Info events bypass this —
// callers route them straight to the pusher.
type aggregator struct {
	mu       sync.Mutex
	coalesce time.Duration   // how long to collect after the first error
	silence  time.Duration   // extra quiet period after a push
	first    *fluxEvent      // first error of the current cycle
	objects  map[string]bool // distinct object names in this cycle
	timer    *time.Timer     // non-nil from cycle start until silence expiry
	push     func(barkPush)  // captured from the handler that opened the cycle
}

func newAggregator(coalesce, silence time.Duration) *aggregator {
	return &aggregator{
		coalesce: coalesce,
		silence:  silence,
		objects:  map[string]bool{},
	}
}

// add absorbs an error event into the current (or newly opened) cycle.
func (a *aggregator) add(ev fluxEvent, push func(barkPush)) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.timer == nil {
		// Silence expired (or first ever): start a fresh collection cycle.
		a.first = &fluxEvent{InvolvedObject: ev.InvolvedObject, Severity: ev.Severity,
			Message: ev.Message, Reason: ev.Reason}
		a.objects = map[string]bool{ev.InvolvedObject.Name: true}
		a.push = push
		a.timer = time.AfterFunc(a.coalesce, a.flushLocked)
		return
	}
	a.objects[ev.InvolvedObject.Name] = true
}

// flushLocked is the coalesce-timer callback: emit one push, then arm the
// silence timer.
func (a *aggregator) flushLocked() {
	a.mu.Lock()
	first, objects := a.first, a.objects
	push := a.push
	a.first, a.objects, a.push = nil, map[string]bool{}, nil
	// Keep timer non-nil through the silence window so add() swallows.
	a.timer = time.AfterFunc(a.silence, func() {
		a.mu.Lock()
		a.timer = nil
		a.mu.Unlock()
	})
	a.mu.Unlock()
	if push == nil {
		return
	}
	if len(objects) == 1 {
		push(fluxToBark(*first, "Flux"))
		return
	}
	names := make([]string, 0, len(objects))
	for n := range objects {
		names = append(names, n)
	}
	sort.Strings(names)
	body := fmt.Sprintf("%d objects failed together:\n%s\n\nfirst error: %s",
		len(names), strings.Join(names, "\n"), first.Message)
	if first.InvolvedObject.Kind != "" {
		body += fmt.Sprintf("\n%s %s/%s", first.InvolvedObject.Kind,
			first.InvolvedObject.Namespace, first.InvolvedObject.Name)
	}
	push(barkPush{Title: "❌ " + fmt.Sprintf("%d objects failing", len(names)), Body: body, Group: "Flux"})
}

type forwarder struct {
	barkURL string // full URL incl. device key path: http://host:port/<key>
	group   string
	client  *http.Client
	agg     *aggregator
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
		// Errors coalesce through the aggregator (one push per cycle, cross-
		// object summary on bursts); info events push immediately.
		if ev.Severity == "error" && f.agg != nil {
			f.agg.add(ev, f.pushBark)
			w.WriteHeader(200)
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

// pushBark posts one payload; used by the aggregator timer goroutine, where
// there is no HTTP response to propagate failures onto (logged instead).
func (f *forwarder) pushBark(p barkPush) {
	payload, _ := json.Marshal(p)
	resp, err := f.client.Post(f.barkURL, "application/json; charset=utf-8",
		strings.NewReader(string(payload)))
	if err != nil {
		log.Printf("bark unreachable: %v", err)
		return
	}
	resp.Body.Close()
	if resp.StatusCode >= 300 {
		log.Printf("bark returned %d for aggregated push", resp.StatusCode)
	}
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
		agg:     newAggregator(coalesceWindow(), dedupWindow()),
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

// coalesceWindow: COALESCE_WINDOW env as Go duration ("2m") — how long the
// aggregator collects after the first error before pushing.
func coalesceWindow() time.Duration {
	if v := os.Getenv("COALESCE_WINDOW"); v != "" {
		if d, err := time.ParseDuration(v); err == nil {
			return d
		}
		log.Fatalf("invalid COALESCE_WINDOW %q: use a Go duration like 2m", v)
	}
	return 2 * time.Minute
}

// dedupWindow: DEDUP_WINDOW env as Go duration ("15m") — silence after a push
// before a new aggregation cycle may open.
func dedupWindow() time.Duration {
	if v := os.Getenv("DEDUP_WINDOW"); v != "" {
		if d, err := time.ParseDuration(v); err == nil {
			return d
		}
		log.Fatalf("invalid DEDUP_WINDOW %q: use a Go duration like 5m", v)
	}
	return 15 * time.Minute
}
