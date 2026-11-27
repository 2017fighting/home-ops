# Direct egress: one address per node, and the address dies with its node

Status: **Accepted** (2026-11-16). **Amends [ADR-0025](0025-egress-identity-from-the-cni.md)**: the
*judge* is unchanged (a pod label, matched by the CNI), but "which address does it leave from" stops
being *one gateway node* and becomes *the node the pod is on*. ADR-0025's §1 ("the gateway node is a
single point of egress") is what this ADR exists to retire — along with the claim, measured false on
2026-11-16, that losing that node degrades to **proxied**: it degrades to nothing at all.

> **Status 2026-11-27 — the pool's bounds are ENFORCED (#399).** This ADR left the pool's size as
> prose (`.80`–`.83`, "leaves one spare for a fourth node"). It is now `egress_pool` in
> `terraform/variables.tf` — one declaration, validated there as a CIDR and read by `scripts/lint.py`
> check 17, which asserts that every `egress_ip` is inside it, that no two nodes declare one address
> (the table-side twin of D2's "one address, one node" — the policy files alone could not see a
> duplicate whose policy was missing), that the node table has not outgrown it, and that it stays
> clear of the Cilium LB pool. The prose above is the decision as it was made; this note is the
> assertion that now holds.

## The problem

ADR-0025 put every `egress: direct` flow through one node, `home-cp-0`, SNATed to one address,
`192.168.9.80`. Its own trap list said what losing that node would cost: "matching pods fall back to
their node's address, which no longer matches the `.80` rule, so they are **proxied**". That is not
what happens.

- **The policy still points at the dead node.** Cilium keeps the failed gateway in its node list until
  the `CiliumNode` object disappears; `pkg/egressgateway/manager.go` reacts to node *add/update/delete*
  only, never to readiness. Talos does not delete Node objects for machines that are gone (Sidero's own
  troubleshooting docs: "Talos Linux doesn't remove Kubernetes nodes automatically"). So the gateways
  candidate set does not change, no re-selection happens, and the datapath keeps sending every gated
  flow to the address of a machine that is not there.
- **The result is a black hole, not a proxy.** `home-cp-0` is a VM; a hung or stopped VM has no
  forwarder and no RST. Gated pods get no internet at all — no announce, no RPC, no tracker scrape.
  Nothing leaves from the VPS IP, so ADR-0025's careful "one silent leak" alert does not fire either:
  the canary's own probe fails, `egress_canary_exit_is_direct` keeps its last value of `1`, and the
  first honest signal is `EgressCanaryBlind` (warning) a quarter of an hour later.
- **And the apps were never on that node to begin with.** Since #199/#217 nothing pins qBittorrent or
  hath to a machine: they float. A failure of the gateway node therefore takes out direct egress for
  the *surviving* nodes while their pods are perfectly healthy — the exact shape the operator hit:
  "qbt 和 hath 部署在其他机器上，也没办法联网". A design whose one node can be re-labelled into a
  single point is a design with a single point.

The Cilium feature does have a plural form, and it is not the answer: `spec.egressGateways` accepts
several gateway entries, but each endpoint is pinned to one of them **by endpoint UID** and re-assigned
only when the matched node set changes. On bare metal that means "when a human deletes the Node object"
— `kubectl delete node home-cp-0` is not a failover mechanism, it is a runbook step. Cilium's own
documented alternative is the commercial Egress Gateway HA (leader election), which this cluster does
not run.

## The decision

**D1 — The direct pool is one address per node, and a pod egresses through its own node.**
`home-cp-0` keeps `192.168.9.80`; `home-cp-1` gets `.81`, `home-cp-2` gets `.82` (all inside
`192.168.9.80/30`, which leaves one spare for a fourth node). Each node carries one
`CiliumEgressGatewayPolicy` whose source selector and gateway selector name **the same hostname**:

```yaml
selectors:
  - podSelector: {matchLabels: {home-ops.example.com/egress: direct}}
    nodeSelector: {matchLabels: {kubernetes.io/hostname: home-cp-1}}
destinationCIDRs: ["0.0.0.0/0"]
egressGateway:
  nodeSelector: {matchLabels: {kubernetes.io/hostname: home-cp-1}}
  egressIP: 192.168.9.81
```

There is no gateway role left to be elected, re-pointed, or fail over: the egress address is a function
of placement. Losing a node loses that node's gated pods (they were on it) and that node's address
(nothing else could have used it) — and nothing else. No timer, no re-assignment, no window.

**D2 — The address lives in the node table.** `terraform/variables.tf`'s per-node `egress_ip` becomes
non-empty for all three nodes, rendered into the machine config as a second address on `ens18`
(`interface_addresses`), i.e. outside DHCP (`.100-.249`) and outside the Cilium LB pool (`.64-.79`).
The address is also the lock: `.81` exists on `home-cp-1`'s interface and nowhere else, so a
misconfigured policy cannot borrow it — Cilium's rule is that the gateway node must own its `egressIP`,
and when it does not, the traffic is **dropped** (`No Egress IP configured`), never SNATed elsewhere.

