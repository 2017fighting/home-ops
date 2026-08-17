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
