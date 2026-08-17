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

// dedupKey identifies an error event by object + reason so distinct failure
// modes on the same object still alert separately.
func dedupKey(ev fluxEvent) string {
	o := ev.InvolvedObject
	return o.Kind + "/" + o.Namespace + "/" + o.Name + "/" + ev.Reason
}

// dedup swallows repeated error-severity events for the same key within a
// window (router/DNS flakes retry 3-5x in ~10s; one push suffices). Info
// events are never deduped — callers check severity before calling.
type dedup struct {
	mu     sync.Mutex
	window time.Duration
	seen   map[string]time.Time
}

func newDedup(window time.Duration) *dedup {
	return &dedup{window: window, seen: make(map[string]time.Time)}
}

// suppress reports whether this key was already seen inside the window,
// recording the sighting otherwise.
func (d *dedup) suppress(key string, now time.Time) bool {
	d.mu.Lock()
	defer d.mu.Unlock()
	if t, ok := d.seen[key]; ok && now.Sub(t) < d.window {
		return true
	}
	// Prune expired entries occasionally so the map stays bounded.
	if len(d.seen) >= 1024 {
		for k, t := range d.seen {
			if now.Sub(t) >= d.window {
				delete(d.seen, k)
			}
		}
	}
	d.seen[key] = now
	return false
}

type forwarder struct {
	barkURL string // full URL incl. device key path: http://host:port/<key>
	group   string
	client  *http.Client
	dedup   *dedup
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
		// Swallow repeated transient errors (router flake retries): same
		// object+reason within the window → ack silently, no Bark push.
		// 200 (not 429) so notification-controller doesn't retry.
		if ev.Severity == "error" && f.dedup != nil &&
			f.dedup.suppress(dedupKey(ev), time.Now()) {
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
		dedup:   newDedup(dedupWindow()),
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

// dedupWindow: DEDUP_WINDOW env as Go duration ("5m"), 0 disables dedup.
func dedupWindow() time.Duration {
	if v := os.Getenv("DEDUP_WINDOW"); v != "" {
		if d, err := time.ParseDuration(v); err == nil {
			return d
		}
		log.Fatalf("invalid DEDUP_WINDOW %q: use a Go duration like 5m", v)
	}
	return 5 * time.Minute
}