**D3 — The `home-ops.example.com/egress-gateway` node label is deleted.** Node selection is
`kubernetes.io/hostname`, a fact Kubernetes maintains, not a home-ops word rendered by Terraform into
`machine.nodeLabels`. Two things follow: a rebuilt node cannot come back with the *wrong* gateway
identity, and there is no longer a label whose removal can silently delete the design's single point
into existence (ADR-0025's own drill, "remove the node label", only worked because there was one
gateway).

**D4 — The router's membership test widens to the pool, in one line.** A gated flow is direct because
the router sees its source address inside the direct pool: `sip(192.168.9.80/30) -> direct` in
`config.honk.dae` (the router repo — `router.yaml` there is a read-only mihomo-era snapshot, not a
second source of truth). One rule, one `/30`, and a fourth node needs no router change at all.

**D5 — Directness is never traded for connectivity.** If a gated pod cannot leave from a pool address it
does not leave: no fallback to the proxy, no auto-suspend of the policy on a canary failure. A PT
announce from the VPS IP is the failure this whole line of ADRs exists to prevent, and an automatic
silent fallback is worse than an outage an operator can see. What changes is the *observability*: an
"exit probe cannot leave at all" alert joins `EgressCanaryNotDirect`, so the black hole is named in
minutes rather than discovered after `EgressCanaryBlind`'s quarter of an hour.

**D6 — The node table and the policy file are cross-checked, not remembered.** `scripts/lint.py` gains a
check that every node in Terraform's table with an `egress_ip` has a policy for that hostname with the
same address — in both directions. A node without a policy does not fail loudly in the cluster: its
pods simply lose the label match, masquerade to the node IP and are **proxied**. That is the silent
direction, so it fails in `validate.sh` instead.

**D7 — The canary keeps its judgement and gains a partner rule.** `egress_canary_exit_is_direct` compares
the exit IP an internet echo reports against the router's natmap WAN address; that comparison is
unchanged by this ADR, because all three pool addresses sit behind the same one-line rule and are
LAN-side. The new rule watches the case the old judgement cannot express: the probe leaving *nowhere*.

## Considered Options

**Cilium's `egressGateways` list.** Looks like the shipped answer; it is not. Endpoints pin to a gateway
by UID and only move when the matched node set changes, and on Talos the set never changes after a
machine dies. Measured against the failure it was supposed to cover, it converts "gateway down" into
"gateway down until someone runs `kubectl delete node`".

**One floating `.80` with a health-following label** (kube-vip's `enable_node_labeling` +
`kube-vip.io/has-ip`, or a bespoke labeler): the only option that keeps the identity *one address*
across reschedules, at the price of a new controller, of taking node-label ownership away from Talos'
continuously reconciled `machine.nodeLabels`, and of a handoff window in which two nodes may match.
Cilium also does not re-select an egress IP when a node's addresses change — the policy has to be
re-applied or its matched node set changed — so the failover path is "label moves, policy regenerates,
connections break anyway". Rejected for now: the property it buys is invisible to the outside world,
which sees the WAN address, not `.8x` (one PPPoE link). Recorded here because a future requirement
*keyed on a single source address* would need it.

**Mark the node IPs themselves direct at the router.** Cheapest of all — delete the egress gateway
feature, add three SIP rules for `.10/.11/.12`. Rejected for the same reason ADR-0025 rejected
`interface: ens18`: that address belongs to everything the node sends (kubelet, containerd pulls,
daemon traffic), so the proxy/split-routing design would be deleted as a side effect.

**Auto-degrade on canary failure** (suspend the policy so gated pods fall back to proxied). Rejected by
D5: it makes the leak automatic, and it makes the *silent* failure the designed one.

## What a future reader would otherwise break

1. **The alias belongs in the node table.** Hand-adding `.81` on a node works until that machine is
   rebuilt; then the policy's address is unowned and every gated pod on it is dropped, with the reason
   only visible in Cilium's status (`No Egress IP configured`).
2. **Keep source selector and gateway selector on the same hostname.** They are two fields with one
   meaning. Splitting them (source `hostname: cp-1`, gateway `hostname: cp-0`) reintroduces exactly
   the single point, and the *only* thing that stops it from silently working is D2's physical rule:
   `.80` is not on `home-cp-1`, so the traffic drops rather than leaving from another node's address.
3. **Adding a node is two changes plus zero** — a Terraform `egress_ip`, one policy document, and no
   router edit (that is what the `/30` buys). Check 17 fails if the second is forgotten; the canary
   would only have told you it was proxied.
4. **Do not copy an address onto a second node to "fix" a drop.** Duplicate pool addresses on one L2
   segment are an ARP fight and an ambiguous router rule, not redundancy.
