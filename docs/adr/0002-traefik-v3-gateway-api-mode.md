# Traefik v3 in Gateway API mode as the edge controller

Status: Superseded by [ADR-0030](0030-envoy-gateway-edge.md) (2026-11-15).

> **This ADR is retained for the record; its conclusion no longer stands.** The edge controller is Envoy Gateway,
> and the gate is a `SecurityPolicy` (ext_authz) object rather than a Traefik entrypoint argument. ADR-0030 records
> why both of this ADR's premises expired — Authelia shipped `/api/authz/ext-authz/`, and the "one line of static
> config" gate turned out to be verifiable only by scraping a string.

We keep Traefik as the edge controller but drive it with Gateway API CRDs (Traefik v3's Gateway API provider) rather than replacing it. The original plan crossed out self-deployed Traefik and floated kgateway, but Traefik v3 satisfies the "use Gateway API" goal while preserving the existing Authelia forward-auth wiring — switching to Cilium Gateway or kgateway would require re-plumbing Authelia forward-auth, which has no standard Gateway API binding yet. Real client IP is preserved via `externalTrafficPolicy=Local` on the Traefik Gateway Service (Cilium honors it, no SNAT).

## Considered Options

- **Cilium Gateway** — one component (Cilium is already the CNI), but Authelia forward-auth has no standard Gateway API binding; would need an auth sidecar or a SecurityPolicy extension ref. Weaker middleware ecosystem.
- **kgateway (Envoy)** — Gateway API-native with strong external-auth (ExtAuth); the plan's floated option. Rejected as the newer project with fewer homelab references.
- **nginx-gateway-fabric** — Gateway API on familiar nginx semantics; no decisive advantage over keeping Traefik's existing integration.

## Consequences

- "Adopt Gateway API" and "keep Traefik" are no longer in tension — Traefik v3 reconciles both. Future readers should not treat Traefik's presence as a failure to migrate to Gateway API.
- Authelia forward-auth carries forward unchanged from the current cluster.
