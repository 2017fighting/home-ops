// The 優選 Worker (ADR-0052): what makes a DNS-only published name work at all.
//
// DEPLOYED OUT OF BAND. The edge root's token has no Workers scope, so this file is the source of
// truth and the deploy is one command (`terraform/cloudflare/README.md`, "優選"). Nothing in
// `scripts/checks` can see it; the route it backs is the only thing that references it.
//
// WHAT IT IS FOR. A published name whose record is DNS-only (so the client's resolver, not
// Cloudflare, picks the edge) is refused by the edge — `403`, "DNS points to prohibited IP", error
// 1000 — UNTIL a Worker route matches it. With the route, the hostname is zone traffic, the Worker
// runs, and no Cloudflare-for-SaaS layer is needed at all (measured 2026-12-03; the SaaS route —
// custom hostname + fallback origin — answered 1000 for the same shape and could not fetch a
// tunnel origin at all, `530 / 1016`).
//
// WHY IT FETCHES A DIFFERENT NAME. It cannot fetch the hostname it is serving (the route would
// match again, a self-loop), so it fetches the ingress name this repo derives
// (`local.preferred_origin_hosts`, `origin-<first-label>.<zone>`), and that tunnel ingress rule
// rewrites `Host` back to the public name — which is what lets the EXISTING HTTPRoute serve it:
// no second route, no rename, no `base-url` change on ntfy's iOS clients (ADR-0042).
//
// The derivation below must stay identical to `local.preferred_origin_hosts`: first label prefixed
// with `origin-`, then the zone (last two labels). A public name deeper than one label, or a zone
// with a two-label public suffix, would need that as a constant instead.
//
// Classic (service-worker) syntax on purpose: the Workers Scripts API refuses an ES module body
// posted as `application/javascript` ("Uncaught SyntaxError: Unexpected token 'export'", measured),
// and the module form needs a multipart upload this one-file deploy does not justify.

addEventListener("fetch", (event) => event.respondWith(handle(event.request)));

async function handle(request) {
  const url = new URL(request.url);
  const parts = url.hostname.split(".");
  const zone = parts.slice(-2).join(".");
  url.protocol = "https:";
  url.hostname = `origin-${parts[0]}.${zone}`;
  url.port = "";

  const init = {
    method: request.method,
    headers: request.headers,
    redirect: "manual"
  };
  // A body is only legal for methods that have one; streams pass through untouched.
  if (request.method !== "GET" && request.method !== "HEAD") init.body = request.body;
  return fetch(url.toString(), init);
}