5. **The pool is the router rule's range.** An alias outside `.80-.83` is proxied. Widen
   `sip(...)` and the pool in the same change or not at all.
6. **The canary's judgement is WAN-vs-WAN, deliberately.** Switching a pod from `.80` to `.81` is
   invisible to the internet (one PPPoE link); comparing against a literal pool address would make the
   canary fail on every reschedule and prove nothing.
7. **`hostNetwork` pods are still never direct** — the policy selects Cilium endpoints, and a
   `hostNetwork` pod has none (ADR-0025's precondition, untouched).
8. **This policy stays in its own build root** (`deps: [cilium]`): the CRD it needs is installed by the
   HelmRelease that would otherwise be dry-run-blocked by it.
9. **Deleting a node needs its policy deleted in the same change.** Check 17 is bidirectional precisely
   so a policy is not left pointing at a hostname that no longer exists — that orphan would be invisible
   in the cluster (its source selector matches nothing).

## Consequences

- **New**: two static aliases (`.81`, `.82`) in the node table; three policies in one file; lint check
  17; an "exit probe left nowhere" alert; one router rule change in the router repo; a drill that really
  stops `home-cp-0` to prove the surviving nodes do not notice.
- **Landing order**: the policies presuppose the pool addresses already on the nodes' interfaces — router
  pool rule first (honk-router-eval#2, already live), then `mise run tf-apply` (the addresses), then the
  policies; a Flux apply that wins that race drops cp-1/cp-2's gated pods (`No Egress IP configured`)
  until terraform lands, and rollback mirrors the order.
- **Removed**: the `home-ops.example.com/egress-gateway` node label and its Terraform rendering; "the
  gateway node" as a term with a failure mode; the assumption that losing it degrades to proxied.
- **A gated pod's address changes when it moves.** `.80` no longer follows qBittorrent between nodes.
  This is invisible externally (WAN identity) and costs one connection reset at each reschedule —
  against which the design now survives any single VM.
- **One identity per pool went away.** "All direct traffic leaves from one address" is no longer true,
  and cannot be made true again without the floating-VIP option above. Today nothing needs it; a third
  party that allowlists one IP would.
- **Same blast radius as before for a *missing* rule**: no router rule ⇒ the whole pool is proxied,
  which is `EgressCanaryNotDirect` (critical) within its 5-minute window, per node.

## Implementation record (2026-11-16/17)

Landed ticket-by-ticket (#260–#264) and then proven with a real drill: PVE hard-stopped `home-cp-0`
(VM 110) for ~25 minutes. Everything below cost an hour to learn; the drill's headline is that the
per-node property held exactly as designed — the outages during the window were all pre-existing
landmines the drill detonated, none of them egress.

1. **The landing order matters and is now enforced by prose, not memory.** Router `/30` first (live),
   then `mise run tf-apply` (addresses), then the Flux push of the three policies. The reverse order
   is not a leak but a DROP (`No Egress IP configured`). Recorded in the policy header and the
   Consequences above after the code review caught that it lived only in ticket text.
2. **Cilium does not re-select an egress IP when the address arrives late.** Applied-before-address
   left cp-1's canary with one `absent=1` cycle (its gateway had selected “no egress IP”); it
   self-healed on the next reconciliation, and annotating the policy forces re-selection
   immediately. Cilium's own docs say this (“force a fresh selection by re-applying the policy”) —
   now this file says it too.
3. **`EgressCanaryNoEgress` was live-fired before the drill**: cp-2's policy egressIP patched to
   `.83` → ~3 min to `absent=1` (Cilium re-programming lag) → pending → firing at 3m; restored →
   `absent=0` within one cycle and inactive within a minute. The three-way alert semantics (leak /
   no exit / blind) behave as written.
4. **The drill's real findings were not about egress.** (a) The live kube-dns Deployment still
   referenced the retired `harbor.example.com` registry — Talos-bootstrap-owned, therefore invisible
   to lint 15 — and the first reschedule pulled it into a 502 and took **all pod DNS** down, which
   reads as `absent=1` on every canary at once; `set image` back to `registry.k8s.io` fixed it in
   under a minute. A cluster-wide audit of live harbour references is filed as its own issue. (b)
   Eight VolumeAttachments stuck `attached=true` on the dead node blocked every RWO reschedule
   until force-deleted with stripped finalizers, plus 37 pods stuck Terminating — the #84
   runbook, now exercised on a control-plane node. (c) vmsingle lived on the stopped node, so
   **all alerting was blind** during the window — an observability single point this ADR does not
   fix but the drill made impossible to unsee.
5. **Timings, measured**: node NotReady ~40 s; eviction of cp-0's pods ~6 min; VM start → Ready
   **47 s**; workloads back ~4 min. hath rescheduled to cp-2 and exited through `.82` with no
   operator action anywhere.
