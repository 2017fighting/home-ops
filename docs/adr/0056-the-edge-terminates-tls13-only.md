# The edge terminates TLS 1.3 only — and the certificate is the half that stays classical

Status: Accepted (2026-12-04). Amends ADR-0030 (its Gateway gains a TLS floor it never stated)
and reads the same threat ADR-0054 retired for this repo's SOPS ciphertexts. Nothing about
Cloudflare's side of the connection changes (ADR-0051/0053) and nothing about who may enter
(Access, Authelia, the Gate Classes).

## The trigger, and what it did not claim

NSA's CSA "Immediate Actions to Push Toward PQC" (2026-12-01, PP-26-4956) and the same-day
ONCD/NSA/CISA statement ask for a set of immediate actions, the first server-side one being
**TLS 1.3 with approved post-quantum / hybrid key establishment**. The advisory was prompted by
disclosures from frontier AI laboratories about results that "impact the security of some
cryptographic systems currently in use"; it deliberately named neither the companies nor the
algorithms, and said the findings do **not** present an immediate, widespread threat to deployed
cryptography.

So this ADR does not record "TLS 1.2 was broken in November 2026". It records a version that
was already the cheapest hardening on the list, and that costs one YAML block.

## The measurement that made it a decision

The edge listener had no TLS configuration at all, which means Envoy Gateway's defaults:
TLS 1.2 – 1.3. Probed against the Edge VIP (`192.168.9.64`, SNI `edge.example.com`) on
2026-12-04, before the change:

| Probe | Result |
| --- | --- |
| `-tls1` / `-tls1_1` | `alert protocol version` (alert 70) |
| `-tls1_2` | handshake, `ECDHE-RSA-CHACHA20-POLY1305` |
| `-tls1_3` | handshake |
| `-tls1_3 -groups X25519MLKEM768` | **`Negotiated TLS1.3 group: X25519MLKEM768`** |
| `-tls1_2 -groups X25519MLKEM768` | handshake failure; the same 1.2 attempt with `-groups X25519` succeeds |

The last two rows are the whole argument. The proxy already offered the hybrid KEM — so the PQC
half was in production for any client that asked — but a client that could only do TLS 1.2 was
served a **classical-only** key exchange (`X25519`), silently. That is precisely the
store-now-decrypt-later shape ADR-0054 retired for SOPS: the record exists in a third party's
logs, and the ciphertext only has to become readable *later*.

## Decisions

**D1 — `tls.minVersion: "1.3"` (and `maxVersion: "1.3"`), on `ClientTrafficPolicy/edge`.**
Not "allow 1.2 and rely on Envoy's PQ support", because on this proxy there is no PQ support in
1.2 to rely on (table above). A permitted 1.2 path is a permitted PQ-free path, and a downgrade
target is what an attacker chooses, not what the server prefers.

**What this does not buy: cipher hardening.** The 1.2 handshake in the table completed with
`ECDHE-RSA-CHACHA20-POLY1305` — Envoy's default 1.2 list is ECDHE + AEAD, with no RSA key
exchange and no CBC. So the floor's benefit is exactly one thing, the classical-only key
exchange it removes; anyone claiming "TLS 1.3 also killed the weak ciphers here" is describing
a default that was never in force.

**D2 — `ciphers` and `ecdhCurves` stay unset, deliberately.** `ciphers` is TLS 1.0–1.2 only and
becomes dead configuration (and, per D1, had nothing left to remove). `ecdhCurves` is the trap: the CRD documents its default as
`X25519, P-256`, but the proxy's actual default is Envoy's, which puts `X25519MLKEM768` first —
pinning what the CRD calls "the default" would remove the hybrid group and undo D1. A config
field whose documented default is not its real default is not one to be explicit about.

**D3 — The signature half stays classical, and is recorded as remaining work.** The certificate
served here is RSA-2048 / `sha256WithRSAEncryption` from Let's Encrypt (`CN=example.com`,
`*.example.com`, 90-day). TLS 1.3 makes *key establishment* hybrid; it says nothing about the
certificate, so server authentication is still breakable by a forged signature from a
cryptographically-relevant quantum computer. No setting on this listener can change that — it
needs a PQC-capable CA (ML-DSA certificates, the CSA's separate CA/root action) or a
post-quantum certificate the ACME ecosystem does not issue. "PQ key exchange, classical
signature" is the state of the art, and calling it "post-quantum TLS" would overstate it.

**D4 — The cost is old clients, and it is accepted explicitly.** A TLS 1.2-only client now gets
`alert protocol version` and no page — no fallback, no browser nag, nothing. That set is old
*clients*, not old servers: Android ≤ 9, iOS/tvOS ≤ 12, Java 8 (no TLS 1.3 before 11), OpenSSL
< 1.1.1, Windows 7 SChannel, and the smart-TV / Kodi boxes of that vintage. Everything inside
this cluster that calls the edge over HTTPS is Go, Node, Rust or OpenSSL 1.1.1+ (`cloudflared`
→ `envoy-edge` with SNI `edge.<zone>`, Grafana/Outline/Homarr → `authelia.<zone>`, `punchd` is
Go), so the exposure is the media client on a TV, not the platform. If that box exists and
matters, the revert is deleting the `tls:` block — one line, no version pin, and the listener
returns to 1.2–1.3 on the next reconcile.

**D5 — This is not extended to the backend legs.** No `BackendTrafficPolicy` in this repo
terminates TLS to an application (apps are plaintext HTTP behind the edge), so there is nothing
to floor there. If a backend TLS is added later it inherits Envoy's defaults, not this policy.

## How it is verified

```bash
# 1.3 negotiates, and it is the hybrid group
openssl s_client -connect 192.168.9.64:443 -servername edge.example.com \
  -tls1_3 -groups X25519MLKEM768 </dev/null 2>&1 | grep -i "negotiated TLS1.3 group"
# 1.2 must now be refused: alert 70, not a handshake
openssl s_client -connect 192.168.9.64:443 -servername edge.example.com \
  -tls1_2 -cipher 'ECDHE-RSA-AES128-GCM-SHA256@SECLEVEL=0' </dev/null 2>&1 | grep -i "alert"
```

The second command is the regression test for this ADR: if it starts returning a cipher instead
of an alert, the floor moved and this record is stale.

## What this does not decide

- **Which clients are worth keeping.** The device inventory is the operator's, not the repo's;
  D4 states the exposure and the revert, and never silently grades it.
- **The certificate's key type.** RSA-2048 → ECDSA P-256 would shrink the handshake and drop a
  quantum-vulnerable signature family *later*, but neither is PQ and both are Let's Encrypt's
  issuance, so it is a separate decision with no urgency.
- **Whether the advisory's unnamed findings change the timeline.** If the disclosures become
  public and material, the next step is the certificate (D3) and the cluster's internal TLS,
  not this listener — the listener is already at its floor.
