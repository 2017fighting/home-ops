"""The lint's whole contract: the reader, every numbered check, the CLI, the real tree.

THREE SEAMS, all of them the ones a caller crosses:

  `lintrepo.Index`       the file source — every tracked path, and the bytes of
                         the in-scope ones. Two adapters build one: `git_index(root)`
                         in production (the git index read off the disk), a dict in
                         a test. `Snapshot.from_index` is the one constructor above
                         it, and nothing in the result says which adapter built it —n                         which is why the two can be compared with `==` below.
  `checks.ORDER`         the checks — one `Check(name, number, fn)` record each
                         (#410) — and the cases that judge them: each class names the
                         ONE check it crosses (`CHECK = checks.<name>`, or a Gate
                         Class record through `GateRecordCase.RECORD`), builds the
                         shared spine, and edits the one file its check is about.
                         `checks.evaluate` — the REPORT's interface, every check in
                         ORDER — is crossed only by `SpineIntegrityTest` (the spine
                         alone is green; report order), the reader/report/CLI
                         contract classes and the golden. A neighbour firing on a
                         clean spine is caught once, there, rather than by reddening
                         every other check's case.
  `scripts/lint.py`      the CLI — exit code and streams, plus the golden line.

WHY A SPINE AT ALL. Several checks fail unless a declaration EXISTS somewhere in
the tree (14's "no storage class declared", 16's frozen record, 17's node table,
13's pool bounds). A two-file fixture would therefore be judged by those checks
rather than by the one under test, so the spine below is the smallest tree that
is green on every check, and each case deletes or edits exactly one thing.

WHY EVERY FIXTURE IS A TREE PLUS A STAGING AREA (#330). The reader judges what
git is TRACKING — the index, which `git ls-files` reports — not the working tree
(scripts/lintrepo.py, "WHAT THIS GATE JUDGES"): the file set comes from
`git ls-files` intersected with the scope patterns, so a fixture states its file
set the same way git does — as the `tracked` set of the `Index` it builds. A
fixture is therefore a TREE PLUS what is staged for it, and the two must be moved
together or a case silently tests the wrong thing (a file written but not staged
is a scratch copy the gate declines to judge; a file staged but not written is
cannot-run). `FixtureTree` owns both and every check case extends it, so a new
case states which of these it means instead of calling bare `write()`:

  `self.write(rel, body)`                write AND commit (the normal edit)
  `self.write(rel, body, commit=False)`  a scratch copy: on disk, not committed
  `self.committed(*rels)`                stage WITHOUT writing the file
  `self.patch(rel, old, new)`            edit a staged file in place
  `self.delete(rel)`                     a staged deletion: gone from BOTH
  `self.untrack(rel)`                    `git rm --cached`: on disk, not staged
  `self.lose(rel)`                       still staged, gone from the disk

A case about the SCOPE itself belongs with the reader, not with a check:
`SnapshotContractTest` (the patterns, the one file source, and the two adapters
agreeing), `ScopeMatcherTest` (the matchers against a real glob) and `GitScopeTest`
(real git — staging, ignore rules, the real tree). `GitScopeTest` works on throwaway
copies of this checkout's commit (`checkout()`); the one case that mutates the real
worktree writes a single untracked file and removes it with `addCleanup`, because
that is the arrangement the ticket is about on the tree where it matters.

WHY THE SPINE MIRRORS THE REAL REPO. It carries the App Registry's two
steps and an edge patch, a Casdoor Site table that agrees with the rows, one
egress node with its policy, the Cloudflare root's own `locals`/`variables` HCL
reduced to its two owners (#333), and the frozen record's files — i.e. every shape
a check reads, and nothing else. Extend it when a check starts reading a new kind
of file; that friction is the point.

ONE CLASS PER CHECK, IN ORDER SEQUENCE. Every ORDER check has a class whose `CHECK` names
its function (or, for the Gate Class's five records, a `GateRecordCase` whose `RECORD`
names the record), and the class asserts that check's exact labels over the shared
SPINE. A case whose claim is a BOUNDARY — "12 names the shape and 6 declines" — still
crosses its own check as `self.findings()` and calls the neighbour by name for the
declined half, so the claim names both checks instead of inferring them from a label
list. `SpineIntegrityTest` owns the two evaluate-level fixture claims: the spine is
green on every check, and a report orders by `ORDER` rather than by check numbering.

The classes that predate that convention keep their own `*_lines()` helpers that call
`checks.<name>(snapshot)` directly (`RowSchemaTest`, `RegistrationGraphTest`,
`PublicSurfaceTest`, `KeyOrderTest`, `SopsRecipientTest`, `YamlDoorTest`,
`ProtocolBoundaryTest`, `AdrNumbersTest`, `DocsCommandTest`); each still crosses one
check's seam, and a new ORDER check is expected to get a class with
`CHECK = checks.<name>` in ORDER sequence. The convention is not enforced by a
meta-test — coverage is a review habit, and `unrecorded_checks()` already fails a
public check that never reached `ORDER`.

Each class opens with the anchors it edits — the exact strings, whose indentation is
part of the match — so a case never greps for a fragment:

  `RowSchemaTest`      check 1b judges TWO files against their own templates, so a
                       case edits a row and asserts the finding came from 1b; the
                       class also pins the structure that makes it one schema and
                       not two (one `ROW_FIELDS`, two rosters).
  `RegistrationGraphTest`  check 4d judges the MERGE of both registries, one case per
                       loop SHAPE, each asserting the exact PATH named.
  `PublicSurfaceTest` check 18's replacement (ADR-0051) reads `locals.tf` and
                       `tunnel.tf`, so a case edits one of them and asserts the exact
                       list of labels.

`EgressTest` pins only check 17's adapter — which files it hands the model, and that the
LB pool arrives from `ippool.yaml` — while the rules live in
`scripts/tests/test_egressmodel.py`, where a regression fails in the model that broke.

Both ResourceSets' templates are in the spine — including the `dig` defaults and the
`extraNsLabels` range — and so is the Cloudflare root's `locals.tf`/`tunnel.tf`, in the
same `SPINE` dict: ONE spine, extended by each ticket, never a second one. A template
edit that changes the row interface fails in `RowSchemaTest` before the real tree
notices, and a spine edit that breaks the public-surface derivation fails in
`PublicSurfaceTest` the same way.

The one case that does NOT use a fixture tree is the golden: it runs
`scripts/lint.py` over this checkout and compares stdout with
`fixtures/lint/main.stdout`. Registering an app changes that line, on purpose —
update it in the same commit (the add-app skill says so).

Usage: uv run scripts/tests/test_lint.py   (also in validate.sh)
"""

import argparse
import ast
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import inspect
import io
import os
import base64
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import tokenize
import unittest
import unittest.mock
from typing import ClassVar

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
REPO = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

import buildroots  # noqa: E402
import checks  # noqa: E402
from checks import _common as checks_common  # noqa: E402
from harness import git, hermetic_git_env, module_imports  # noqa: E402
import lint  # noqa: E402
import lintrepo  # noqa: E402
import registrytemplate  # noqa: E402
import reporead  # noqa: E402
import routemodel  # noqa: E402
import yamlshape  # noqa: E402

GOLDEN = HERE / "fixtures" / "lint" / "main.stdout"

SPINE: dict[str, str] = {
    # ---- the App Registry: two rows, two steps, the edge patch it owns ----
    "clusters/home/app-registry.yaml": """\
        apiVersion: fluxcd.controlplane.io/v1
        kind: ResourceSet
        metadata:
          name: app-registry
          namespace: flux-system
        spec:
          inputs:
            - name: authelia
              path: apps/authelia
              edge: gated
              gateGroups: [auth_admins]
              deps:
                - name: edge
            - name: casdoor
              path: apps/casdoor
              edge: sso
              deps:
                - name: edge
            - name: spine
              path: apps/spine
              edge: sso
              deps:
                - name: edge
            # The directory the gated rows' ext-auth calls (the ReferenceGrant in its dir is
            # the gated row's third half), registered so apps/voidauth is not a dangling dir.
            - name: voidauth
              path: apps/voidauth
              edge: sso
              deps:
                - name: edge
          steps:
            - name: namespace
              timeout: 2m
              resourcesTemplate: |
                ---
                apiVersion: v1
                kind: Namespace
                metadata:
                  name: << inputs.name >>
                  labels:
                    kustomize.toolkit.fluxcd.io/prune: disabled
                    fluxcd.controlplane.io/prune: disabled
                    <<- range $k, $v := inputs | dig "extraNsLabels" (dict) >>
                    << $k >>: << $v | quote >>
                    <<- end >>
            - name: app
              timeout: 5m
              resources:
                - apiVersion: kustomize.toolkit.fluxcd.io/v1
                  kind: Kustomization
                  metadata:
                    name: << inputs.name >>
                    namespace: flux-system
                    annotations:
                      kustomize.toolkit.fluxcd.io/prune: disabled
                      fluxcd.controlplane.io/prune: disabled
                  spec:
                    path: ./<< inputs.path >>
                    interval: 1h
                    dependsOn: << inputs.deps | toJson >>
                    postBuild:
                      substituteFrom:
                        - kind: ConfigMap
                          name: cluster-settings
                    patches:
                      - target:
                          kind: HTTPRoute
                        patch: |-
                          apiVersion: gateway.networking.k8s.io/v1
                          kind: HTTPRoute
                          metadata:
                            name: edge-parentref-patch-target
                          spec:
                            parentRefs:
                              - name: edge
                                namespace: networking
                                sectionName: websecure
        """,
    # ---- the pivot: an infra row a registry dep can resolve, plus the one
    # ---- infra component with a route and a Gate Class of its own -------
    "clusters/home/infra-pivot.yaml": """\
        apiVersion: fluxcd.controlplane.io/v1
        kind: ResourceSet
        metadata:
          name: infra-pivot
          namespace: flux-system
        spec:
          inputs:
            - name: edge
              path: infrastructure/edge
            - name: flux-webhook
              path: infrastructure/flux-webhook
              edge: machine
              wait: false
          resources:
            - apiVersion: kustomize.toolkit.fluxcd.io/v1
              kind: Kustomization
              metadata:
                name: << inputs.name >>
                namespace: flux-system
              spec:
                path: ./<< inputs.path >>
                sourceRef:
                  kind: GitRepository
                  name: << inputs | dig "source" "flux-system" >>
                timeout: << inputs | dig "timeout" "5m" >>
                wait: << inputs | dig "wait" true >>
                dependsOn: << inputs | dig "deps" list | toJson >>
                postBuild:
                  substituteFrom:
                    - kind: ConfigMap
                      name: cluster-settings
        """,
    "infrastructure/flux-webhook/httproute.yaml": """\
        apiVersion: gateway.networking.k8s.io/v1
        kind: HTTPRoute
        metadata:
          name: flux-webhook
        spec:
          hostnames: ["flux-webhook.${cluster_domain}"]
          rules:
            - backendRefs:
                - name: webhook-receiver
                  port: 80

        """,
    "clusters/home/hardlink-substrate.yaml": """\
        apiVersion: fluxcd.controlplane.io/v1
        kind: ResourceSet
        metadata:
          name: hardlink-substrate
          namespace: flux-system
        spec:
          inputs: []
        """,
    # ---- one app that exercises chart source, route backend, service ----
    "apps/spine/helmrelease.yaml": """\
        apiVersion: helm.toolkit.fluxcd.io/v2
        kind: HelmRelease
        metadata:
          name: spine
        spec:
          chartRef:
            kind: OCIRepository
            name: app-template
          releaseName: spine
          values:
            service:
              main:
                ports:
                  http:
                    port: 8080
        """,
    "apps/spine/httproute.yaml": """\
        apiVersion: gateway.networking.k8s.io/v1
        kind: HTTPRoute
        metadata:
          name: spine
        spec:
          hostnames: ["spine.${cluster_domain}"]
          rules:
            - backendRefs:
                - name: spine
                  port: 8080
        """,
    # ---- the portal: an app with a route, and the one policy table -------
    "apps/authelia/helmrelease.yaml": """\
        apiVersion: helm.toolkit.fluxcd.io/v2
        kind: HelmRelease
        metadata:
          name: authelia
        spec:
          chartRef:
            kind: OCIRepository
            name: app-template
          releaseName: authelia
          values:
            service:
              main:
                ports:
                  http:
                    port: 9091
        """,
    "apps/authelia/httproute.yaml": """\
        apiVersion: gateway.networking.k8s.io/v1
        kind: HTTPRoute
        metadata:
          name: authelia
        spec:
          hostnames: ["authelia.${cluster_domain}"]
          rules:
            - backendRefs:
                - name: authelia
                  port: 9091
        """,
    "apps/casdoor/helmrelease.yaml": """\
        apiVersion: helm.toolkit.fluxcd.io/v2
        kind: HelmRelease
        metadata:
          name: casdoor
        spec:
          chartRef:
            kind: OCIRepository
            name: app-template
          releaseName: casdoor
          values:
            service:
              main:
                ports:
                  http:
                    port: 8000
        """,
    "apps/casdoor/httproute.yaml": """\
        apiVersion: gateway.networking.k8s.io/v1
        kind: HTTPRoute
        metadata:
          name: casdoor
        spec:
          hostnames: ["casdoor.${cluster_domain}"]
          rules:
            - backendRefs:
                - name: casdoor
                  port: 8000
        """,
    # ---- the policy table: the Sites the gate answers from (ADR-0078) --
    "apps/casdoor/init-data-configmap.yaml": """\
        apiVersion: v1
        kind: ConfigMap
        metadata:
          name: casdoor-init-data
          namespace: casdoor
        data:
          init-data.json: |
            {
              "sites": [
                {"domain": "authelia.${cluster_domain}", "casdoorApplication": "gate-bypass", "publicPaths": ["/"]},
                {"domain": "casdoor.${cluster_domain}", "casdoorApplication": "gate-bypass", "publicPaths": ["/"]},
                {"domain": "spine.${cluster_domain}", "casdoorApplication": "gate-bypass", "publicPaths": ["/"]},
                {"domain": "flux-webhook.${cluster_domain}", "casdoorApplication": "gate-bypass", "publicPaths": ["/"]}
              ],
              "applications": [
                {"name": "gate", "clientId": "gate", "redirectUris": []},
                {"name": "gate-bypass", "clientId": "gate-bypass", "redirectUris": []}
              ],
              "permissions": [
                {"name": "gate", "users": ["people/zhao"], "resources": ["gate"], "effect": "Allow", "state": "Approved", "isEnabled": true},
                {"name": "gate-bypass", "users": ["*"], "resources": ["gate-bypass"], "effect": "Allow", "state": "Approved", "isEnabled": true}
              ]
            }
        """,
    # The SOPS overlay check 25 reads only for its KEY SET (values stay ciphertext);
    # check 21 reads the stanza's `enc` header, which must decode to a post-quantum one.
    "apps/casdoor/init-data.sops.yaml": """\
        apiVersion: v1
        kind: Secret
        metadata:
          name: casdoor-init-secrets
        stringData: {}
        sops:
          age:
            - recipient: age1pq1fixture
              enc: |
                -----BEGIN AGE ENCRYPTED FILE-----
                YWdlLWVuY3J5cHRpb24ub3JnL3YxCi0+IG1sa2VtNzY4eDI1NTE5IFlXSmoK
                -----END AGE ENCRYPTED FILE-----
        """,
    # ---- the edge: the policies check 4c asserts -------------------------
    # The gate is per gated row (ADR-0091 D3 amended): authelia is the fixture's gated app.
    "apps/authelia/securitypolicy.yaml": """\
        apiVersion: gateway.envoyproxy.io/v1alpha1
        kind: SecurityPolicy
        metadata:
          name: gate-ext-auth
          namespace: authelia
        spec:
          targetRefs:
            - group: gateway.networking.k8s.io
              kind: HTTPRoute
              name: authelia
          extAuth:
            failOpen: false
            headersToExtAuth: ["cookie", "authorization", "x-forwarded-for", "x-forwarded-proto"]
            http:
              backendRefs:
                - name: voidauth
                  namespace: voidauth
                  port: 3000
              path: /api/authz/forward-auth
              headersToBackend:
                - Remote-User
                - Remote-Email
                - Remote-Name
                - Remote-Groups
        """,
    # The third half of the gated row: the ReferenceGrant (in the BACKEND's namespace) that
    # admits apps/authelia's SecurityPolicy to VoidAuth's Service. Without it the policy is
    # accepted=False while the edge serves the name ungated — the mdcng deploy, 2026-12-20.
    "apps/voidauth/helmrelease.yaml": """\
        apiVersion: helm.toolkit.fluxcd.io/v2
        kind: HelmRelease
        metadata:
          name: voidauth
        spec:
          chartRef:
            kind: OCIRepository
            name: app-template
          releaseName: voidauth
          values:
            service:
              main:
                ports:
                  http:
                    port: 3000
        """,
    "apps/voidauth/httproute.yaml": """\
        apiVersion: gateway.networking.k8s.io/v1
        kind: HTTPRoute
        metadata:
          name: voidauth
        spec:
          hostnames: ["auth.${cluster_domain}"]
          rules:
            - backendRefs:
                - name: voidauth
                  port: 3000
        """,
    "apps/voidauth/referencegrant.yaml": """\
        apiVersion: gateway.networking.k8s.io/v1beta1
        kind: ReferenceGrant
        metadata:
          name: ext-auth
          namespace: voidauth
        spec:
          from:
            - group: gateway.envoyproxy.io
              kind: SecurityPolicy
              namespace: authelia
          to:
            - group: ""
              kind: Service
              name: voidauth
        """,
    "infrastructure/edge/clienttrafficpolicy.yaml": """\
        apiVersion: gateway.envoyproxy.io/v1alpha1
        kind: ClientTrafficPolicy
        metadata:
          name: edge
          namespace: networking
        spec:
          targetRefs:
            - kind: Gateway
              name: edge
          clientIPDetection:
            xForwardedFor:
              trustedCIDRs: ["10.244.0.0/16"]
        """,
    "infrastructure/edge/envoyproxy.yaml": """\
        apiVersion: gateway.envoyproxy.io/v1alpha1
        kind: EnvoyProxy
        metadata:
          name: edge
        spec:
          provider:
            type: Kubernetes
            kubernetes:
              envoyService:
                type: LoadBalancer
                loadBalancerIP: 192.168.9.64
        """,
    # ---- storage: the two classes every reference must resolve to -------
    "infrastructure/storage/storageclass.yaml": """\
        apiVersion: storage.k8s.io/v1
        kind: StorageClass
        metadata:
          name: truenas-nfs-retain
        provisioner: driver.truenas.com
        """,
    "infrastructure/storage/snapshotclass.yaml": """\
        apiVersion: snapshot.storage.k8s.io/v1
        kind: VolumeSnapshotClass
        metadata:
          name: truenas-csi
        driver: driver.truenas.com
        deletionPolicy: Retain
        """,
    # ---- the VIP pool: bounds, the comment table and the data table -----
    "infrastructure/cilium/ippool.yaml": """\
        apiVersion: cilium.io/v2alpha1
        kind: CiliumLoadBalancerIPPool
        metadata:
          name: default-pool
          annotations:
            home-ops.internal/vip-ownership: |
              - address: 192.168.9.64
                owner: envoy-edge
                pinned_in: infrastructure/edge/envoyproxy.yaml
        spec:
          blocks:
            - start: 192.168.9.64
              stop: 192.168.9.79
        """,
    # ---- egress: the node table and its one policy ----------------------
    "terraform/variables.tf": """\
        variable "cluster_name" {
          type    = string
          default = "home"
        }

        variable "egress_pool" {
          type    = string
          default = "192.168.9.80/30"
          validation {
            condition     = can(cidrnetmask(var.egress_pool))
            error_message = "egress_pool must be a CIDR block."
          }
        }

        variable "nodes" {
          type = map(object({
            egress_ip = optional(string, "")
          }))
          default = {
            "cp-0" = { egress_ip = "192.168.9.80" }
          }
        }
        """,
    "infrastructure/egress-gateway/policy.yaml": """\
        apiVersion: cilium.io/v2
        kind: CiliumEgressGatewayPolicy
        metadata:
          name: egress-cp-0
        spec:
          selectors:
            - nodeSelector:
                matchLabels:
                  kubernetes.io/hostname: home-cp-0
          egressGateway:
            nodeSelector:
              matchLabels:
                kubernetes.io/hostname: home-cp-0
            egressIP: 192.168.9.80
        """,
    # ---- the Cluster Domain (check 26, ADR-0082) ----
    # THREE FILES because check 26 asserts three independent things, and each fails silently
    # on its own: the value EXISTS (`cluster-settings`, and SOPS leaves the KEY readable from
    # the ciphertext, so no key is needed to judge it), the ROOT sync DECRYPTS it (the JSON6902
    # patch), and each rendered Kustomization SUBSTITUTES from it (the `postBuild` above).
    # Deliberately NO `sops:` stanza: a fixture is not ciphertext, and check 21 judges a
    # stanza's recipient — a fake one would be a second claim to keep true.
    "clusters/home/flux-system/cluster-settings.sops.yaml": """\
        ---
        apiVersion: v1
        kind: ConfigMap
        metadata:
          name: cluster-settings
          namespace: flux-system
        data:
          cluster_domain: example.com
        """,
    "clusters/home/flux-system/flux-instance.yaml": """\
        ---
        apiVersion: fluxcd.controlplane.io/v1
        kind: FluxInstance
        metadata:
          name: flux
          namespace: flux-system
        spec:
          kustomize:
            patches:
              - target:
                  kind: Kustomization
                patch: |-
                  - op: add
                    path: /spec/decryption
                    value:
                      provider: sops
                      secretRef:
                        name: sops-age
        """,
    "clusters/home/flux-system/kustomization.yaml": """\
        ---
        apiVersion: kustomize.config.k8s.io/v1beta1
        kind: Kustomization
        resources:
          - cluster-settings.sops.yaml
          - flux-instance.yaml
        """,
    # ---- the Cloudflare derivation: check 18 READS this, never runs it --
    # ONE fixture for both tickets that need it: #331's row schema records that `edge`
    # is read OUTSIDE its ResourceSet's template and cites this path (a fixture without
    # it makes that citation unassertable), and #333 compares the sets this block
    # derives with the rows and routes. The full derivation, because the comparison is
    # what makes the citation true — a stub would satisfy #331 alone and describe
    # nothing.
    # ---- the public surface: `public_surface` READS this, never runs it ------
    # (ADR-0051 replaced check 18, which modelled the whole Cloudflare derivation. What is
    # left is ONE set — the names a row said `public: true` for — projected onto the three
    # surfaces that still exist, so the fixture is the derivation the check pins and not a
    # description of surfaces that no longer exist.)
    "terraform/cloudflare/locals.tf": """\
        # `edge:` is NOT read here (ADR-0051): the Gate Class no longer names a Cloudflare
        # surface. It is the citation for the field, and this line is why the citation holds.
        locals {
          cluster_domain_token = "$${cluster_domain}"

          all_route_hosts = {
            for owner, hosts in merge(local.app_hosts, local.infra_hosts) :
            owner => [for host in hosts : replace(host, local.cluster_domain_token, var.zone_name)]
          }

          public_rows = { for name, row in local.all_rows : name => try(row.public, false) }

          public_hosts = toset(flatten([
            for owner, hosts in local.all_route_hosts : hosts
            if lookup(local.public_rows, owner, false)
          ]))

          preferred_hosts = toset([
            for owner, hosts in local.all_route_hosts : hosts
            if lookup(local.preferred_rows, owner, false)
          ])
          preferred_origin_hosts = { for host in local.preferred_hosts : host => "origin-${host}" }
          preferred_cdn          = "cdn.${var.zone_name}"
          preferred_fallback     = "fallback.${var.zone_name}"

          extra_public_hosts = toset(["router-ssh.${var.zone_name}"])

          public_host_list      = sort(tolist(setunion(local.public_hosts, local.extra_public_hosts)))
          public_http_host_list = sort(tolist(local.public_hosts))
          waf_skip_host_list = sort(tolist(setunion(
            local.public_host_list,
            values(local.preferred_origin_hosts),
          )))

          # ADR-0063: the certificate gate's ONE list — the CA association (`mtls.tf`) and the
          # WAF block (`waf.tf`) both read it.
          mtls_rows = { for name, row in local.all_rows : name => true if try(row.mtls, false) }
          mtls_hosts = toset(flatten([
            for owner, hosts in local.all_route_hosts : hosts
            if lookup(local.mtls_rows, owner, false)
          ]))
          mtls_host_list = sort(tolist(local.mtls_hosts))
        }
        """,
    # Present so the citation case has a TRACKED file that mentions no row field: `edge` and
    # `public` both cite `locals.tf`, and this is the "reader moved to the wrong file" case's
    # counterpart.
    "terraform/cloudflare/variables.tf": """\
        variable "zone_name" {
          description = "Public domain served through the tunnel."
          type        = string
          default     = "example.com"
        }
        """,
    "terraform/cloudflare/tunnel.tf": """\
        # The ingress derives every HTTP name from `local.public_http_host_list`, the one
        # rowless origin from `local.extra_public_hosts`, and the records from
        # `local.public_host_list`. A hostname typed here is what the check exists to catch.
        resource "cloudflare_zero_trust_tunnel_cloudflared_config" "edge" {
          config = {
            ingress = concat(
              [for host in local.public_http_host_list : { hostname = host }],
              [for host in local.extra_public_hosts : { hostname = host }],
              [{ service = "http_status:404" }],
            )
          }
        }

        resource "cloudflare_dns_record" "public" {
          for_each = toset(local.public_host_list)
        }
        """,
    # The serving half of a preferred name (ADR-0053): the custom hostname and the fallback
    # origin that Cloudflare requires before it will activate one. `custom_origin_server` and
    # `local.preferred_fallback` are the two references `public_surface` pins.
    "terraform/cloudflare/saas.tf": """\
        resource "cloudflare_custom_hostname" "preferred" {
          for_each = local.preferred_hosts

          hostname             = each.key
          custom_origin_server = local.preferred_origin_hosts[each.key]
        }

        resource "cloudflare_custom_hostname_fallback_origin" "preferred" {
          count  = length(local.preferred_hosts) > 0 ? 1 : 0
          origin = local.preferred_fallback
        }

        resource "cloudflare_dns_record" "preferred_fallback" {
          count   = var.manage_dns && length(local.preferred_hosts) > 0 ? 1 : 0
          name    = local.preferred_fallback
          type    = "A"
          content = "192.0.2.1"
        }
        """,
    # The certificate gate's two declarations (ADR-0063): the enforcing rule and the CA's
    # hostname association. `public_surface` pins that the rule is DERIVED, sits ABOVE the
    # public-name skip, and pins an issuer/fingerprint identity; that the association reads the
    # same `local.mtls_host_list`; and that the certificate set comes from a resource.
    "terraform/cloudflare/waf.tf": """\
        locals {
          mtls_fingerprints = [for cert in cloudflare_client_certificate.device : cert.fingerprint_sha256]
          mtls_rules = length(local.mtls_host_list) == 0 ? [] : [{
            ref        = "block-mtls"
            action     = "block"
            expression = "not cf.tls_client_auth.cert_verified or not (cf.tls_client_auth.cert_fingerprint_sha256 in {}) and http.host in {}"
          }]
        }

        resource "cloudflare_ruleset" "zone_custom" {
          zone_id = var.zone_id
          name    = "default"
          kind    = "zone"
          phase   = "http_request_firewall_custom"

          rules = concat(
            local.mtls_rules,
            [
              {
                ref        = "bypass-class-skip"
                action     = "skip"
                expression = "http.host in {}"
              },
            ],
          )
        }
        """,
    "terraform/cloudflare/mtls.tf": """\
        resource "cloudflare_certificate_authorities_hostname_associations" "mtls" {
          count     = length(local.mtls_host_list) > 0 ? 1 : 0
          zone_id   = var.zone_id
          hostnames = local.mtls_host_list
        }

        resource "cloudflare_client_certificate" "device" {
          for_each      = { for path in fileset("${path.module}/client-certs", "*.csr") : trimsuffix(basename(path), ".csr") => path }
          zone_id       = var.zone_id
          csr           = file("${path.module}/client-certs/${each.value}")
          validity_days = 3650
        }
        """,
    # ---- the database set: one inert target + the Cluster role ---------
    "infrastructure/database/cnpg-cluster/pg-grafana.yaml": """\
        apiVersion: postgresql.cnpg.io/v1
        kind: Database
        metadata:
          name: pg-grafana
          namespace: database
        spec:
          name: grafana
          owner: grafana
        """,
    "infrastructure/database/cnpg-cluster/role-password-grafana.sops.yaml": """\
        apiVersion: v1
        kind: Secret
        metadata:
          name: grafana-role-password
          namespace: database
        type: Opaque
        """,
    "infrastructure/database/cnpg-cluster/cluster-pg.yaml": """\
        apiVersion: postgresql.cnpg.io/v1
        kind: Cluster
        metadata:
          name: pg-cluster
          namespace: database
        spec:
          instances: 1
          managed:
            roles:
              - name: grafana
                passwordSecret:
                  name: grafana-role-password
        """,
    # ---- prose the VIP scan reads --------------------------------------
    "CONTEXT.md": "glossary\n",
    "docs/adr/0001-x.md": "an ADR\n",
}

SPINE["infrastructure/cilium/ippool.yaml"] = (
    "#   .64  Edge VIP     envoy-edge          pinned\n" + SPINE["infrastructure/cilium/ippool.yaml"]
)


def write(root: pathlib.Path, rel: str, body: str) -> pathlib.Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


# A manifest the gate WOULD report if it judged it (`[storage]`, check 14: an
# undeclared storage class). The scope cases below use it because they ask whether
# the gate SEES a file, not what it thinks of one — so the file has to be one whose
# verdict is unambiguous if it were seen.
SCRATCH_MANIFEST = """\
    ---
    apiVersion: v1
    kind: PersistentVolumeClaim
    metadata:
      name: scratch
    spec:
      storageClassName: truenas-nfs-retian
      resources:
        requests:
          storage: 1Gi
    """


def checkout(dest: pathlib.Path) -> None:
    """Copy THIS checkout's commit into `dest` as a real git repository.

    The file list is `git ls-files` from the real repo (so it is what git is
    tracking, not this disk) and the CONTENT is this disk (so a case judges the
    reader as it is being edited). `.gitignore` comes along, which is what makes
    the ignore cases real: they run git, not a simulation of it.

    No commit object is created — the INDEX is enough for `git ls-files`, and
    committing would need a configured identity. That is also the proof of what
    the gate reads: every case below stages and never commits, so a verdict that
    moves on `git add` alone has been moved by the index.
    """
    for rel in sorted(lintrepo.git_ls_files(REPO)):
        src, dst = REPO / rel, dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink():
            dst.symlink_to(os.readlink(src))
        else:
            shutil.copy2(src, dst)
    subprocess.run(
        ["git", "-C", str(dest), "init", "-q"],
        check=True,
        capture_output=True,
        env=hermetic_git_env(),
    )
    git(dest, "add", "-A")


# `hermetic_git_env` and `git` are `scripts/tests/harness.py`'s, shared with the other suites
# that drive fixture repositories (#477). The reasoning — a hook exports `GIT_DIR`, so `-C` is a
# lie unless the child's environment is stripped, and this suite once staged its fixtures into
# the developer's REAL index that way — is stated there, once.


def verdict(root: pathlib.Path) -> list[str]:
    """The finding lines `scripts/lint.py` reports for one root.

    `lint.run()` itself — not a re-implementation — with the header dropped so the
    green case is `[]` and the red one is the findings.
    """
    return lint.run(root)[0].splitlines()[1:]


def snap_shaped(fn) -> bool:
    """A check's SHAPE: exactly one parameter, `snap`, and findings back.

    The shape is what tells a check from the readers that also take a snapshot
    (`rows`, `route_hosts`, `pivot_rows`) and return other things — by the
    annotation rather than by a list here that would drift. The module qualifier is
    dropped because a case's own probe writes `list[lintrepo.Finding]` where
    a check in `scripts/checks/` writes `list[Finding]`; the element type is what is being read.

    Shape is NOT what says whether a record is owed — publicness is
    (`unrecorded_checks`, #410).
    """
    sig = inspect.signature(fn)
    returns = str(sig.return_annotation).replace("lintrepo.", "")
    return list(sig.parameters) == ["snap"] and returns.endswith("list[Finding]")


def unrecorded_checks(module=checks) -> list[str]:
    """The ORDER rule: PUBLIC snap-shaped functions a `Check` record failed to claim.

    Publicness, not shape, is what owes a record (#410): a helper takes a leading
    underscore (`_find`, `_egress_*`, `_cf_*`), so a check split into pieces — the
    refactor #411 asks for — adds no records, while a check nobody recorded (the
    failure mode of a merge that appended a section and forgot the tuple) is named
    here. Both directions are asserted in `ReportContractTest`.

    Empty means the module agrees with its `ORDER`.
    """
    recorded = {check.name for check in module.ORDER}
    return sorted(
        name
        for name, fn in inspect.getmembers(module, inspect.isfunction)
        if not name.startswith("_") and snap_shaped(fn) and name not in recorded
    )


# `check 4b` / `checks 4b`, as the documents write it. The `\b` before "check" is what
# keeps `precheck 2>/dev/null` (scripts/wizard-openwrt-log-intake.sh) and `health_check
# 5s` (infrastructure/dns/configmap-corefile.yaml) out of the citation vocabulary.
CITATION_RE = re.compile(r"\bchecks? (\d+[a-z]?)\b")

# The suffixes a citation is written in: the markdown that argues, the manifests whose
# comments explain a field, and the Python/shell/HCL beside them.
CITATION_SUFFIXES = {".md", ".yaml", ".yml", ".py", ".sh", ".toml", ".tf"}

# Skipped trees: git's own store, the schema cache, and the dependency directories a
# checkout does not carry.
CITATION_SKIP = {".git", ".kubeconform-cache", "node_modules", ".venv"}

# A number the documents cite and NO record may claim: 15 retired with its subject in
# #228 (ADR-0026) and is deliberately not reused — ADR-0028, `.mise/config.toml` and
# `infrastructure/k8tz/helmrelease.yaml` still cite it as history, so the citation is
# real and the check is gone, which is exactly the hole this set keeps open.
# Numbers whose SUBJECT retired, so the number stays a hole: citing one in prose is history
# rather than a broken reference. 15 retired with its subject (#228, ADR-0026) and 18 with
# `scripts/cfmodel.py` (ADR-0051) — the Cloudflare comparison of Terraform's three
# class-derived surfaces, gone because the derivation went. Neither number is reused, and
# `public_surface` (the small check that replaced 18) declares None like the Gate Class's five.
# 25 retired with Casdoor's two-layer `init_data.json` and 4b with Casdoor's Site table
# (both 2026-12-16, when Casdoor was deleted and ADR-0085's OPA table became the policy).
RETIRED_NUMBERS = {"15", "18", "25", "4b"}


# The two SHAPE IDIOMS #416 left in the readers, as CODE rather than as prose: `x or {}`
# falls back only when `x` is FALSY, so a truthy non-mapping (`spec: 7`, `metadata: [1]`, a
# rule written as a string) reaches `.get` on an int and raises out of the pre-push gate;
# and `if not isinstance(x, ...): continue` drops a value the walk cannot use.
#
# The scan below blanks STRING and COMMENT tokens first, because the modules quote both
# idioms in their own explanations of what they stopped doing — a scan that counted those
# would demand a comment on a comment.
OR_EMPTY_GET = re.compile(r"\bor \{\}\)\.get\(")

# The modules the LINT GATE runs that read PARSED YAML DOCUMENTS: `scripts/checks/` reads the
# repository's manifests, `gatemodel.py` reads the Authelia ConfigMap's payload and Envoy
# policies, and `egressmodel.py` reads the Cilium egress policies (`#417` moved check 17's
# policy walk there, so the rule follows the code) — each is a document the same way (a
# `policy: 7` in the Authelia payload and a `spec: 7` on a policy both reached `.get` on an
# int).
#
# NOT in the list, each for a reason that is stated rather than implied:
#   * `tfread.py` reads HCL TEXT, where `attrs.ok` is the typed guard and there is no
#     document to read a shape off (`cfmodel.py` read the same way until ADR-0051 retired
#     it; the check that replaced it does not parse HCL at all);
#   * `registrationgraph.py` holds no document: its input is the graph (row names to dep
#     names) that check 4d has already extracted, so it never reaches `.get` on a shape;
#   * the cluster-side audits (`ns-audit.py`, `pv-audit.py`, `pvc-audit.py`, `va-audit.py`,
#     `spegel-verify.py`, `image-audit.py`) read OBJECTS A CLUSTER RETURNED, not committed
#     documents: their input is runtime state that their own contract suite
#     (`validate:test-audits`) pins, and #416's sweep was scoped to the gate this module is.
CHECK_MODULES = tuple(
    f"checks/{path.name}" for path in sorted((SCRIPTS / "checks").glob("*.py"))
)
DOCUMENT_READERS = (
    *CHECK_MODULES,
    "dbsetsmodel.py",
    "egressmodel.py",
    "gatemodel.py",
    "registrytemplate.py",
    "routemodel.py",
    "rowschemamodel.py",
    "storagemodel.py",
    "vipmodel.py",
    "yamlshape.py",
)


def comment_lines(source: str) -> set[int]:
    """The 1-based lines that carry a `#` comment."""
    return {t.start[0] for t in tokenize.generate_tokens(io.StringIO(source).readline) if t.type is tokenize.COMMENT}


def or_empty_get_reads(source: str) -> list[tuple[int, bool]]:
    """Every `(x or {}).get(...)` in `source`'s CODE, with whether it is explained.

    `True` means a comment shares the line or sits on the one above it — the line says why
    the value is ALREADY a mapping, which is the only case the idiom is still right in.
    Lines inside a string (a docstring, an error message) are not CODE and are skipped.
    """
    rows = [list(line) for line in source.splitlines()]
    commented = comment_lines(source)
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type not in (tokenize.COMMENT, tokenize.STRING):
            continue
        (start_line, start_col), (end_line, end_col) = token.start, token.end
        for lineno in range(start_line, end_line + 1):
            row = rows[lineno - 1]
            first = start_col if lineno == start_line else 0
            last = end_col if lineno == end_line else len(row)
            for i in range(first, min(last, len(row))):
                row[i] = " "
    return [
        (lineno, lineno in commented or (lineno - 1) in commented)
        for lineno, row in enumerate(rows, 1)
        if OR_EMPTY_GET.search("".join(row))
    ]


def bare_shape_skips(source: str) -> list[tuple[int, bool]]:
    """Every `if <an isinstance test>: continue` in `source`, with whether it is explained.

    THE OTHER HALF of the shape rule, listed in ONE place because it is a claim about the
    whole module: `_read_level` answers a nested field (absent is a fact, another shape is a
    finding), and these are the walk sites that meet a value they cannot use and skip it.
    Each one is a DECLINE — the sentence below it is not sayable about the value — so each
    one owes a reason, on its line or the line above: which other check owns the shape, or
    what makes the value genuinely nothing to say about.

    Only `continue` is scanned, and only a single-statement body: the same guard written as
    `return`, or as a comprehension filter, is a different shape of code (it leaves a
    function or builds a list rather than skipping an entry) and is judged by the check
    whose document it is. And only `scripts/checks/` is scanned, for the reason stated on
    `DOCUMENT_READERS`: the cluster-side audits are separate tools with their own suite.
    """
    commented = comment_lines(source)
    skips: list[tuple[int, bool]] = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.If) and len(node.body) == 1 and isinstance(node.body[0], ast.Continue)):
            continue
        tests = ast.walk(node.test)
        if not any(isinstance(n, ast.Call) and getattr(n.func, "id", "") == "isinstance" for n in tests):
            continue
        # The reason sits on the `if`, on the `continue` (where a one-line body has no room),
        # or on the line above the `if`.
        lines = {node.lineno, node.end_lineno, node.end_lineno - 1}
        skips.append((node.lineno, bool(lines & commented) or node.lineno - 1 in commented))
    return sorted(skips)


def cited_numbers(root: pathlib.Path) -> set[str]:
    """Every check number the repository's own text cites.

    The INDEPENDENT oracle for `Check.number`: read off the files a human wrote, never
    from the records being judged.
    """
    cited: set[str] = set()
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix not in CITATION_SUFFIXES:
            continue
        if CITATION_SKIP & set(path.relative_to(root).parts):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        cited.update(CITATION_RE.findall(text))
    return cited - RETIRED_NUMBERS


class FixtureTree(unittest.TestCase):
    """A fixture file set plus the COMMIT that says what the gate judges (#330).

    PURE IN MEMORY: `files` is the tree, `tracked` is what git would report for it,
    and `snapshot()` builds one `Index` from both. A case that needs the real git
    adapter constructs it explicitly — `lintrepo.git_index(root)` — which is what
    `SnapshotContractTest`'s git cases do, because they are about the adapter.
    """

    spine: dict[str, str] = {}
    #: The ONE check a case crosses (`checks.<name>`), or None for `checks.evaluate` — the
    #: whole report, which only `SpineIntegrityTest`, the contract classes and the golden
    #: cross. A class that sets it routes `findings()/labels()/messages()` through that check;
    #: the Gate Class's classes use `GateRecordCase.RECORD` instead.
    CHECK: ClassVar[Callable[["lintrepo.Snapshot"], list[lintrepo.Finding]] | None] = None

    def setUp(self) -> None:
        self.files: dict[str, str] = {
            rel: textwrap.dedent(body) for rel, body in self.spine.items()
        }
        self.tracked = set(self.spine)
        # A subclass that needs the REAL git adapter gives itself a temp dir and
        # writes the spine to it; the in-memory cases leave this None.
        self.root: pathlib.Path | None = None
        # Memoize `findings()` for the current `(tracked, files)` state so pairing
        # `assert_only(label)` with `messages()` does not re-read the same check (or report).
        self._eval_cache: tuple[frozenset[str], tuple[tuple[str, str], ...], list[lintrepo.Finding]] | None = None

    # -- the commit -------------------------------------------------------

    def snapshot(self) -> "lintrepo.Snapshot":
        return lintrepo.Snapshot.from_index(
            lintrepo.Index(frozenset(self.tracked), dict(self.files)),
            root=self.root or "/repo",
        )

    def committed(self, *rels: str) -> None:
        """Add paths to the commit without writing them (a tracked-only state)."""
        self.tracked.update(rels)

    def untrack(self, rel: str) -> None:
        """`git rm --cached`: the file stays in `files`, the commit loses it."""
        self.tracked.discard(rel)

    def delete(self, rel: str) -> None:
        """A committed deletion: gone from tree AND from the commit."""
        self._unlink(rel)
        self.files.pop(rel, None)
        self.tracked.discard(rel)

    def lose(self, rel: str) -> None:
        """The incomplete checkout: still in the commit, gone from the tree."""
        self._unlink(rel)
        self.files.pop(rel, None)

    def _unlink(self, rel: str) -> None:
        """Remove from the disk copy too, when this fixture has one."""
        if self.root is not None and (self.root / rel).exists():
            (self.root / rel).unlink()

    # -- the tree ---------------------------------------------------------

    def write(self, rel: str, body: str, commit: bool = True) -> None:
        """Write a fixture file, and commit it unless it is a scratch copy."""
        self.files[rel] = textwrap.dedent(body)
        if self.root is not None:
            write(self.root, rel, body)
        if commit:
            self.tracked.add(rel)

    def patch(self, rel: str, old: str, new: str) -> None:
        """Replace one anchored fragment, indentation written exactly as it appears."""
        body = self.files[rel]
        self.assertIn(old, body, f"{rel} does not contain the anchor the case patches")
        self.assertIn(rel, self.tracked, f"{rel} is not part of this fixture's commit")
        self.files[rel] = body.replace(old, new, 1)

    # -- the verdict ------------------------------------------------------

    def findings(self) -> list[lintrepo.Finding]:
        """This check's findings when `CHECK` is set, else `checks.evaluate`'s report."""
        key_tracked = frozenset(self.tracked)
        key_files = tuple(sorted(self.files.items()))
        if self._eval_cache is None or self._eval_cache[:2] != (key_tracked, key_files):
            check = type(self).CHECK
            if check is not None:
                evaluated = list(check(self.snapshot()))
            else:
                evaluated, _counts = checks.evaluate(self.snapshot())
            self._eval_cache = (key_tracked, key_files, evaluated)
        return list(self._eval_cache[2])

    def labels(self) -> list[str]:
        """The sorted finding labels — the shape `assert_only` compares."""
        return sorted(f.check for f in self.findings())

    def messages(self) -> list[str]:
        """The finding texts in report order, for a case that asserts on wording."""
        return [f.msg for f in self.findings()]

    def assert_only(self, label: str, message: str = "") -> None:
        """Exactly one finding, under `label`. `message` says what the case is about."""
        self.assertEqual(self.labels(), [label], message or f"expected one [{label}] finding")


# ---------------------------------------------------------------------------
# The reader's contract. `Index` is the only thing in the lint that touches the
# environment, so what a check may rely on is pinned here: parsed documents,
# raw text, the tracked set, and the three verdicts a read can produce.
# ---------------------------------------------------------------------------


class SnapshotContractTest(FixtureTree):
    """The reader's contract, judged THE COMMIT against the scope patterns.

    Everything here is a statement about the ONE file source (#330): what the
    snapshot holds is the intersection of the commit with `lintrepo.MANIFEST_SCOPE`
    / `EXTRA_SCOPE`, and the three verdicts a read can produce — a document, an
    empty document, cannot-run.

    Both adapters are exercised here: `self.snapshot()` builds the in-memory one, and
    the cases about the GIT adapter call `lintrepo.git_index(self.root)` on a
    `git init`-ed copy of the same spine (`setUp` writes it to a temp dir). That is
    the seam's whole point — a case that is about the production adapter says so by
    constructing it, instead of flipping a flag on the base class.
    """

    def setUp(self) -> None:
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        for rel, body in self.spine.items():
            write(self.root, rel, body)
        self.git_fixture()

    def git_fixture(self) -> None:
        """`git init` the temp tree and stage it, so `git_index` has a real index.

        The INDEX is enough for `git ls-files` and committing would need a configured
        identity, which is also the proof of what the gate reads: every git case
        stages and never commits, so a verdict that moves on `git add` alone has been
        moved by the index.
        """
        subprocess.run(
            ["git", "-C", str(self.root), "init", "-q"],
            check=True,
            capture_output=True,
            env=hermetic_git_env(),
        )
        git(self.root, "add", "-A")

    def stage(self) -> None:
        """Re-stage the temp tree after a case wrote to it (a `git add -A`)."""
        git(self.root, "add", "-A")

    spine = {
        "apps/one/helmrelease.yaml": """\
            apiVersion: helm.toolkit.fluxcd.io/v2
            kind: HelmRelease
            metadata:
              name: one
            """,
        "infrastructure/cilium/ippool.yaml": """\
            apiVersion: cilium.io/v2
            kind: CiliumLoadBalancerIPPool
            metadata:
              name: pool
            """,
        # The one non-manifest path these cases need, so the EXTRA_SCOPE half of
        # the intersection is exercised as well as the manifest half.
        "CONTEXT.md": "prose\n",
    }

    def test_manifests_are_parsed_once_and_keyed_by_absolute_path(self):
        snap = self.snapshot()
        self.assertEqual(len(snap.docs), 2)
        self.assertIn(self.root / "apps/one/helmrelease.yaml", snap.docs)
        self.assertEqual(snap.first_doc(self.root / "apps/one/helmrelease.yaml")["kind"], "HelmRelease")

    def test_apps_are_the_directories_the_commit_has(self):
        snap = self.snapshot()
        self.assertEqual(snap.apps, ("one",))

    def test_non_mapping_first_document_is_a_shape_finding_once(self):
        self.write("apps/one/httproute.yaml", "- not a mapping\n")
        snap = self.snapshot()
        # Recorded, but reported only for a file a check READ — see the next case.
        self.assertEqual(len(snap.shape_findings), 1)
        path, finding = snap.shape_findings[0]
        self.assertEqual(finding.check, "shape")
        self.assertIn("apps/one/httproute.yaml", finding.msg)
        self.assertEqual(snap.shape_report(), [])
        # And the check that reads it sees an empty document, not a crash.
        self.assertEqual(snap.first_doc(path), {})
        self.assertEqual(snap.shape_report(), [finding], "reading the file reports its shape")

    def test_shape_findings_cover_only_files_a_check_read(self):
        """The old scope, kept exactly: a malformed file nothing reads is silent.

        Verified against the pre-refactor lint: a list-first-document manifest
        under infrastructure/monitoring/, listed in its kustomization so check 10
        is satisfied, exited 0. Reporting it now would be a gate tightening dressed
        as a refactor, so `shape_report()` filters on what the checks touched.
        """
        self.write("infrastructure/monitoring/zz.yaml", "- a list\n")
        snap = self.snapshot()
        self.assertEqual(len(snap.shape_findings), 1)
        self.assertEqual(snap.shape_report(), [], "no check reads it, so no finding")

    def test_unparseable_yaml_is_cannot_run_with_a_root_relative_path(self):
        self.write("apps/one/broken.yaml", "kind: [oops\n")
        with self.assertRaises(lintrepo.CannotRun) as caught:
            self.snapshot()
        self.assertTrue(str(caught.exception).startswith("cannot read/parse apps/one/broken.yaml"))
        self.assertNotIn(self.tmp.name, str(caught.exception))

    def test_extra_globs_are_read_as_text(self):
        self.write("docs/adr/0001-x.md", "an address 192.168.9.66\n")
        snap = self.snapshot()
        self.assertEqual(snap.read_text(self.root / "CONTEXT.md"), "prose\n")
        self.assertIn(self.root / "docs/adr/0001-x.md", snap.text)
        self.assertNotIn(self.root / "docs/adr/0001-x.md", snap.docs)

    def test_the_snapshot_holds_the_commit_a_case_states(self):
        """`tracked` IS the commit — not merely check 16's input any more (#330)."""
        snap = self.snapshot()
        self.assertEqual(snap.tracked, frozenset(self.spine))

    def test_exists_and_is_dir_answer_from_the_commit(self):
        snap = self.snapshot()
        self.assertTrue(snap.exists("apps/one/helmrelease.yaml"))
        self.assertFalse(snap.exists("apps/one/namespace.yaml"))
        self.assertTrue(snap.is_dir("apps/one"))
        self.assertFalse(snap.is_dir("apps/two"))

    def test_git_ls_files_is_the_production_provider(self):
        tracked = lintrepo.git_ls_files(pathlib.Path(__file__).resolve().parents[2])
        self.assertIn("scripts/lint.py", tracked)

    # -- the scope, in both directions (#330) -------------------------------

    def storage_messages(self) -> list[str]:
        return [f.msg for f in checks.storage_classes(self.snapshot())]

    def test_an_uncommitted_manifest_is_not_judged_and_the_same_file_committed_is(self):
        """The scratch copy, flipped into the commit — one fixture, both directions.

        This is the ticket's core probe. Before #330 the reader walked the tree, so
        a scratch copy in a manifest root WAS judged — `[storage]`, an undeclared
        storage class — while the same commit in CI (which has no scratch copy) was
        green. The only thing that changes between the two halves below is whether
        the path is in the `Index`'s tracked set, which is what `git add` produces.
        """
        rel = "apps/one/scratch.yaml"
        self.write(rel, SCRATCH_MANIFEST, commit=False)
        uncommitted = self.storage_messages()
        self.assertFalse([m for m in uncommitted if rel in m], "a scratch copy is not judged")
        self.assertFalse(self.snapshot().exists(rel))
        self.assertNotIn(self.root / rel, self.snapshot().docs)

        self.committed(rel)
        committed = self.storage_messages()
        self.assertEqual(
            [m for m in committed if m.startswith(f"{rel}: ")][0].split(",")[0],
            f"{rel}: spec.storageClassName names storage class 'truenas-nfs-retian'",
        )
        # Exactly one finding arrived, and it is the one about this file: nothing
        # else in the verdict moved, which is what "the index decides" means.
        self.assertEqual(sorted(set(committed) - set(uncommitted)), [m for m in committed if rel in m])

    def test_a_scoped_path_the_index_lacks_is_cannot_run_not_a_disk_read(self):
        """A check naming a manifest the index does not have is told so.

        The file is here in the fixture and NOT tracked, which is the one arrangement
        that tells "the index decides" apart from a disk read. #330's reader had a
        `_parse` fallback that would have handed it over anyway; there is no such
        branch left to fall through.
        """
        self.write("apps/one/scratch.yaml", SCRATCH_MANIFEST, commit=False)
        snap = self.snapshot()
        with self.assertRaises(lintrepo.CannotRun) as caught:
            snap.first_doc(self.root / "apps/one/scratch.yaml")
        self.assertEqual(caught.exception.where, "apps/one/scratch.yaml")
        self.assertIn("not tracked", str(caught.exception))
        with self.assertRaises(lintrepo.CannotRun):
            snap.read_text(self.root / "apps/one/scratch.yaml")

    def test_a_committed_file_missing_from_the_disk_is_cannot_run(self):
        """The incomplete checkout: the commit has it, the tree does not.

        A plain `rm` before `git add`. Not a silent skip and not a finding: there is
        no verdict to give, and exit 2 is the answer that cannot disagree with CI,
        where the file is present. This is the PRODUCTION adapter's case — the git
        index says the path is tracked, the disk read raises — so it builds one.
        """
        self.lose("apps/one/helmrelease.yaml")
        with self.assertRaises(lintrepo.CannotRun) as caught:
            lintrepo.git_index(self.root)
        self.assertEqual(caught.exception.where, "apps/one/helmrelease.yaml")

    def test_apps_and_directories_come_from_the_commit(self):
        """An untracked app DIRECTORY is not an app; a committed one is.

        The old `apps` listing was `root.glob("apps/*")`, so a scratch directory of
        manifests became an app missing from the App Registry — a `[registry]`
        finding for a directory that does not exist in any checkout.
        """
        self.write("apps/two/helmrelease.yaml", "apiVersion: v1\nkind: ConfigMap\n", commit=False)
        self.assertEqual(self.snapshot().apps, ("one",))
        self.assertFalse(self.snapshot().is_dir("apps/two"))
        self.committed("apps/two/helmrelease.yaml")
        self.assertEqual(self.snapshot().apps, ("one", "two"))
        self.assertTrue(self.snapshot().is_dir("apps/two"))

    def test_the_two_adapters_build_the_same_snapshot(self):
        """`git_index(root)` and a dict are the same reader: one contract, two adapters.

        The one adapter would be a hypothetical seam; two make it real, and this is the
        test that keeps them agreeing. It runs a REAL git index (the fixture directory
        is `git init`-ed and staged) against the in-memory `Index` built from the same
        bytes, and compares the `Snapshot`s themselves — possible only because nothing
        in a `Snapshot` records which adapter built it.
        """
        self.write("apps/one/httproute.yaml", "- not a mapping\n")
        self.write("docs/adr/0001-x.md", "an address 192.168.9.66\n")
        self.git_fixture()
        disk = lintrepo.Snapshot.from_index(lintrepo.git_index(self.root), root=self.root)
        mem = self.snapshot()
        self.assertEqual(mem.apps, disk.apps)
        self.assertEqual(mem.docs, disk.docs)
        self.assertEqual(mem.tracked, disk.tracked)
        self.assertEqual(mem.files, disk.files)
        self.assertEqual(mem.dirs, disk.dirs)
        self.assertEqual(mem.shape_findings, disk.shape_findings)
        self.assertEqual(mem, disk, "the two adapters are one reader")

    def test_snapshot_hides_mutable_touched_and_keeps_equality_after_caching(self):
        """Runtime read tracking and cached projections stay private and transparent to `==`."""
        self.write("apps/one/httproute.yaml", "- not a mapping\n")
        self.git_fixture()
        disk = lintrepo.Snapshot.from_index(lintrepo.git_index(self.root), root=self.root)
        mem = self.snapshot()
        self.assertFalse(hasattr(mem, "touched"))

        path = self.root / "apps/one/httproute.yaml"
        self.assertEqual(mem.shape_report(), [])
        self.assertEqual(mem.first_doc(path), {})
        self.assertEqual(len(mem.shape_report()), 1)
        checks_common.read_routes(mem)
        mem.manifest_files()
        self.assertEqual(mem, disk, "cached projections and read tracking do not affect `==`")

    def test_evaluate_memoizes_derived_snapshot_projections_once_per_snapshot(self):
        """Derived projections compute once per `Snapshot` across the full `checks.evaluate` pass."""
        snap = lintrepo.Snapshot.from_index(
            lintrepo.Index(
                frozenset(SPINE),
                {rel: textwrap.dedent(body) for rel, body in SPINE.items()},
            )
        )
        counts: dict[str, int] = {}

        def wrap(obj, attr, label):
            orig = getattr(obj, attr)

            def wrapped(*args, **kwargs):
                counts[label] = counts.get(label, 0) + 1
                return orig(*args, **kwargs)

            return unittest.mock.patch.object(obj, attr, wrapped)

        with (
            wrap(checks_common, "_build_registries", "registries"),
            wrap(registrytemplate, "read", "registry_template"),
            wrap(buildroots, "classify_snapshot", "classify_snapshot"),
            wrap(routemodel, "read", "routemodel.read"),
            wrap(checks_common.Registries, "hostclasses", "hostclasses"),
        ):
            findings, _ = checks.evaluate(snap)

        self.assertEqual(findings, [])
        self.assertEqual(counts["registries"], 1)
        self.assertEqual(counts["registry_template"], 1)
        self.assertEqual(counts["classify_snapshot"], 1)
        self.assertEqual(counts["hostclasses"], 1)
        self.assertEqual(counts["routemodel.read"], len(checks_common.route_files(snap)))


class ScopeMatcherTest(unittest.TestCase):
    """`is_manifest` / `in_scope` — the patterns, checked against a real glob.

    The reader used `Path.glob` until #330 and now translates the same patterns into
    matchers, so the translation is the one thing that could silently change what the
    gate is responsible for. `**/` is the trap: glob reads it as ZERO or more
    directories, `PurePath.match` does not (verified), so the equivalence is asserted
    here against a directory tree rather than argued about in a comment.
    """

    def test_matchers_agree_with_pathlib_glob_on_a_real_tree(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        for rel in (
            "apps/one/helmrelease.yaml",
            "apps/one/deep/nested/nested.yaml",
            "apps/.hidden/scratch.yaml",
            "apps/shallow.yml",
            "apps/notyaml.txt",
            "apps/one/notes.txt",
            "infrastructure/edge/gateway.yaml",
            "infrastructure/edge/sub/policy.yml",
            "infrastructure/egress-gateway/policy.yaml",
            "clusters/home/flux-system/sync.yaml",
            "CONTEXT.md",
            "docs/adr/0001-x.md",
            "docs/adr/sub/nested.md",
            "CLAUDE.md",
            "terraform/variables.tf",
            "terraform/main.tf",
            "docs/adr/nested/0002-y.md",
        ):
            write(root, rel, "# a fixture\n")
        globbed = {
            p.relative_to(root).as_posix()
            for root_dir in lintrepo.MANIFEST_ROOTS
            for p in root.glob(f"{root_dir}/**/*.y*ml")
            if p.is_file()
        }
        globbed |= {p.relative_to(root).as_posix() for pattern in lintrepo.EXTRA_GLOBS for p in root.glob(pattern)}
        matched = {
            p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and lintrepo.in_scope(p.relative_to(root))
        }
        self.assertEqual(matched, globbed)
        # And the two named halves are what a new check would use.
        self.assertTrue(lintrepo.is_manifest("apps/one/deep/nested/nested.yaml"))
        self.assertFalse(lintrepo.is_manifest("CONTEXT.md"))
        self.assertTrue(lintrepo.in_scope("CONTEXT.md"))
        self.assertFalse(lintrepo.in_scope("terraform/main.tf"))


class ReportContractTest(unittest.TestCase):
    def test_ok_line_is_one_line_with_the_counts(self):
        text, code = lintrepo.report([], {"apps": 3, "substrate": 2, "databases": 1})
        self.assertEqual(code, 0)
        self.assertEqual(
            text, "CONSISTENCY LINT: OK (3 apps, 2 substrate rows, 1 databases)"
        )
        self.assertNotIn("\n", text)

    def test_red_report_is_a_header_plus_indented_findings(self):
        findings = [
            lintrepo.Finding("edge", "one"),
            lintrepo.Finding("registry", "two"),
        ]
        text, code = lintrepo.report(findings, {"apps": 0, "substrate": 0, "databases": 0})
        self.assertEqual(code, 1)
        self.assertEqual(
            text,
            "CONSISTENCY LINT: 2 violation(s)\n  [edge] one\n  [registry] two",
        )

    def test_a_single_finding_says_violation_singular(self):
        text, code = lintrepo.report([lintrepo.Finding("vip", "x")], {"apps": 0, "substrate": 0, "databases": 0})
        self.assertEqual(code, 1)
        self.assertTrue(text.startswith("CONSISTENCY LINT: 1 violation(s)\n  [vip] x"))

    def test_cannot_run_line_is_the_established_wording(self):
        err = lintrepo.CannotRun("apps/x.yaml", "boom")
        self.assertEqual(lintrepo.error_line(err), "LINT ERROR: cannot read/parse apps/x.yaml: boom")

    def test_order_lists_every_check_exactly_once(self):
        """ORDER is the ONE statement of what runs, and in what order.

        The failure mode a merge of several check-adding tickets has (#331/#332/#333
        each appended a section and an `ORDER` entry): a check listed TWICE reports
        every finding twice, and one that never reached the tuple does not run at all —
        silently, because nothing else counts them. So every half is asserted: no name
        repeats, the tuple is exactly the module's check functions (each one
        `snap -> list[Finding]`, #410's `Check` records), and each record's `fn` is the
        function of that name.
        """
        names = [check.name for check in checks.ORDER]
        self.assertEqual(len(names), len(set(names)), f"a check is listed twice: {names}")
        self.assertEqual(unrecorded_checks(), [], "a public check has no record in ORDER")
        # And each standalone record's `fn` is the module attribute of its name, while batch-evaluated
        # gate checks carry `fn=None` and match `checks.gate.GATE_CHECKS` exactly.
        batch_names: set[str] = set()
        for check in checks.ORDER:
            if check.fn is None:
                batch_names.add(check.name)
            else:
                self.assertIs(check.fn, getattr(checks, check.name))
        self.assertEqual(batch_names, set(checks.gate.GATE_CHECKS))

    def test_an_underscore_helper_of_the_same_shape_needs_no_record(self):
        """#411's property, asserted rather than assumed: a helper is not a check.

        A check's identity is its record, so what owes one is PUBLICNESS — a helper
        takes a leading underscore (`_find`, `_egress_*`, `_cf_*`). Splitting a long check
        into functions of the same shape therefore
        must not add checks, and the public twin below is the control that the rule
        still catches what it exists for: a check merged in without a record.
        """

        def _probe(snap: lintrepo.Snapshot) -> list[lintrepo.Finding]:
            return []

        def probe_twin(snap: lintrepo.Snapshot) -> list[lintrepo.Finding]:
            return []

        for name, fn in (("_probe", _probe), ("probe_twin", probe_twin)):
            setattr(checks, name, fn)
            self.addCleanup(checks.__dict__.pop, name, None)
        self.assertEqual(unrecorded_checks(), ["probe_twin"], "a public check with no record")
        del checks.probe_twin
        self.assertEqual(unrecorded_checks(), [], "an underscore helper owes no record")

    def test_every_find_label_is_in_the_declared_vocabulary(self):
        """`LABELS` is the vocabulary a finding may report under, declared once.

        A label is a fact about a FINDING, not about a check — `pivot` emits `[pivot]`
        and `[deps]`, `app_rules` three — so the set a report can print is declared as
        data rather than discovered from the calls that produce it: a typo (`[edg]`)
        was a label nobody would see until it reached a report. Every literal passed to
        `_find` must be in the vocabulary.

        Read off the SOURCE, not the module: the point is the literal a check writes
        down, and a label reached through a variable (`schema.label`, `RETIRED_FIELDS`)
        is already the row schema's own choice.
        """
        literals = {
            call.args[0].value
            for module in CHECK_MODULES
            for call in ast.walk(ast.parse((SCRIPTS / module).read_text(encoding="utf-8")))
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "_find"
            and isinstance(call.args[0], ast.Constant)
            and isinstance(call.args[0].value, str)
        }
        self.assertTrue(literals, "the source walk found no `_find` literal at all")
        self.assertEqual(sorted(literals - checks.LABELS), [], "a `_find` label outside LABELS")

    def test_the_or_empty_mapping_read_is_gone_or_says_why_it_is_safe(self):
        """#416: a shape a file can contain must not reach `.get` on an int through `or {}`.

        `(x or {}).get(...)` folds two different facts into one answer: an ABSENT key (a
        fact about the file, and the level below reads as it always has) and a key that is
        THERE in another shape (a reason, which used to be an `AttributeError` out of the
        pre-push gate). The sweep replaced every such read of a parsed document with
        `checks._read_level`, which asks for the shape and declines the wrong one.

        EVERY module the gate runs that reads a parsed document is scanned — `scripts/checks/` and
        `gatemodel.py` (`DOCUMENT_READERS`, which names what is outside the sweep and why)
        — because the claim is about the gate's readers, not about one file: the model's
        `(providers or {}).get("oidc")` was the same read, one module over.

        The idiom is not banned — it is still right where the code has already PROVED the
        value is a mapping (`all_rows()` yields mappings; a guard three lines up returned on
        anything else) — so the rule is this scan rather than a list that drifts: a surviving
        hit must carry a comment, on its line or the line above, saying why it is safe. A
        bare hit is a traceback waiting, and a new one must either go the way of
        `_read_level` or say what makes its value a mapping.
        """
        unexplained = [
            f"{module}:{lineno}: {source.splitlines()[lineno - 1].strip()}"
            for module in DOCUMENT_READERS
            for source in [(SCRIPTS / module).read_text(encoding="utf-8")]
            for lineno, explained in or_empty_get_reads(source)
            if not explained
        ]
        self.assertEqual(
            unexplained,
            [],
            "these `(x or {}).get(...)` reads say nothing about why their value is a mapping "
            "— read the shape with `checks._read_level` (absent is a fact, another shape is "
            "a finding), or comment the line with the reason it is safe",
        )
        # The scan is an oracle only if it reads CODE: the module's own prose quotes the
        # idiom, and the same text written as a string must not count.
        self.assertEqual(or_empty_get_reads('x = "(a or {}).get(1)"  # (b or {}).get(2)\n'), [])
        self.assertEqual(or_empty_get_reads("a = (x or {}).get('k')\n"), [(1, False)])
        self.assertEqual(or_empty_get_reads("# why\na = (x or {}).get('k')\n"), [(2, True)])

    def test_every_bare_shape_skip_says_which_check_owns_it_or_why_it_is_nothing(self):
        """The second shape idiom, audited in ONE place: `if not isinstance(...): continue`.

        `_read_level` is the ONE reading of a nested field, and it cannot be the only way to
        survive a shape: a walk that meets a value it cannot use skips it (`a rule that is
        not a mapping gates nothing here`, `check 12 already named this document`). The
        decline is right; leaving it UNSTATED is not, because the next reader cannot tell a
        deliberate decline from a shape nobody thought about. So each site owes a reason on
        its line or the line above, and this case is the list of them — the sites are read
        off the AST, so the list cannot drift from the code.
        """
        skips = [
            (module, lineno, source.splitlines()[lineno - 1].strip(), explained)
            for module in CHECK_MODULES
            for source in [(SCRIPTS / module).read_text(encoding="utf-8")]
            for lineno, explained in bare_shape_skips(source)
        ]
        self.assertTrue(skips, "the AST walk found no `isinstance` skip at all")
        unexplained = [
            f"{module}:{lineno}: {line}"
            for module, lineno, line, explained in skips
            if not explained
        ]
        self.assertEqual(
            unexplained,
            [],
            "these `if not isinstance(...): continue` sites say nothing about what they "
            "drop — name the check that owns the shape, or what makes the value nothing to "
            "say about, in a comment on the line or the line above",
        )
        self.assertEqual(bare_shape_skips("if not isinstance(x, dict):\n    continue\n"), [(1, False)])
        self.assertEqual(bare_shape_skips("# why\nif not isinstance(x, dict): continue\n"), [(2, True)])
        self.assertEqual(bare_shape_skips("if not x:\n    continue\n"), [], "no shape test, no site")

    def test_the_shape_helper_cannot_report_the_wrong_shape(self):
        """`yamlshape` is stdlib-only and enforces consistent deep path + absent-as-empty semantics."""
        imported = module_imports(SCRIPTS / "yamlshape.py")
        self.assertEqual(imported - {"__future__", "dataclasses", "typing"}, set())

        # Wrong leaf or intermediate shape stops at the offending path segment and declines.
        val, err = yamlshape.mapping({"spec": 7}, "spec")
        self.assertIsNone(val)
        self.assertEqual(err, yamlshape.ShapeError("spec", "int", "a mapping"))
        assert err is not None
        self.assertEqual(err.format("f.yaml", "why"), "f.yaml: `spec` is int, not a mapping — why")

        val, err = yamlshape.listing({"spec": {"managed": 7}}, "spec", "managed", "roles")
        self.assertIsNone(val)
        self.assertEqual(err, yamlshape.ShapeError("spec.managed", "int", "a mapping"))

        val, err = yamlshape.listing({"spec": {"managed": {"roles": "admin"}}}, "spec", "managed", "roles")
        self.assertIsNone(val)
        self.assertEqual(err, yamlshape.ShapeError("spec.managed.roles", "str", "a list"))

        # Absent (`None` or missing at any level) reads as empty `{}` / `[]`.
        self.assertEqual(yamlshape.mapping({}, "spec", "managed"), ({}, None))
        self.assertEqual(yamlshape.mapping({"spec": None}, "spec", "managed"), ({}, None))
        self.assertEqual(yamlshape.listing({}, "spec", "managed", "roles"), ([], None))
        self.assertEqual(yamlshape.listing({"spec": {"managed": None}}, "spec", "managed", "roles"), ([], None))

        # Prefix joining and indexed list-element validation.
        good, errs = yamlshape.list_of(
            {"spec": {"selectors": ["bad", {"ok": True}]}},
            "spec",
            "selectors",
            kind=dict,
            prefix="policy p: ",
        )
        self.assertEqual(good, [(1, {"ok": True})])
        self.assertEqual(errs, [yamlshape.ShapeError("policy p: spec.selectors[0]", "str", "a mapping")])

    def test_every_cited_number_resolves_to_a_record(self):
        """`number` is a CITATION KEY, so the prose is the oracle — not the order.

        CONTEXT.md, the ADRs, CLAUDE.md, the add-app skill and the manifests' comments
        write "check 4b" / "check 13" by hand; the record exists so that number is readable
        from the code. So every number a document writes must resolve to a record, and a
        citation resolving to nothing is the failure. 15 is the one exemption and it is
        stated in `RETIRED_NUMBERS`, not skipped quietly: the check retired with its
        subject and the number is deliberately not reused.

        The other half is uniqueness: two records claiming one citation is the same
        merge hazard as two checks sharing a name, one level up in the vocabulary.
        """
        declared = [check.number for check in checks.ORDER if check.number]
        self.assertEqual(len(declared), len(set(declared)), f"two checks claim one number: {declared}")
        self.assertEqual(
            sorted(cited_numbers(REPO) - set(declared)),
            [],
            "a document cites a check number no record declares",
        )
        self.assertEqual(sorted(set(declared) & RETIRED_NUMBERS), [], "a retired number was filled")

    def test_a_schema_finding_is_reported_before_the_checks_that_consume_it(self):
        """Check 1b judges a row; the Gate Class checks, 4d and 18 CONSUME what it judged.

        The order is a repair sequence: a row whose `edge` is out of the vocabulary, or
        whose `deps` entry is not an object, is what makes the later checks report a
        cascade, and a reader should meet the cause first. Not the numbering — the file
        order — which is why it is pinned here rather than read off the check numbers.

        The Gate Class contributes the two of its four checks that read a ROW (`edge:`,
        and the hosts a class derives): `[edge]`'s cascade off a misspelled class is the
        one this sequence exists for. `gate_policy` and
        `retired_route_filters` read no row, so they owe nothing here.
        """
        order = [check.name for check in checks.ORDER]
        for consumer in ("route_class", "registration_graph", "public_surface"):
            self.assertLess(order.index("row_schema"), order.index(consumer), order)


class GateRecordCase(FixtureTree):
    """The Gate Class's five records, one class per record, read by name from one model pass.

    `route_class`, `gate_policy`, `reference_grant`, `retired_route_filters` and `ext_auth_source`
    share one `gatemodel.diagnose` pass and carry no `fn` in `ORDER`; `checks.gate.evaluate_all`
    groups its output by record name. The seam a case crosses is the model; `RECORD` is what
    the case picks out of it. Pure rules live in `scripts/tests/test_gatemodel.py`.
    """

    spine = SPINE
    RECORD: ClassVar[str]

    def findings(self) -> list[lintrepo.Finding]:
        return checks.gate.evaluate_all(self.snapshot())[self.RECORD]


class RegistryTest(FixtureTree):
    """Check 1: App Registry rows name existing app directories and carry the right facts."""

    spine = SPINE
    CHECK = checks.registry

    def test_registry_row_path_must_match_the_directory(self):
        self.patch("clusters/home/app-registry.yaml", "      path: apps/spine", "      path: apps/spin")
        self.assert_only("registry")

    def test_a_registry_row_naming_no_app_dir_is_two_registry_findings_and_a_route_class(self):
        self.patch(
            "clusters/home/app-registry.yaml",
            "    - name: spine\n      path: apps/spine",
            "    - name: ghost\n      path: apps/ghost",
        )
        # [registry] for the missing row, [registry] for the app with none — and
        # route_class's [route] for the route-bearing row that lost its class. Two
        # checks read this one edit; the case names both rather than inferring them.
        self.assertEqual(self.labels(), ["registry", "registry"])
        route = checks.gate.evaluate_all(self.snapshot())["route_class"]
        self.assertEqual([f.check for f in route], ["route"])


class SubstrateTest(FixtureTree):
    """Check 2: a Hardlink Substrate row per media app (CONTEXT.md › Hardlink Substrate)."""

    spine = SPINE
    CHECK = checks.substrate

    def test_substrate_row_without_a_media_claim(self):
        self.patch(
            "clusters/home/hardlink-substrate.yaml",
            "  inputs: []",
            "  inputs:\n    - name: spine",
        )
        self.assert_only("substrate")

    def test_substrate_row_pointing_at_no_app_dir(self):
        self.patch(
            "clusters/home/hardlink-substrate.yaml",
            "  inputs: []",
            "  inputs:\n    - name: ghost",
        )
        self.assert_only("substrate")

    # The substrate ResourceSet has NO row schema (check 1b's two rosters are the App
    # Registry and the pivot), so its own document's shape is the substrate check's — the
    # one that reads it — and while that shape is unreadable the app-side rule has to
    # decline: an empty row set is not the same fact as a document nobody could read.

    def test_a_substrate_spec_that_is_not_a_mapping_is_named_and_the_app_rule_declines(self):
        """`spec: 7` on the substrate ResourceSet: no row set, and no accusation about it.

        The false sentence this replaces: an app that mounts PVC `media` read as one with no
        substrate row — an ABSENCE claim about a document whose `spec` is a number.
        """
        self.patch(
            "apps/spine/helmrelease.yaml",
            "  values:",
            "  values:\n    persistence:\n      media:\n        claimName: media",
        )
        self.write(
            "clusters/home/hardlink-substrate.yaml",
            """\
            apiVersion: fluxcd.controlplane.io/v1
            kind: ResourceSet
            metadata:
              name: hardlink-substrate
              namespace: flux-system
            spec: 7
            """,
        )
        self.assert_only("substrate")
        (message,) = self.messages()
        self.assertTrue(message.startswith("clusters/home/hardlink-substrate.yaml: "), message)
        self.assertIn("`spec` is int, not a mapping", message)
        self.assertNotIn("no substrate row", message)

    def test_a_substrate_row_that_names_no_app_is_named_and_the_app_rule_declines(self):
        """`inputs: [- name: [7]]`: a row the rule cannot see is not an app with no row.

        The set is a MEMBERSHIP question in both directions, so one unreadable row makes it a
        partial answer — the same reason `spec: 7` declines — and the row is named by index.
        """
        self.patch(
            "apps/spine/helmrelease.yaml",
            "  values:",
            "  values:\n    persistence:\n      media:\n        claimName: media",
        )
        self.write(
            "clusters/home/hardlink-substrate.yaml",
            """\
            apiVersion: fluxcd.controlplane.io/v1
            kind: ResourceSet
            metadata:
              name: hardlink-substrate
              namespace: flux-system
            spec:
              inputs:
                - name: [7]
            """,
        )
        self.assert_only("substrate")
        (message,) = self.messages()
        self.assertIn("`spec.inputs[0]` is dict, not a row with a string `name`", message)
        self.assertNotIn("no substrate row", message)

    def test_substrate_inputs_that_are_not_a_list_are_named_once(self):
        """`inputs: 7`: the row set is a number, so the app rule declines rather than accuses."""
        self.patch(
            "apps/spine/helmrelease.yaml",
            "  values:",
            "  values:\n    persistence:\n      media:\n        claimName: media",
        )
        self.patch("clusters/home/hardlink-substrate.yaml", "  inputs: []", "  inputs: 7")
        self.assert_only("substrate")
        (message,) = self.messages()
        self.assertIn("`spec.inputs` is int, not a list", message)
        self.assertNotIn("no substrate row", message)


class DbSetsTest(FixtureTree):
    """Check 3: the DB Sets Model — `pg-*`, `role-password-*` and `managed.roles` agree."""

    spine = SPINE
    CHECK = checks.db_sets

    def test_pg_file_without_its_role_password(self):
        self.delete("infrastructure/database/cnpg-cluster/role-password-grafana.sops.yaml")
        # [db] twice: the pg/role-password set comparison, and the role pointing
        # at a Secret that no longer exists.
        self.assertEqual(self.labels(), ["db", "db"])

    def test_cluster_role_without_its_pg_file(self):
        self.delete("infrastructure/database/cnpg-cluster/pg-grafana.yaml")
        # [db] three times: the pg/role-password pair, the registry-db set, and
        # the Cluster role's missing file.
        self.assertEqual(self.labels(), ["db", "db", "db"])

    # The Cluster document's own shape is this check's (#416): nothing else reads
    # cluster.yaml, so each level of `spec` → `managed` → `roles` is read once and the
    # assertions that follow are declined rather than answered from an empty list.

    def test_a_cluster_spec_that_is_not_a_mapping_is_named_not_a_traceback(self):
        """`spec: 7`: the managed roles cannot be read at all, and the finding says so.

        Everything this check asserts about the Cluster — the role names against the pg-*
        set, the duplicate names, each role's own password Secret — is a claim about
        `spec.managed.roles`. So the shape sentence REPLACES them instead of arriving on top
        of an `only-role=[...]` cascade that would read as "the Cluster manages nothing".
        """
        self.write(
            "infrastructure/database/cnpg-cluster/cluster-pg.yaml",
            """\
            apiVersion: postgresql.cnpg.io/v1
            kind: Cluster
            metadata:
              name: pg-cluster
              namespace: database
            spec: 7
            """,
        )
        self.assert_only("db")
        (message,) = self.messages()
        self.assertIn("`spec` is int", message)
        self.assertIn("cluster-pg.yaml", message)
        self.assertNotIn("only-role", message)

    def test_cluster_managed_roles_that_are_not_a_list_are_named(self):
        """`roles: 7` is a list of roles nobody can read, not a Cluster with no roles."""
        self.write(
            "infrastructure/database/cnpg-cluster/cluster-pg.yaml",
            """\
            apiVersion: postgresql.cnpg.io/v1
            kind: Cluster
            metadata:
              name: pg-cluster
              namespace: database
            spec:
              managed:
                roles: 7
            """,
        )
        self.assert_only("db")
        self.assertIn("`spec.managed.roles` is int, not a list", self.messages()[0])


class PivotTest(FixtureTree):
    """Check 4: Infra Pivot rows — deps are pivot rows, paths exist, registry deps resolve."""

    spine = SPINE
    CHECK = checks.pivot

    def test_pivot_dep_must_be_a_pivot_row(self):
        self.patch(
            "clusters/home/infra-pivot.yaml",
            "    - name: edge\n      path: infrastructure/edge",
            "    - name: edge\n      path: infrastructure/edge\n      deps:\n        - name: ghost",
        )
        self.assert_only("pivot")

    def test_pivot_path_must_exist(self):
        self.patch(
            "clusters/home/infra-pivot.yaml",
            "      path: infrastructure/edge",
            "      path: infrastructure/edges",
        )
        self.assert_only("pivot")

    def test_registry_dep_must_resolve(self):
        self.patch(
            "clusters/home/app-registry.yaml",
            "      deps:\n        - name: edge\n    - name: spine",
            "      deps:\n        - name: edgee\n    - name: spine",
        )
        self.assert_only("deps")


class RouteClassTest(GateRecordCase):
    """Check 4b's `route_class` record: an app row's gate class agrees with its route."""

    RECORD = "route_class"

    def test_route_class_adapts_snapshot_and_hostclasses(self):
        self.patch("clusters/home/app-registry.yaml", "      edge: sso\n", "")
        self.assertEqual(self.labels(), ["route"])


class GatePolicyTest(GateRecordCase):
    """Check 4b's `gate_policy` record: each gated row owns its edge security policy."""

    RECORD = "gate_policy"

    def test_a_missing_edge_security_policy_is_named(self):
        self.delete("apps/authelia/securitypolicy.yaml")
        self.assert_only("gate")
        self.assertIn("securitypolicy.yaml is missing", self.messages()[0])


class ReferenceGrantTest(GateRecordCase):
    """Check 4b's `reference_grant` record: a gated row is admitted to the gate by a ReferenceGrant in another app's directory."""

    RECORD = "reference_grant"

    def test_a_missing_reference_grant_is_named(self):
        # the ReferenceGrant is the gated row's third half, in ANOTHER app's directory: gone,
        # the policy above is unaccepted and the edge serves the name ungated
        self.delete("apps/voidauth/referencegrant.yaml")
        self.assert_only("gate")
        self.assertIn("apps/voidauth/referencegrant.yaml is missing", self.messages()[0])

    def test_a_reference_grant_admitting_the_wrong_namespace_is_two_findings(self):
        self.patch(
            "apps/voidauth/referencegrant.yaml",
            "      namespace: authelia\n",
            "      namespace: someone-else\n",
        )
        # set equality: one finding for the unadmitted gated row, one for the stale permission
        self.assertEqual(self.labels(), ["gate", "gate"], self.messages())
        messages = "\n".join(self.messages())
        self.assertIn("does not admit the gated row(s) ['authelia']", messages)
        self.assertIn("UNGATED", messages)
        self.assertIn("admits ['someone-else'] but no `gated` row", messages)


class RetiredRouteFiltersTest(GateRecordCase):
    """Check 4b's `retired_route_filters` record: no route hand-mounts a retired ext-auth filter."""

    RECORD = "retired_route_filters"

    def test_route_must_not_hand_mount_the_retired_filter(self):
        self.patch(
            "apps/spine/httproute.yaml",
            "  rules:",
            "  rules:\n    - filters:\n        - extensionRef:\n            name: authelia-forward-auth",
        )
        self.assert_only("retired")


class ExtAuthSourceTest(GateRecordCase):
    """Check 4c's `ext_auth_source` record: the edge's Ext Auth source and client-traffic policy."""

    RECORD = "ext_auth_source"

    def test_a_missing_edge_client_traffic_policy_is_named(self):
        self.delete("infrastructure/edge/clienttrafficpolicy.yaml")
        self.assert_only("edge")
        self.assertIn("clienttrafficpolicy.yaml is missing", self.messages()[0])


class AppRulesTest(FixtureTree):
    """Checks 5–9: per-app rules — chart source, scheduling, hand-written parentRefs, row patches."""

    spine = SPINE
    CHECK = checks.app_rules

    def test_chart_source_must_be_the_app_template_oci(self):
        self.patch(
            "apps/spine/helmrelease.yaml",
            "  chartRef:\n    kind: OCIRepository\n    name: app-template",
            "  chart:\n    spec:\n      version: '1'",
        )
        self.assert_only("chart")

    def test_a_helmrelease_spec_that_is_not_a_mapping_is_named_by_6(self):
        """`spec: 7` on a HelmRelease: 6 owns that document's shape, and 12 declines it.

        The chart source is the field 6 asserts, so the shape is named here; 12 derives the
        route's backend service from the same `spec` and says nothing, rather than adding a
        "missing spec.releaseName" about a document 6 has already named.
        """
        self.patch("apps/spine/helmrelease.yaml", "spec:\n", "spec: 7\nunused:\n")
        self.assert_only("chart")
        self.assertIn("`spec` is int, not a mapping", self.messages()[0])

    def test_hand_rolled_scheduling_is_a_finding(self):
        self.patch(
            "apps/spine/helmrelease.yaml",
            "  values:",
            "  values:\n    defaultPodOptions:\n      nodeSelector:\n        gpu: 'true'",
        )
        self.assert_only("scheduling")
        (msg,) = self.messages()
        self.assertIn("resource limits", msg)
        self.assertNotIn("workload-profile component", msg)

    # -- the GPU-node exclusion (ADR-0094): the one scheduling field an app may write, and
    # only in that exact shape. A case puts a fixture app into the set for its own duration,
    # because the set names real apps and the spine is the smallest tree that is green.

    GPU_EXCLUSION = (
        "  values:\n"
        "    defaultPodOptions:\n"
        "      affinity:\n"
        "        nodeAffinity:\n"
        "          requiredDuringSchedulingIgnoredDuringExecution:\n"
        "            nodeSelectorTerms:\n"
        "              - matchExpressions:\n"
        "                  - key: gpu\n"
        "                    operator: NotIn\n"
        "                    values:\n"
        "                      - 'true'\n"
    )

    def listed(self, app: str) -> None:
        """Admit a fixture app to NON_GPU_NODE_AFFINITY for one case, and take it back out."""
        checks.registration.NON_GPU_NODE_AFFINITY[app] = "ADR-0094"
        self.addCleanup(checks.registration.NON_GPU_NODE_AFFINITY.pop, app)

    SAME_NODE_POD_AFFINITY = (
        "        podAffinity:\n"
        "          requiredDuringSchedulingIgnoredDuringExecution:\n"
        "            - labelSelector:\n"
        "                matchLabels:\n"
        "                  app.kubernetes.io/name: spine\n"
        "              topologyKey: kubernetes.io/hostname\n"
    )

    def same_node(self, app: str) -> None:
        """Admit a fixture app to SAME_NODE_ROLLOUT_AFFINITY for one case, and take it back out."""
        checks.registration.SAME_NODE_ROLLOUT_AFFINITY[app] = "ADR-0099"
        self.addCleanup(checks.registration.SAME_NODE_ROLLOUT_AFFINITY.pop, app)

    def test_the_gpu_exclusion_is_what_a_listed_app_may_write(self):
        """The exception is the exclusion and nothing else: a listed app with it is green."""
        self.listed("spine")
        self.patch("apps/spine/helmrelease.yaml", "  values:\n", self.GPU_EXCLUSION)
        self.assertEqual([], self.messages())

    def test_a_listed_app_may_not_write_any_other_affinity(self):
        """One operator changed: the exclusion stops being an exclusion, and the case says so."""
        self.listed("spine")
        self.patch(
            "apps/spine/helmrelease.yaml",
            "  values:\n",
            self.GPU_EXCLUSION.replace("operator: NotIn", "operator: In"),
        )
        self.assert_only("scheduling")
        (msg,) = self.messages()
        self.assertIn("must be exactly the `gpu NotIn true` node exclusion", msg)

    def test_the_exception_does_not_admit_a_node_selector(self):
        """#217 stands for every other field, listed app or not."""
        self.listed("spine")
        self.patch(
            "apps/spine/helmrelease.yaml",
            "  values:\n",
            "  values:\n    defaultPodOptions:\n      nodeSelector:\n        gpu: 'false'\n",
        )
        self.assert_only("scheduling")

    def test_only_a_listed_app_may_write_the_exclusion(self):
        """The named set is the name: the same file on an unlisted app is still a finding."""
        self.patch("apps/spine/helmrelease.yaml", "  values:\n", self.GPU_EXCLUSION)
        self.assert_only("scheduling")

    # -- the same-node podAffinity (ADR-0099): the one addition to the GPU exclusion, and
    # only for an app in SAME_NODE_ROLLOUT_AFFINITY, in one exact shape.

    def test_a_same_node_app_may_write_the_pod_affinity_beside_the_exclusion(self):
        """A named app with both the exclusion and the exact podAffinity is green."""
        self.listed("spine")
        self.same_node("spine")
        self.patch(
            "apps/spine/helmrelease.yaml",
            "  values:\n",
            self.GPU_EXCLUSION + self.SAME_NODE_POD_AFFINITY,
        )
        self.assertEqual([], self.messages())

    def test_a_listed_app_not_in_the_same_node_set_may_not_write_the_pod_affinity(self):
        """The GPU exclusion alone does not admit a podAffinity."""
        self.listed("spine")
        self.patch(
            "apps/spine/helmrelease.yaml",
            "  values:\n",
            self.GPU_EXCLUSION + self.SAME_NODE_POD_AFFINITY,
        )
        self.assert_only("scheduling")
        (msg,) = self.messages()
        self.assertIn("may carry a podAffinity only for SAME_NODE_ROLLOUT_AFFINITY", msg)

    def test_the_pod_affinity_must_be_the_exact_self_colocation(self):
        """One operator changed: the podAffinity is no longer the same-node template."""
        self.listed("spine")
        self.same_node("spine")
        self.patch(
            "apps/spine/helmrelease.yaml",
            "  values:\n",
            self.GPU_EXCLUSION
            + self.SAME_NODE_POD_AFFINITY.replace("topologyKey: kubernetes.io/hostname", "topologyKey: topology.kubernetes.io/zone"),
        )
        self.assert_only("scheduling")
        (msg,) = self.messages()
        self.assertIn("may carry a podAffinity only for SAME_NODE_ROLLOUT_AFFINITY", msg)

    def test_the_pod_affinity_still_needs_the_gpu_exclusion(self):
        """A same-node app without the gpu exclusion is not the shape either."""
        self.listed("spine")
        self.same_node("spine")
        self.patch(
            "apps/spine/helmrelease.yaml",
            "  values:\n",
            "  values:\n    defaultPodOptions:\n      affinity:\n" + self.SAME_NODE_POD_AFFINITY,
        )
        self.assert_only("scheduling")
        (msg,) = self.messages()
        self.assertIn("must be exactly the `gpu NotIn true` node exclusion", msg)

    def test_an_unlisted_app_may_not_write_the_pod_affinity(self):
        """Not in either named set: still #217's hand-rolled scheduling finding."""
        self.patch(
            "apps/spine/helmrelease.yaml",
            "  values:\n",
            self.GPU_EXCLUSION + self.SAME_NODE_POD_AFFINITY,
        )
        self.assert_only("scheduling")
        (msg,) = self.messages()
        self.assertIn("hand-rolled defaultPodOptions.affinity", msg)

    def test_route_hand_writing_parent_refs(self):
        self.patch(
            "apps/spine/httproute.yaml",
            "spec:\n  hostnames:",
            "spec:\n  parentRefs:\n    - name: edge\n      namespace: networking\n  hostnames:",
        )
        self.assert_only("edge")

    def test_a_route_spec_that_is_not_a_mapping_declines_the_parentrefs_rule(self):
        """`spec: 7` on an app route: 12 names it, and this rule says nothing (#416).

        The parentRefs rule reads ONE key of the route document, and the document's shape is
        check 12's — so the shape arrives once, and this rule does not add "hand-writes
        parentRefs" about a spec nobody read.
        """
        self.write(
            "apps/spine/httproute.yaml",
            """\
            apiVersion: gateway.networking.k8s.io/v1
            kind: HTTPRoute
            metadata:
              name: spine
            spec: 7
            """,
        )
        self.assertEqual(self.messages(), [], "the parentRefs rule declines an unreadable spec")
        shapes = [f for f in checks.routes(self.snapshot()) if "`spec` is int" in f.msg]
        self.assertEqual(len(shapes), 1, shapes or "12 names the route spec's shape, once")

    def test_a_patch_target_that_is_not_a_mapping_is_named_not_omitted(self):
        """`patches: [{target: 7}]`: the target names no kind, so the edge patch is unreadable.

        A patch entry whose `target` is another shape is named, and the "the app step's
        Kustomization has no HTTPRoute patch" sentence is DECLINED with it: the template
        wrote a patch, and what it cannot say is which document that patch targets.
        """
        self.patch(
            "clusters/home/app-registry.yaml",
            "              - target:\n                  kind: HTTPRoute\n",
            "              - target: 7\n                unused: 1\n",
        )
        self.assert_only("edge")
        (message,) = self.messages()
        self.assertIn("`the app step's patches[].target` is int, not a mapping", message)
        self.assertNotIn("no HTTPRoute patch", message)

    def test_a_patch_entry_that_is_not_a_mapping_is_named_by_index(self):
        """`patches: [7, {...}]`: an entry that is not a mapping patches nothing.

        The last reader class #416's sweep converted and did not pin: `target: 7` inside a
        patch was a case, and the entry AROUND it was not. The entry is named by index, the
        way `_header_names` names a bad header, and the remaining (readable) patch still
        accounts for the edge identity — so the only finding is this one.
        """
        self.patch(
            "clusters/home/app-registry.yaml",
            "            patches:\n              - target:\n",
            "            patches:\n              - 7\n              - target:\n",
        )
        self.assert_only("edge")
        (message,) = self.messages()
        self.assertIn("`the app step's patches[0]` is int, not a mapping", message)

    def test_an_app_steps_resource_spec_that_is_not_a_mapping_declines_the_missing_patch(self):
        """`resources[0].spec: 7` in the app step: the patch chain is unreadable, not empty.

        The `patches` list lives under that `spec`, so the "has no HTTPRoute patch"
        sentence is a claim about a template nobody read — the false accusation the
        `chain_readable` flag exists to prevent, which this level used to slip past.
        """
        self.patch(
            "clusters/home/app-registry.yaml",
            "          spec:\n            path: ./<< inputs.path >>",
            "          spec: 7\n          unused-spec:\n            path: ./<< inputs.path >>",
        )
        self.assert_only("edge")
        (message,) = self.messages()
        self.assertIn("`the app step's resources[].spec` is int, not a mapping", message)
        self.assertNotIn("no HTTPRoute patch", message)

    def test_a_patch_body_that_is_not_a_mapping_is_named(self):
        """The HTTPRoute patch's body decodes to a number: there are no parentRefs to weigh."""
        self.patch(
            "clusters/home/app-registry.yaml",
            "                patch: |-\n                  apiVersion: gateway.networking.k8s.io/v1\n",
            "                patch: '7'\n                unused: |-\n                  apiVersion:"
            " gateway.networking.k8s.io/v1\n",
        )
        self.assert_only("edge")
        self.assertIn("`the HTTPRoute patch body` is int, not a mapping", self.messages()[0])

    def test_a_patch_body_spec_that_is_not_a_mapping_is_named(self):
        """`spec: 7` inside the patch body: one level down, the same shape rule."""
        self.patch(
            "clusters/home/app-registry.yaml",
            "                  spec:\n                    parentRefs:\n",
            "                  spec: 7\n                  unused:\n                    parentRefs:\n",
        )
        self.assert_only("edge")
        self.assertIn("`the HTTPRoute patch body's spec` is int, not a mapping", self.messages()[0])

    def test_helmrelease_values_that_are_not_a_mapping_are_6s_finding(self):
        """Cross-check ownership: 6 owns `spec.values` shape for every app; 12 declines."""
        self.patch("apps/spine/helmrelease.yaml", "  values:\n", "  values: 7\n  unused:\n")
        self.assert_only("scheduling")
        (message,) = self.messages()
        self.assertIn("`spec.values` is int, not a mapping", message)
        self.assertIn("apps/spine/helmrelease.yaml", message)

    def test_values_that_are_not_a_mapping_are_named_for_an_app_with_no_route(self):
        """6 owns `spec.values` even for apps without an HTTPRoute."""
        self.patch(
            "clusters/home/app-registry.yaml",
            "    - name: spine\n      path: apps/spine\n      edge: sso\n",
            "    - name: plain\n      path: apps/plain\n      deps:\n        - name: edge\n"
            "    - name: spine\n      path: apps/spine\n      edge: sso\n",
        )
        self.write(
            "apps/plain/helmrelease.yaml",
            """\
            apiVersion: helm.toolkit.fluxcd.io/v2
            kind: HelmRelease
            metadata:
              name: plain
            spec:
              chartRef:
                kind: OCIRepository
                name: app-template
              releaseName: plain
              values: 7
            """,
        )
        self.assert_only("scheduling")
        self.assertIn("`spec.values` is int, not a mapping", self.messages()[0])


class BuildRootsTest(FixtureTree):
    """Check 10: every manifest in a kustomization root is listed in its resources."""

    spine = SPINE
    CHECK = checks.build_roots

    def test_manifest_in_a_kustomization_root_must_be_listed(self):
        self.write(
            "infrastructure/edge/kustomization.yaml",
            """\
            apiVersion: kustomize.config.k8s.io/v1beta1
            kind: Kustomization
            resources:
              - clienttrafficpolicy.yaml
            """,
        )
        # envoyproxy.yaml is now unlisted; nothing else in this tree changes.
        self.assert_only("root")

    def test_a_kustomization_resources_that_is_not_a_list_is_named_not_a_traceback(self):
        """`resources: 7` raised `TypeError: 'int' object is not iterable` out of the gate.

        The same class as #416 one layer down: `kdoc.get("resources") or []` only falls back
        on a FALSY value. And the shape is a finding rather than a skip, because the file's
        boundary is exactly what this check weighs: over a reference list nobody can read it
        would accuse every manifest in the root of never applying.
        """
        self.write(
            "infrastructure/edge/kustomization.yaml",
            "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources: 7\n",
        )
        self.assert_only("root")
        (message,) = self.messages()
        self.assertIn("`resources` is int, not a list", message)
        # Declined, not guessed: envoyproxy/securitypolicy/clienttrafficpolicy are unlisted by
        # a list nobody read, which is not the same fact as their being unreferenced.
        self.assertNotIn("not listed", message)

    def test_a_kustomization_generators_files_that_are_not_a_list_is_named(self):
        """The sibling read in the same function: `configMapGenerator[].files: 7`."""
        self.write(
            "infrastructure/edge/kustomization.yaml",
            """\
            apiVersion: kustomize.config.k8s.io/v1beta1
            kind: Kustomization
            resources:
              - securitypolicy.yaml
              - clienttrafficpolicy.yaml
              - envoyproxy.yaml
            configMapGenerator:
              - name: edge
                files: 7
            """,
        )
        self.assert_only("root")
        self.assertIn("`configMapGenerator[0].files` is int, not a list", self.messages()[0])

    def test_a_hand_applied_marker_is_the_way_out(self):
        self.write(
            "infrastructure/edge/kustomization.yaml",
            """\
            apiVersion: kustomize.config.k8s.io/v1beta1
            kind: Kustomization
            resources:
              - clienttrafficpolicy.yaml
            """,
        )
        self.patch("infrastructure/edge/envoyproxy.yaml", "apiVersion:", "# hand-applied: pinned\napiVersion:")
        self.assertEqual(self.labels(), [])

    def test_a_component_inside_a_root_is_not_an_orphan_of_that_root(self):
        """A Component's tree is named by `components:`, a key check 10 never reads.

        So the boundary rule has to step over it, or a root that legitimately includes a local
        component would accuse the component's own files of never applying. The inventory states
        which directories those are (`buildroots.RootInventory.nested_roots`), so this check
        asks rather than walking parents itself (#546).
        """
        self.write(
            "infrastructure/edge/kustomization.yaml",
            """\
            apiVersion: kustomize.config.k8s.io/v1beta1
            kind: Kustomization
            resources:
              - securitypolicy.yaml
              - clienttrafficpolicy.yaml
            components:
              - components/tls-floor
            """,
        )
        self.write(
            "infrastructure/edge/components/tls-floor/kustomization.yaml",
            """\
            apiVersion: kustomize.config.k8s.io/v1alpha1
            kind: Component
            patches: []
            """,
        )
        self.write(
            "infrastructure/edge/components/tls-floor/patch.yaml",
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: tls-floor\n  namespace: networking\n",
        )
        self.assert_only("root")
        self.assertIn("envoyproxy.yaml", self.messages()[0], "only the root's own unlisted file")


class PlainRootsTest(FixtureTree):
    """Check 10b: plain roots carry no kustomization.yaml, `.yml` file or nested directory."""

    spine = SPINE
    CHECK = checks.plain_roots

    def test_a_kustomization_yaml_reappearing_in_an_app_dir(self):
        self.write(
            "apps/spine/kustomization.yaml",
            "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources: []\n",
        )
        # Three [root] findings, all about this one file: check 10b rejects the
        # reappearance itself, and check 10 then judges the root it creates — its
        # empty `resources` list leaves the two manifests unlisted. Two checks, one
        # edit, each named here.
        self.assertEqual(self.labels(), ["root"])
        self.assertEqual([f.check for f in checks.build_roots(self.snapshot())], ["root", "root"])

    def test_a_non_manifest_yaml_in_an_app_dir(self):
        self.write("apps/spine/notes.yaml", "just: a mapping\n")
        self.assert_only("root")

    def test_a_yml_file_in_an_app_dir(self):
        self.write("apps/spine/extra.yml", "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: x\n")
        self.assert_only("root")

    def test_a_non_manifest_yaml_in_a_plain_infra_dir(self):
        self.write("infrastructure/edge/notes.yaml", "just: a mapping\n")
        self.assert_only("root")

    def test_a_yml_file_in_a_plain_infra_dir(self):
        self.write(
            "infrastructure/edge/extra.yml",
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: x\n  namespace: networking\n",
        )
        self.assert_only("root")

    def test_a_depth_two_nested_dir_without_kustomization_in_an_app_dir_is_flagged(self):
        """The plain root's immediate subdirectory is reported even when it holds no direct files."""
        self.write(
            "apps/spine/a/b/x.yaml",
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: x\n  namespace: spine\n",
        )
        self.assert_only("root")
        self.assertIn("apps/spine/a/: subdirectory in an app dir", self.messages()[0])

    def test_a_nested_dir_without_kustomization_in_clusters_home_is_flagged(self):
        self.write(
            "clusters/home/flux-system/kustomization.yaml",
            # The spine's two other files in this directory are listed too: this case is about
            # a nested root BUILDING ITSELF, and check 10b reports an unlisted sibling as its
            # own finding ('in a build root but not listed in its kustomization resources').
            "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources:\n"
            "  - cluster-settings.sops.yaml\n  - flux-instance.yaml\n  - inst.yaml\n",
        )
        self.write(
            "clusters/home/flux-system/inst.yaml",
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: inst\n",
        )
        self.assertEqual(self.labels(), [], "nested kustomization root builds itself")

        self.write(
            "clusters/home/stray/extra.yaml",
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: stray\n",
        )
        self.assert_only("root")


class NamespacesTest(FixtureTree):
    """Check 11: namespaces, the ResourceSet steps and the rendered prune annotations."""

    spine = SPINE
    CHECK = checks.namespaces

    def test_a_declared_namespace_must_carry_the_prune_label(self):
        self.write(
            "infrastructure/edge/namespace.yaml",
            """\
            apiVersion: v1
            kind: Namespace
            metadata:
              name: networking
            """,
        )
        self.assert_only("namespace")

    def test_a_bridge_namespace_file_in_an_app_dir(self):
        self.write(
            "apps/spine/namespace.yaml",
            """\
            apiVersion: v1
            kind: Namespace
            metadata:
              name: spine
              labels:
                kustomize.toolkit.fluxcd.io/prune: disabled
            """,
        )
        self.assert_only("namespace")

    def test_the_registry_namespace_template_must_own_both_markers(self):
        self.patch(
            "clusters/home/app-registry.yaml",
            "            fluxcd.controlplane.io/prune: disabled\n",
            "",
        )
        self.assert_only("namespace")

    def test_registry_steps_that_are_not_a_list_are_named_not_missing(self):
        """`steps: 7` iterated a number in 6 and in 11; 11 names it, once.

        An ABSENT steps list keeps its old sentence (absent is a fact about the file). A
        steps list in ANOTHER shape is a different fact, so it is named — and the "is
        missing" sentence it would otherwise have produced is declined, because a number is
        not a file that omits its steps. Check 6 reads the same list for the edge patch and
        says nothing at all: 11 owns it.
        """
        self.patch("clusters/home/app-registry.yaml", "  steps:\n", "  steps: 7\n  unused:\n")
        self.assert_only("namespace")
        (message,) = self.messages()
        self.assertIn("`spec.steps` is int, not a list", message)
        self.assertNotIn("is missing", message)

    def test_the_app_step_resources_that_are_not_a_list_keep_their_old_sentence(self):
        """`resources: 7`: the prune-annotation question is unanswerable, and it says so.

        The sentence is the check's own, unchanged — it already says what an "empty or
        reshaped resources list" costs — and check 6, which reads the same list looking for
        the HTTPRoute patch, declines on it rather than accusing the template of having no
        patch.
        """
        self.patch(
            "clusters/home/app-registry.yaml",
            "      timeout: 5m\n      resources:\n",
            "      timeout: 5m\n      resources: 7\n      unused:\n",
        )
        self.assert_only("namespace")
        self.assertIn("renders no Kustomization", self.messages()[0])

    def test_the_rendered_kustomization_annotations_that_are_not_a_mapping(self):
        """`annotations: 7` on the rendered Kustomization: the two markers are declined."""
        self.patch(
            "clusters/home/app-registry.yaml",
            "            annotations:\n",
            "            annotations: 7\n            unused:\n",
        )
        self.assert_only("namespace")
        self.assertIn("`resources[].metadata.annotations` is int", self.messages()[0])


class RoutesTest(FixtureTree):
    """Check 12: an HTTPRoute's backend service derives from the HelmRelease release name."""

    spine = SPINE
    CHECK = checks.routes

    def test_route_backend_service_must_be_derived_from_the_release(self):
        self.patch("apps/spine/httproute.yaml", "        - name: spine", "        - name: spine-web")
        self.assert_only("route")

    def test_an_infrastructure_route_document_is_judged_by_12_too(self):
        """Snapshot adapter test: routes under `infrastructure/` feed into `routemodel.diagnose`."""
        self.write(
            "infrastructure/flux-webhook/httproute.yaml",
            """\
            apiVersion: gateway.networking.k8s.io/v1
            kind: HTTPRoute
            metadata:
              name: flux-webhook
            spec: 7
            """,
        )
        messages = self.messages()
        shapes = [m for m in messages if "`spec` is int, not a mapping" in m]
        self.assertEqual(len(shapes), 1, f"one shape, one sentence: {messages}")
        self.assertTrue(shapes[0].startswith("infrastructure/flux-webhook/httproute.yaml: "), messages)


class VipOwnershipTest(FixtureTree):
    """Check 13: VIP literals are declared in the pool table and used only by their owner."""

    spine = SPINE
    CHECK = checks.vip_ownership

    def test_a_vip_literal_must_be_declared_in_the_pool_table(self):
        self.patch(
            "infrastructure/edge/envoyproxy.yaml",
            "loadBalancerIP: 192.168.9.64",
            "loadBalancerIP: 192.168.9.65",
        )
        self.assert_only("vip")

    def test_a_vip_use_must_belong_to_its_owner(self):
        self.write(
            "apps/spine/configmap.yaml",
            """\
            apiVersion: v1
            kind: ConfigMap
            metadata:
              name: spine
            data:
              addr: 192.168.9.64
            """,
        )
        self.assert_only("vip")


class StorageClassesTest(FixtureTree):
    """Check 14: a storage class is declared, and every reference resolves."""

    spine = SPINE
    CHECK = checks.storage_classes

    def test_a_storage_class_reference_must_resolve(self):
        self.patch(
            "apps/spine/helmrelease.yaml",
            "  values:",
            "  values:\n    persistence:\n      data:\n"
            "        storageClassName: truenas-nfs-retian",
        )
        self.assert_only("storage")

    def test_no_declared_storage_class_is_itself_a_finding(self):
        self.delete("infrastructure/storage/storageclass.yaml")
        self.assert_only("storage")


class DesignDocsTest(FixtureTree):
    """Check 16: the retired design-doc record stays deleted (ADR-0087)."""

    spine = SPINE
    CHECK = checks.design_docs

    def test_a_design_doc_tree_anywhere_under_docs_is_a_finding(self):
        # ADR-0087 deleted the record the old check froze in place. The hazard it was
        # written for was the NEXT design doc, so no directory name is exempt.
        self.write("docs/design/plans/2026-12-20-something.md", "a plan\n")
        self.assert_only("design")

    def test_the_deleted_record_cannot_come_back_under_its_old_name(self):
        self.write("docs/superpowers/README.md", "restored\n")
        self.assert_only("design")


class EgressTest(FixtureTree):
    """Check 17: the direct-egress Snapshot adapter — the rules live in test_egressmodel.py."""

    spine = SPINE
    CHECK = checks.egress

    # Check 17 is a Snapshot ADAPTER (`egressmodel.diagnose` reads, compares and phrases — #417),
    # so what is pinned here is only what the adapter alone decides: WHICH files it hands the
    # model (every `*.yaml` under the policy directory, not one known name), that a policy file
    # which is GONE is a finding rather than a green read, and that the Cilium LB pool reaches
    # the model from `ippool.yaml` (an empty list there would quietly let a node's address also
    # be a service VIP — a silent direction, so it gets a case). Every rule about the HCL, the
    # CIDR bounds, the policy document's shape, and both comparison directions is
    # `scripts/tests/test_egressmodel.py`'s: a regression in that reading must fail there, in
    # the model that broke, rather than as a fixture case about a damaged repository.

    def test_a_node_without_its_policy(self):
        self.delete("infrastructure/egress-gateway/policy.yaml")
        # The empty policy directory is its own finding, then the orphaned node.
        self.assertEqual(self.labels(), ["egress", "egress"])

    def test_a_second_document_in_the_policy_dir_is_read(self):
        # One policy per node and one node: a second document for a hostname the node table
        # does not have is an orphan, and the DIRECTORY is what the adapter reads — a name it
        # had to recognise would have skipped this file instead.
        self.write(
            "infrastructure/egress-gateway/orphan.yaml",
            """\
            apiVersion: cilium.io/v2
            kind: CiliumEgressGatewayPolicy
            metadata:
              name: egress-retired
            spec:
              selectors:
                - nodeSelector:
                    matchLabels:
                      kubernetes.io/hostname: home-cp-9
              egressGateway:
                nodeSelector:
                  matchLabels:
                    kubernetes.io/hostname: home-cp-9
                egressIP: 192.168.9.81
            """,
        )
        self.assert_only("egress")

    def test_the_lb_pool_bounds_reach_the_model_from_ippool_yaml(self):
        """#399: one address cannot be both a node's SNAT source and a service VIP.

        A /27 widens the pool past .79, so .80 is still inside it and nothing else about the
        table changes — the overlap is the only thing wrong, and only `ippool.yaml` can say so.
        """
        self.patch(
            "terraform/variables.tf",
            'default = "192.168.9.80/30"',
            'default = "192.168.9.64/27"',
        )
        self.assert_only("egress")
        self.assertIn("overlaps the Cilium load-balancer pool", self.messages()[0])


class SpineIntegrityTest(FixtureTree):
    """The evaluate-level fixture claims — the SPINE is green on every check, and order holds.

    One case answers `evaluate`: a check that fires on a clean SPINE is caught here once
    rather than by reddening a neighbour's case. Every other case crosses the one check its
    class names (`CHECK = checks.<name>`). `test_report_order_...` spans two checks because
    its subject IS the report's order.
    """

    spine = SPINE

    def test_the_spine_alone_is_green(self):
        """The control: every case below is a single edit away from this."""
        self.assertEqual(self.labels(), [])

    def test_report_order_is_the_old_module_scope_order(self):
        """Two findings from different checks: the earlier check's line comes first.

        Pinned because ORDER is not the check numbering, and because the whole refactor
        promises identical output: a reordering would change every failing report silently.
        `gate_policy` (a broken Gateway policy) precedes `app_rules` (a hand-written
        parentRef).
        """
        self.patch(
            "apps/authelia/securitypolicy.yaml",
            "failOpen: false",
            "failOpen: true",
        )
        self.patch(
            "apps/spine/httproute.yaml",
            "  hostnames:",
            "  parentRefs:\n    - name: edge\n      namespace: networking\n  hostnames:",
        )
        messages = [f.msg for f in self.findings()]
        self.assertEqual(len(messages), 2, messages)
        self.assertTrue(messages[0].startswith("apps/authelia/securitypolicy.yaml"), messages)
        self.assertTrue(messages[1].startswith("apps/spine: httproute.yaml hand-writes"), messages)


class RowSchemaTest(FixtureTree):
    """Snapshot + HostClasses adapter tests for `checks.row_schema` (#331).

    Pure schema, template-read, comment-stripping, and field/conjunction validation live in
    `scripts/tests/test_rowschemamodel.py` (`rowschemamodel.diagnose`); these cases verify
    `Snapshot` adaptation, `HostClasses.hosts_of` wiring, external reader tracking, `all_rows`
    / `deps_of` projections, and real-tree parity.
    """

    spine = SPINE

    SPINE_ROW = "    - name: spine\n      path: apps/spine\n      edge: sso\n"
    PIVOT_ROW = "    - name: edge\n      path: infrastructure/edge\n"

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._real_snap = lintrepo.snapshot(REPO)

    def schema_findings(self) -> list[lintrepo.Finding]:
        """Only check 1b's findings — the check is the subject, not the tree."""
        return checks.row_schema(self.snapshot())

    def schema_lines(self) -> list[str]:
        return [f"{f.check}: {f.msg}" for f in self.schema_findings()]

    def add_row_field(self, rel: str, anchor: str, extra: str) -> None:
        """Append one row key to the fixture's named row (indent written exactly)."""
        self.patch(rel, anchor, anchor + extra)

    def test_the_spine_is_green(self):
        """The control: both templates read exactly what the schema declares."""
        self.assertEqual(self.schema_lines(), [])
        self.assertEqual(self.labels(), [])

    def test_row_schema_sits_after_registry_in_order(self):
        order = [check.name for check in checks.ORDER]
        self.assertEqual(order[order.index("registry") + 1], "row_schema")
        self.assertEqual(order[order.index("row_schema") + 1], "substrate")

    def test_an_external_citation_naming_a_file_the_commit_lost(self):
        """Snapshot tracking gate: missing cited reader file surfaces through `external_readers`.

        One line per citing field per roster — `public`, `preferred` and `mtls` — because `edge`
        declares no reader at all (ADR-0051 retired its last one).
        """
        self.delete("terraform/cloudflare/locals.tf")
        lines = self.schema_lines()
        self.assertEqual(len(lines), 6, lines)
        self.assertIn("declared read outside the template by terraform/cloudflare/locals.tf", lines[0])

    def test_the_real_tree_gains_no_finding_from_the_row_schemas(self):
        """Real-tree parity control for check 1b."""
        self.assertEqual([f.msg for f in checks.row_schema(self._real_snap)], [])

    # -- "every row", derived ONCE (`all_rows`) ------------------------------

    def test_no_name_is_registered_by_both_resourcesets(self):
        """Both templates render into flux-system, so no name may live in both registries."""
        both = sorted(
            set(checks.rows(self._real_snap)) & {r["name"] for r in checks.pivot_rows(self._real_snap)}
        )
        self.assertEqual(both, [], f"registered by BOTH ResourceSets: {both}")

    def test_a_row_is_every_registration_and_the_registry_row_wins(self):
        """`all_rows` merges both registries with the App Registry winning collisions."""
        self.patch(
            "clusters/home/infra-pivot.yaml",
            "    - name: edge\n      path: infrastructure/edge\n",
            "    - name: edge\n      path: infrastructure/edge\n"
            "    - name: spine\n      path: infrastructure/edge\n      edge: machine\n",
        )
        snap = self.snapshot()
        merged = checks.all_rows(snap)
        self.assertEqual(
            merged.keys() and set(merged),
            {"authelia", "casdoor", "spine", "voidauth", "edge", "flux-webhook"},
        )
        self.assertEqual(merged["spine"]["edge"], "sso", "the registry row wins")
        self.assertEqual(merged["spine"]["path"], "apps/spine")
        self.assertEqual(set(checks.rows(snap)), {"authelia", "casdoor", "spine", "voidauth"})
        self.assertIn("spine", {r["name"] for r in checks.pivot_rows(snap)})

    def test_deps_of_reads_a_dep_declared_by_either_resourceset(self):
        """`deps_of` sees both App Registry and Infra Pivot rows."""
        self.patch(
            "clusters/home/infra-pivot.yaml",
            "    - name: edge\n      path: infrastructure/edge\n",
            "    - name: edge\n      path: infrastructure/edge\n"
            "    - name: mirror\n      path: infrastructure/edge\n      deps:\n        - name: authelia\n",
        )
        snap = self.snapshot()
        self.assertEqual(checks.deps_of(snap, "mirror"), {"authelia"})
        self.assertEqual(checks.deps_of(snap, "spine"), {"edge"})
        self.assertEqual(checks.deps_of(snap, "nowhere"), set())

    def test_a_pivot_row_with_a_misspelled_gate_class(self):
        """End-to-end label propagation (`[edge]`) from `rowschemamodel` through `row_schema`."""
        self.add_row_field(
            "clusters/home/infra-pivot.yaml", self.PIVOT_ROW, "      edge: machin\n"
        )
        self.assert_only("edge")
        (finding,) = self.schema_findings()
        self.assertIn("clusters/home/infra-pivot.yaml: row 'edge'", finding.msg)
        self.assertIn("not a Gate Class", finding.msg)

    def test_a_registry_row_with_a_misspelled_gate_class(self):
        """A misspelled `edge:` is 1b's value finding — the policy table has no row to weigh."""
        self.patch("clusters/home/app-registry.yaml", "      edge: sso", "      edge: so")
        self.assertEqual(self.labels(), ["edge"])

    def test_public_true_on_a_native_row_is_the_legal_combination(self):
        """`HostClasses.hosts_of` wiring allows a routed `native` row with `public: true`."""
        self.patch(
            "clusters/home/app-registry.yaml",
            self.SPINE_ROW,
            "    - name: tv\n      path: apps/tv\n      edge: native\n      public: true\n      deps:\n        - name: edge\n"
            + self.SPINE_ROW,
        )
        self.write(
            "apps/tv/helmrelease.yaml",
            """\
            apiVersion: helm.toolkit.fluxcd.io/v2
            kind: HelmRelease
            metadata:
              name: tv
            spec:
              chartRef:
                kind: OCIRepository
                name: app-template
              releaseName: tv
              values:
                service:
                  main:
                    ports:
                      http:
                        port: 8080
            """,
        )
        self.write(
            "apps/tv/httproute.yaml",
            """\
            apiVersion: gateway.networking.k8s.io/v1
            kind: HTTPRoute
            metadata:
              name: tv
            spec:
              hostnames: ["tv.${cluster_domain}"]
              rules:
                - backendRefs:
                    - name: tv
                      port: 8080
            """,
        )
        self.patch(
            "apps/casdoor/init-data-configmap.yaml",
            '        {"domain": "spine.${cluster_domain}", "casdoorApplication": "gate-bypass", "publicPaths": ["/"]},\n',
            '        {"domain": "spine.${cluster_domain}", "casdoorApplication": "gate-bypass", "publicPaths": ["/"]},\n'
            '        {"domain": "tv.${cluster_domain}", "casdoorApplication": "gate-bypass", "publicPaths": ["/"]},\n',
        )
        self.assertEqual(self.schema_lines(), [])
        self.assertEqual(self.labels(), [])

    def test_a_public_row_must_serve_a_hostname(self):
        """`HostClasses.hosts_of` returns empty for an app without `httproute.yaml`."""
        self.patch(
            "clusters/home/app-registry.yaml",
            self.SPINE_ROW,
            "    - name: tv\n      path: apps/tv\n      edge: native\n      public: true\n      deps:\n"
            "        - name: edge\n" + self.SPINE_ROW,
        )
        self.write(
            "apps/tv/helmrelease.yaml",
            """\
            apiVersion: helm.toolkit.fluxcd.io/v2
            kind: HelmRelease
            metadata:
              name: tv
            spec:
              chartRef:
                kind: OCIRepository
                name: app-template
            """,
        )
        (finding,) = self.schema_findings()
        self.assertEqual(finding.check, "edge")
        self.assertIn("row 'tv'", finding.msg)
        self.assertIn("apps/tv/httproute.yaml", finding.msg)

    def test_a_row_that_is_not_a_mapping(self):
        """Non-mapping row finding fires alongside downstream `registry`/`route`/`edge` losses."""
        self.patch(
            "clusters/home/app-registry.yaml",
            "    - name: spine\n      path: apps/spine\n",
            "    - path: apps/spine\n",
        )
        self.assertEqual(self.labels(), ["registry", "registry", "route"])
        (finding,) = self.schema_findings()
        self.assertIn("input row #3 is", finding.msg)
        self.assertIn("not a mapping with a `name`", finding.msg)


    def test_retired_profile_field(self):
        self.patch(
            "clusters/home/app-registry.yaml",
            "      edge: sso",
            "      edge: sso\n      profile: proxy",
        )
        self.assertEqual([f.check for f in self.schema_findings()], ["profile"])

    def test_edge_value_must_be_one_of_the_four(self):
        self.patch("clusters/home/app-registry.yaml", "      edge: sso", "      edge: so")
        # One finding: a value outside the vocabulary classifies nothing, and neither the
        # gate's requirements nor the row's public surface can be derived from it.
        findings = self.schema_findings()
        self.assertEqual([f.check for f in findings], ["edge"])
        msg = next(f.msg for f in findings if "declares edge:" in f.msg)
        self.assertIn("not a Gate Class", msg)
        self.assertIn("cannot be derived", msg)
        self.assertNotIn("gated_hosts", msg)

    def test_a_registry_spec_that_is_not_a_mapping_is_1bs_finding_alone(self):
        """`spec: 7` on a ResourceSet: 1b names it, and nothing inside it is judged.

        The row set, its schema and the two template steps all live under one `spec`, and
        three readers reach into it — 1b for the rows, 6 for the HTTPRoute patch and 11 for
        the steps and their prune annotations. Each of them used to arrive at `.get` on an
        int, so the shape is named ONCE, by the check that owns that document, and the other
        two decline: neither "spec.steps is missing" nor "no HTTPRoute patch" is sayable
        about a template nobody could read — the second would accredit the file with
        omitting what it wrote.

        What DOES follow is the row set being empty for every consumer: the row-set checks
        then report the apps as unregistered. That is the cascade `rows()`'s docstring
        already accepts for a malformed ROW, and it is a consequence of the shape rather
        than a second sentence about it.
        """
        self.write(
            "clusters/home/app-registry.yaml",
            """\
            apiVersion: fluxcd.controlplane.io/v1
            kind: ResourceSet
            metadata:
              name: app-registry
              namespace: flux-system
            spec: 7
            """,
        )
        messages = [f.msg for f in self.schema_findings()]
        shapes = [m for m in messages if "`spec` is int" in m]
        self.assertEqual(len(shapes), 1, f"one shape, one sentence: {messages}")
        self.assertTrue(shapes[0].startswith("clusters/home/app-registry.yaml: "), messages)
        self.assertEqual(len([m for m in messages if "is int, not" in m]), 1, messages)
        # The two neighbour sentences are declined, not added: 11 does not call the steps
        # missing and 6 does not call the HTTPRoute patch missing, on a spec nobody read.
        self.assertEqual(checks.namespaces(self.snapshot()), [], messages)
        self.assertEqual(checks.app_rules(self.snapshot()), [], messages)

    def test_registry_inputs_that_are_not_a_list_are_named_once(self):
        """`inputs: 7`: the row set is 1b's, and no row is judged out of a number."""
        self.patch("clusters/home/app-registry.yaml", "  inputs:\n", "  inputs: 7\n  unused:\n")
        messages = [f.msg for f in self.schema_findings()]
        shapes = [m for m in messages if "`spec.inputs` is int" in m]
        self.assertEqual(len(shapes), 1, f"one shape, one sentence: {messages}")
        self.assertTrue(shapes[0].startswith("clusters/home/app-registry.yaml: "), messages)
        self.assertEqual(len([m for m in messages if "is int, not" in m]), 1, messages)


class RegistrationGraphTest(FixtureTree):
    """4d. Snapshot adapter tests for `registrationgraph.diagnose` across both ResourceSets (#332).

    Pure graph invariants (self-loops, rotation stability, shortest loop, SCC deduplication,
    and multiple components) live directly at `registrationgraph.diagnose`'s interface in
    `scripts/tests/test_registrationgraph.py`; these cases pin that check 4d feeds both
    ResourceSets merged into one graph and files findings under `[deps]`.
    """

    spine = SPINE

    def infra_row(self, name: str, deps: list[str]) -> None:
        """One extra infra-pivot row, as a plain build root check 4 can resolve.

        A ConfigMap in a directory with no kustomization.yaml is what the pivot calls
        a build root, so the row's `path` assertion is satisfied without inventing a
        resource kind another check would then argue about.
        """
        self.write(
            f"infrastructure/{name}/configmap.yaml",
            f"apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: {name}\n",
        )
        block = f"    - name: {name}\n      path: infrastructure/{name}\n"
        block += "      deps:\n" + "".join(f"        - name: {d}\n" for d in deps)
        self.patch(
            "clusters/home/infra-pivot.yaml",
            "    - name: edge\n      path: infrastructure/edge\n",
            "    - name: edge\n      path: infrastructure/edge\n" + block,
        )

    def cycle_lines(self) -> list[str]:
        return [f.msg for f in self.findings() if f.check == "deps"]

    def test_the_spine_alone_is_green(self):
        """The control: the merge is a DAG until one of the cases below bends it."""
        self.assertEqual(self.findings(), [])

    def test_a_cycle_inside_the_app_registry_names_its_path(self):
        # authelia → edge and spine → edge are both fine; adding each other closes a
        # loop that resolves on every edge, which is exactly the probed shape.
        self.patch(
            "clusters/home/app-registry.yaml",
            "      deps:\n        - name: edge\n    - name: casdoor",
            "      deps:\n        - name: edge\n        - name: spine\n    - name: casdoor",
        )
        self.patch(
            "clusters/home/app-registry.yaml",
            "    - name: spine\n      path: apps/spine\n      edge: sso\n      deps:\n        - name: edge\n",
            "    - name: spine\n      path: apps/spine\n      edge: sso\n      deps:\n        - name: edge\n        - name: authelia\n",
        )
        self.assertEqual(self.labels(), ["deps"])
        self.assertEqual(
            self.cycle_lines(),
            [
                "cycle: authelia → spine → authelia — each row on the path renders its deps "
                "into spec.dependsOn, so every Kustomization on it waits for the next to become "
                "Ready and none of them ever applies (#332)"
            ],
        )

    def test_a_cycle_inside_the_infra_pivot_names_its_path(self):
        self.infra_row("alpha", ["beta"])
        self.infra_row("beta", ["alpha"])
        self.assertEqual(self.labels(), ["deps"])
        self.assertEqual(len(self.cycle_lines()), 1, self.cycle_lines())
        self.assertIn("cycle: alpha → beta → alpha", self.cycle_lines()[0])

    def test_a_cycle_spanning_both_resourcesets_names_its_path(self):
        """The merge is the graph: neither list is cyclic on its own here.

        The spine's `spine` row already depends on the pivot's `edge` row; the return
        leg is a pivot row depending on an app, which check 4 rejects on its own (a
        pivot row's dep must be a pivot row) — so this damage reports twice, and the
        [deps] line is the one that says WHERE the loop is. That is also the whole
        argument for the merge: two per-ResourceSet walks would see two acyclic lists
        and report nothing.
        """
        self.patch(
            "clusters/home/infra-pivot.yaml",
            "    - name: edge\n      path: infrastructure/edge\n",
            "    - name: edge\n      path: infrastructure/edge\n      deps:\n        - name: spine\n",
        )
        self.assertEqual(self.labels(), ["deps", "pivot"])
        self.assertEqual(len(self.cycle_lines()), 1, self.cycle_lines())
        self.assertIn("cycle: edge → spine → edge", self.cycle_lines()[0])


class PublicSurfaceTest(FixtureTree):
    """Snapshot adapter tests for `checks.public_surface` (`HostClasses` + file presence).

    HCL string invariants live in `scripts/tests/test_publicsurface.py` (`publicsurface.diagnose`);
    these cases verify tracked-file gating, the `enroll.tf` tombstone, and `HostClasses.public_hosts()`
    wiring against `SPINE`.
    """

    spine = SPINE

    def surface_findings(self) -> list[lintrepo.Finding]:
        return checks.public_surface(self.snapshot())

    def test_missing_tunnel_or_locals_declines_loudly(self):
        self.delete("terraform/cloudflare/tunnel.tf")
        self.assert_only("edge")
        self.assertIn("tunnel.tf is missing", self.messages()[0])

        self.setUp()
        self.delete("terraform/cloudflare/locals.tf")
        findings = self.surface_findings()
        self.assertEqual(len(findings), 1, findings)
        self.assertEqual(findings[0].check, "edge")
        self.assertIn("locals.tf is missing", findings[0].msg)

    def test_reintroducing_enroll_tf_is_an_edge_finding(self):
        self.write("terraform/cloudflare/enroll.tf", "# retired\n")
        self.assert_only("edge")
        self.assertIn("enroll.tf is back", self.messages()[0])

    def test_missing_saas_tf_declines_loudly(self):
        self.delete("terraform/cloudflare/saas.tf")
        findings = self.surface_findings()
        self.assertEqual(len(findings), 1, findings)
        self.assertEqual(findings[0].check, "edge")
        self.assertIn("saas.tf is missing", findings[0].msg)
        self.assertIn("1000", findings[0].msg)

    def test_published_row_host_and_router_ssh_are_allowed_literals(self):
        self.patch(
            "clusters/home/app-registry.yaml",
            "    - name: spine\n      path: apps/spine\n      edge: sso\n",
            "    - name: tv\n      path: apps/tv\n      edge: native\n      public: true\n"
            "      deps:\n        - name: edge\n"
            "    - name: spine\n      path: apps/spine\n      edge: sso\n",
        )
        self.write(
            "apps/tv/helmrelease.yaml",
            """\
            apiVersion: helm.toolkit.fluxcd.io/v2
            kind: HelmRelease
            metadata:
              name: tv
              namespace: tv
            spec:
              releaseName: tv
              chartRef:
                kind: OCIRepository
                name: app-template
              values:
                service:
                  main:
                    ports:
                      http:
                        port: 80
            """,
        )
        self.write(
            "apps/tv/httproute.yaml",
            """\
            apiVersion: gateway.networking.k8s.io/v1
            kind: HTTPRoute
            metadata:
              name: tv
              namespace: tv
            spec:
              hostnames:
                - tv.${cluster_domain}
              rules:
                - backendRefs:
                    - name: tv
                      port: 80
            """,
        )
        self.patch(
            "apps/casdoor/init-data-configmap.yaml",
            '        {"domain": "spine.${cluster_domain}", "casdoorApplication": "gate-bypass", "publicPaths": ["/"]},\n',
            '        {"domain": "spine.${cluster_domain}", "casdoorApplication": "gate-bypass", "publicPaths": ["/"]},\n'
            '        {"domain": "tv.${cluster_domain}", "casdoorApplication": "gate-bypass", "publicPaths": ["/"]},\n',
        )
        self.patch(
            "terraform/cloudflare/tunnel.tf",
            '[{ service = "http_status:404" }],',
            '[\n'
            '        { hostname = "tv.${cluster_domain}", service = "http_status:404" },\n'
            '        { hostname = "router-ssh.${cluster_domain}", service = "ssh://192.168.9.1:22" },\n'
            '      ],',
        )
        self.assertEqual(self.labels(), [])


class KeyOrderTest(FixtureTree):
    """Check 20 (#366): the structural key order, owned by the lint instead of a document.

    Its own spine, and `checks.key_order` called directly, because the check's subject is a
    manifest's field order — not the shared tree's whole report. The vendored exemption is
    exercised against the REAL `VENDORED` table (the spine puts a misordered document at a
    vendored path), so the case cannot pass by monkeypatching the table away.
    """

    spine = {
        "apps/one/helmrelease.yaml": """\
            apiVersion: helm.toolkit.fluxcd.io/v2
            kind: HelmRelease
            metadata:
              name: one
              namespace: one
              labels:
                app: one
            spec: {}
            """,
        # `data` sits between `kind` and `metadata` on purpose: the table does not name it,
        # so this check must not place it.
        "apps/two/configmap.yaml": """\
            apiVersion: v1
            kind: ConfigMap
            data:
              a: b
            metadata:
              name: two
            """,
        # A real vendored path: the same misordering a vendor copy is allowed to carry.
        "infrastructure/snapshot-controller/20-controller.yaml": """\
            kind: Deployment
            apiVersion: apps/v1
            metadata:
              name: snapshot-controller
            """,
        "apps/three/multi.yaml": """\
            ---
            apiVersion: v1
            kind: ConfigMap
            metadata:
              name: ok
            ---
            apiVersion: v1
            kind: ConfigMap
            metadata:
              name: also-ok
            """,
        # `metadata` that is not a mapping is the reader's shape finding, not this check's.
        "apps/four/odd.yaml": """\
            apiVersion: v1
            kind: ConfigMap
            metadata: []
            """,
    }

    def order_findings(self) -> list[lintrepo.Finding]:
        return checks.key_order(self.snapshot())

    def lines(self) -> list[str]:
        return [f"{finding.check}: {finding.msg}" for finding in self.order_findings()]

    def test_the_spine_is_ordered(self):
        """Control: an unlisted key between `kind` and `metadata`, a misordered vendored
        document, and a `metadata` that is not a mapping all pass — the last without
        crashing, because a non-mapping is the reader's finding to make."""
        self.assertEqual(self.lines(), [])

    def test_kind_before_api_version_is_reported_with_the_file(self):
        self.patch(
            "apps/one/helmrelease.yaml",
            "apiVersion: helm.toolkit.fluxcd.io/v2\nkind: HelmRelease",
            "kind: HelmRelease\napiVersion: helm.toolkit.fluxcd.io/v2",
        )
        lines = self.lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("apps/one/helmrelease.yaml", lines[0])
        self.assertIn("`apiVersion` must come before `kind`", lines[0])

    def test_metadata_out_of_order_is_reported(self):
        self.patch("apps/one/helmrelease.yaml", "  name: one\n  namespace: one", "  namespace: one\n  name: one")
        lines = self.lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("metadata.`name` must come before metadata.`namespace`", lines[0])

    def test_a_key_the_table_does_not_name_is_never_placed(self):
        """Move `data` above `apiVersion`: still no finding, because the table is the rule."""
        self.patch(
            "apps/two/configmap.yaml",
            "apiVersion: v1\nkind: ConfigMap\ndata:\n  a: b\nmetadata:",
            "data:\n  a: b\napiVersion: v1\nkind: ConfigMap\nmetadata:",
        )
        self.assertIn("data:", self.files["apps/two/configmap.yaml"])
        self.assertEqual(self.lines(), [])

    def test_a_vendored_document_is_exempt_and_the_table_says_why(self):
        self.assertIn("infrastructure/snapshot-controller/20-controller.yaml", checks.docs_order.VENDORED)
        self.assertEqual(self.lines(), [])

    def test_the_second_document_of_a_file_is_judged_and_named(self):
        self.patch(
            "apps/three/multi.yaml",
            "---\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: also-ok",
            "---\nkind: ConfigMap\napiVersion: v1\nmetadata:\n  name: also-ok",
        )
        lines = self.lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("apps/three/multi.yaml (document 2)", lines[0])


class SopsRecipientTest(FixtureTree):
    """Check 21 (ADR-0054): one post-quantum age recipient, in the rules and in every file.

    Its own spine rather than `SPINE`: the check reads two things the shared tree does not
    have — the creation rules, and a `*.sops.yaml` that actually carries a `sops:` block — and
    it is judged through `checks.sops_recipient`, so a case asserts this check's verdict alone.

    The armour is built the way sops writes it: a BEGIN/END line around base64 lines, each an
    UNPADDED base64 of a piece of the age header, and the first piece carries the version line
    AND the `-> <TYPE>` recipient stanza together — the shape a per-line `startswith` cannot
    see, which is how the first draft of this check reported every file as legacy.
    """

    PQ_RULES = """\
        creation_rules:
          - path_regex: ^.*\\.sops\\.ya?ml$
            age: age1pq1fixture
        """

    spine = {".sops.yaml": PQ_RULES}

    def setUp(self) -> None:
        super().setUp()
        # Built in setUp rather than on the class dict: a class-level spine is dedented ONCE
        # into `self.files`, and a ciphertext body is assembled, not dedented.
        self.write("apps/one/pq.sops.yaml", self._ciphertext("mlkem768x25519"))

    @staticmethod
    def _armour(stanza_type: str) -> str:
        header = f"age-encryption.org/v1\n-> {stanza_type} FIXTUREBODY0123456789==\n--- MAC\n"
        encoded = base64.b64encode(header.encode()).decode().rstrip("=")
        return f"-----BEGIN AGE ENCRYPTED FILE-----\n{encoded}\n-----END AGE ENCRYPTED FILE-----\n"

    @classmethod
    def _ciphertext(cls, *stanza_types: str) -> str:
        # Assembled at ZERO indentation and written with `commit=True` through `write`,
        # which dedents — a no-op on an already-flush body — so the stanza lines keep the
        # 12 spaces `sops.age[]` needs under `sops:`.
        stanzas = "".join(
            "        - enc: |-\n"
            + "".join(f"            {line}\n" for line in cls._armour(t).splitlines())
            for t in stanza_types
        )
        return (
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: one\n"
            "stringData:\n"
            "  A: ENC[AES256_GCM,data:AA==,iv:AA==,tag:AA==,type:str]\n"
            "sops:\n"
            "    age:\n"
            f"{stanzas}"
            "    mac: ENC[AES256_GCM,data:AA==]\n"
        )

    def sops_lines(self) -> list[str]:
        return [f"{f.check}: {f.msg}" for f in checks.sops_recipient(self.snapshot())]

    def test_the_spine_alone_is_green(self):
        self.assertEqual(self.sops_lines(), [])

    def test_a_ciphertext_to_a_legacy_recipient(self):
        self.write("apps/one/legacy.sops.yaml", self._ciphertext("X25519"))
        lines = self.sops_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("apps/one/legacy.sops.yaml: encrypted to a legacy", lines[0])

    def test_the_rules_naming_a_legacy_recipient(self):
        self.write(".sops.yaml", self.PQ_RULES.replace("age1pq1fixture", "age1legacyfixture0000"))
        lines = self.sops_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("is not post-quantum", lines[0])

    def test_the_rules_naming_two_recipients(self):
        self.write(".sops.yaml", self.PQ_RULES + "            age: age1pq1second\n")
        lines = self.sops_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("names 2 age recipient(s)", lines[0])

    def test_a_ciphertext_to_two_recipients(self):
        self.write("apps/one/two.sops.yaml", self._ciphertext("mlkem768x25519", "X25519"))
        lines = self.sops_lines()
        # Two findings, deliberately: the legacy stanza AND the count are two different
        # repairs (re-wrap vs. sync with the rules), and a reader needs both.
        self.assertEqual(len(lines), 2, lines)
        self.assertTrue(any("encrypted to 2 age recipient" in line for line in lines), lines)
        self.assertTrue(any("encrypted to a legacy" in line for line in lines), lines)

    def test_an_unencrypted_sops_named_file_is_not_this_checks_subject(self):
        # The add-app scaffold writes a plaintext `*.sops.yaml` for `sops -e` to encrypt;
        # no `sops:` block means nothing is wrapped yet, and the producer's own encrypt
        # and Flux's decrypt are what judge it.
        self.write("apps/one/plain.sops.yaml", "apiVersion: v1\nkind: Secret\n")
        self.assertEqual(self.sops_lines(), [])


class YamlDoorTest(FixtureTree):
    """Check 22: YAML reads go through `yamlio`, and the two files allowed to say otherwise.

    Its own (empty) spine rather than `SPINE`: the check reads `scripts/**.py` and no manifest
    is a script, so a case here is the whole fixture. Judged through `checks.yaml_door` rather
    than `self.findings()`, which would need every other check green around the probe — the
    point of the case is this check's verdict, not the spine's.

    The two false-negative shapes it must NOT report are asserted explicitly, because they are
    the reason the check parses instead of grepping: prose quoting the old spelling (this repo
    documents its own past), and `yaml.safe_dump`/`yaml.YAMLError`, which are writing and error
    handling rather than the door's subject.
    """

    def door_lines(self) -> list[str]:
        return [f"{f.check}: {f.msg}" for f in checks.yaml_door(self.snapshot())]

    def test_the_spine_alone_is_green(self):
        self.assertEqual(self.door_lines(), [])

    def test_a_reader_named_directly_is_a_finding_with_file_and_line(self):
        self.write("scripts/probe.py", "import yaml\n\ndoc = yaml.safe_load('a: 1')\n")
        lines = self.door_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("scripts/probe.py:3", lines[0])
        self.assertIn("yaml.safe_load", lines[0])

    def test_a_reader_written_as_a_from_import_is_caught_too(self):
        self.write("scripts/probe.py", "from yaml import safe_load_all\n")
        lines = self.door_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("from yaml import safe_load_all", lines[0])

    def test_the_door_itself_is_what_a_script_should_name(self):
        self.write("scripts/probe.py", "import yamlio\n\ndoc = yamlio.load('a: 1')\n")
        self.assertEqual(self.door_lines(), [], "yamlio is the door, not a finding")

    def test_the_two_exemptions_are_the_door_and_its_suite(self):
        self.write("scripts/yamlio.py", "import yaml\n\nLOADER = yaml.SafeLoader\n")
        self.write("scripts/tests/test_yamlio.py", "import yaml\n\nDOC = yaml.safe_load('a: 1')\n")
        self.assertEqual(self.door_lines(), [], "the fallback and the parity case must be allowed to say it")

    def test_writing_and_the_error_type_are_not_the_subject(self):
        self.write(
            "scripts/probe.py",
            "import yaml\n\ntext = yaml.safe_dump({'a': 1})\n\ntry:\n    pass\nexcept yaml.YAMLError:\n    pass\n",
        )
        self.assertEqual(self.door_lines(), [])

    def test_prose_quoting_the_old_spelling_is_not_code(self):
        self.write(
            "scripts/probe.py",
            '"""Replaces the old `yaml.safe_load(text)["data"]` read."""\n# was yaml.safe_load_all(text)\nX = 1\n',
        )
        self.assertEqual(self.door_lines(), [], "a docstring and a comment are not calls")


ISCSI_CLASS = """\
    apiVersion: storage.k8s.io/v1
    kind: StorageClass
    metadata:
      name: truenas-iscsi-snap30d
    provisioner: driver.truenas.com
    parameters:
      protocol: iscsi
      pool: nova
    """

NFS_CLASS = """\
    apiVersion: storage.k8s.io/v1
    kind: StorageClass
    metadata:
      name: truenas-nfs-snap30d
    provisioner: driver.truenas.com
    parameters:
      protocol: nfs
      pool: nova
    """


def pvc(*, modes: str, cls: str, name: str = "shared") -> str:
    """A claim document in the shape the check reads — one access mode, one class."""
    return (
        "apiVersion: v1\n"
        "kind: PersistentVolumeClaim\n"
        "metadata:\n"
        f"  name: {name}\n"
        "  namespace: one\n"
        "spec:\n"
        "  accessModes:\n"
        f"    - {modes}\n"
        "  resources:\n"
        "    requests:\n"
        "      storage: 1Gi\n"
        f"  storageClassName: {cls}\n"
    )


class ProtocolBoundaryTest(FixtureTree):
    """Check 24: `ReadWriteMany` on a block class is the one pairing that cannot work (ADR-0075).

    Its own (empty) spine and judged through `checks.protocol_boundary`, like check 22's cases: a
    claim under `apps/one` would otherwise have to keep every other check green around it, and
    what a case here asserts is this check's verdict.

    The DECLINE is a case of its own: a class that declares no `protocol` must not be judged, and
    the fixture's class carries none — guessing a protocol from a class's NAME is the mistake this
    check exists to avoid making, not one to repeat inside it.
    """

    def findings_for(self) -> list[str]:
        return [f.msg for f in checks.protocol_boundary(self.snapshot())]

    def test_a_shared_claim_on_a_block_class_is_a_finding(self):
        self.write("infrastructure/storage/iscsi.yaml", ISCSI_CLASS)
        self.write("apps/one/volume-pvc.yaml", pvc(modes="ReadWriteMany", cls="truenas-iscsi-snap30d"))
        messages = self.findings_for()
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("apps/one/volume-pvc.yaml: spec.accessModes is ReadWriteMany", messages[0])
        self.assertIn("'truenas-iscsi-snap30d'", messages[0])
        self.assertIn("ADR-0075", messages[0])

    def test_one_writer_on_a_block_class_is_green(self):
        self.write("infrastructure/storage/iscsi.yaml", ISCSI_CLASS)
        self.write("apps/one/volume-pvc.yaml", pvc(modes="ReadWriteOnce", cls="truenas-iscsi-snap30d"))
        self.assertEqual(self.findings_for(), [])

    def test_a_shared_claim_on_an_nfs_class_is_green(self):
        """The rule is about the pairing, not about `ReadWriteMany` — NFS is what sharing is for."""
        self.write("infrastructure/storage/nfs.yaml", NFS_CLASS)
        self.write("apps/one/volume-pvc.yaml", pvc(modes="ReadWriteMany", cls="truenas-nfs-snap30d"))
        self.assertEqual(self.findings_for(), [])

    def test_a_class_that_names_no_protocol_is_declined_not_accused(self):
        """`truenas-nfs-retain` declares no `parameters.protocol`; the check says nothing about it.

        It could be read off the name, and that is exactly what the check refuses to do: the
        name is a convention this repo keeps, not a declaration the driver obeys.
        """
        self.write(
            "infrastructure/storage/legacy.yaml",
            "apiVersion: storage.k8s.io/v1\n"
            "kind: StorageClass\n"
            "metadata:\n"
            "  name: truenas-nfs-retain\n"
            "provisioner: driver.truenas.com\n",
        )
        self.write("apps/one/volume-pvc.yaml", pvc(modes="ReadWriteMany", cls="truenas-nfs-retain"))
        self.assertEqual(self.findings_for(), [])

    def test_a_statefulset_template_is_judged_by_its_own_path(self):
        """`volumeClaimTemplates` is where half this repo's claims are written (ADR-0062)."""
        self.write("infrastructure/storage/iscsi.yaml", ISCSI_CLASS)
        self.write(
            "apps/one/statefulset.yaml",
            "apiVersion: apps/v1\n"
            "kind: StatefulSet\n"
            "metadata:\n"
            "  name: one\n"
            "  namespace: one\n"
            "spec:\n"
            "  serviceName: one\n"
            "  selector:\n"
            "    matchLabels:\n"
            "      app: one\n"
            "  template:\n"
            "    metadata:\n"
            "      labels:\n"
            "        app: one\n"
            "    spec:\n"
            "      containers:\n"
            "        - name: app\n"
            "          image: one:1\n"
            "  volumeClaimTemplates:\n"
            "    - metadata:\n"
            "        name: personal\n"
            "      spec:\n"
            "        accessModes:\n"
            "          - ReadWriteMany\n"
            "        storageClassName: truenas-iscsi-snap30d\n"
            "        resources:\n"
            "          requests:\n"
            "            storage: 1Gi\n",
        )
        messages = self.findings_for()
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("spec.volumeClaimTemplates[0].spec.accessModes is ReadWriteMany", messages[0])


class AdrNumbersTest(FixtureTree):
    """Check 23: one number, one decision — and the links a renumbering leaves behind.

    Its own (empty) spine, and judged through `checks.adr_numbers` rather than
    `self.findings()`: what a case asserts is this check's verdict on a directory of
    documents, not the whole report a shared tree would produce around it.

    The non-rule is asserted too — `test_a_hole_in_the_sequence_is_the_formats_own_shape` —
    because "numbers are dense" is the first thing a reader will assume a numbering check
    means, and ADR-FORMAT deletes the ADR a new one replaces.
    """

    def adr_lines(self) -> list[str]:
        return [f.check + ": " + f.msg for f in checks.adr_numbers(self.snapshot())]

    def test_the_spine_alone_is_green(self):
        self.write("docs/adr/0001-one-decision.md", "An ADR.\n")
        self.assertEqual(self.adr_lines(), [])

    def test_two_decisions_claiming_one_number(self):
        # The 2026-12-10 shape, in a fixture: two branches each scanned the directory and
        # each took the highest number, so both files are well-formed and only the pair is
        # wrong.
        self.write("docs/adr/0069-casdoor-holds-the-directory.md", "A.\n")
        self.write("docs/adr/0069-pools-run-a-toolbox-image.md", "B.\n")
        lines = self.adr_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("2 decisions claim number 0069", lines[0])
        self.assertIn("0069-casdoor-holds-the-directory.md", lines[0])
        self.assertIn("0069-pools-run-a-toolbox-image.md", lines[0])

    def test_a_filename_outside_the_numbered_shape(self):
        self.write("docs/adr/toolbox.md", "A decision with no number.\n")
        lines = self.adr_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("not `NNNN-slug.md`", lines[0])

    def test_a_link_to_an_adr_that_is_not_there(self):
        # Both real cases this check found on 2026-12-10: the target had been renumbered and
        # the inbound link was not.
        self.write("docs/adr/0061-two-hops.md", "Amends [ADR-0020](0020-gate-class-taxonomy.md).\n")
        self.write("docs/adr/0020-edge-gate-classes.md", "The gate.\n")
        lines = self.adr_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("0020-gate-class-taxonomy.md", lines[0])

    def test_a_link_that_resolves_is_not_a_finding(self):
        self.write("docs/adr/0067-identity.md", "Reads [ADR-0029](0029-registry.md) and [ADR-0029](0029-registry.md#why).\n")
        self.write("docs/adr/0029-registry.md", "The credential.\n")
        self.assertEqual(self.adr_lines(), [], "an anchor on a real target is still a real target")

    def test_a_hole_in_the_sequence_is_the_formats_own_shape(self):
        # ADR-FORMAT: write a new ADR, list the old approach among its alternatives, delete
        # the old file. Git keeps it; the directory has a hole.
        self.write("docs/adr/0001-first.md", "A.\n")
        self.write("docs/adr/0007-seventh.md", "B.\n")
        self.assertEqual(self.adr_lines(), [], "contiguity is not this check's rule")


class DocsCommandTest(FixtureTree):
    """Check 19 (#365): a command the front-door docs advertise must resolve.

    Its own spine rather than `SPINE`: the check reads three files no other class needed —
    the task table, and the two documents — and it is judged on its own through
    `checks.docs`, so what a case asserts is this check's verdict rather than the shared
    tree's whole report.
    """

    spine = {
        ".mise/config.toml": """\
            [tools]
            terraform = "1.17.2"

            [tasks.render]
            description = "render one build root"
            run = "uv run scripts/buildroots.py"

            [tasks."validate:lint"]
            description = "the consistency lint"
            alias = "lint-test"
            run = "uv run scripts/lint.py"
            """,
        "scripts/buildroots.py": "#!/usr/bin/env python3\n",
        "scripts/lint.py": "#!/usr/bin/env python3\n",
        "scripts/bin/terraform": "#!/usr/bin/env bash\n",
        "terraform/backend.tf": "# the directory a documented -chdir may name\n",
        "CLAUDE.md": """\
            # Repo notes

            ```bash
            mise run render apps/qui
            uv run scripts/buildroots.py apps/qui
            PATH="$PWD/scripts/bin:$PATH" terraform -chdir=terraform plan
            ```

            Prose may name `mise run nonexistent` — that is a sentence, not a command.
            """,
        "README.md": """\
            # README

            ```console
            mise run lint-test
            ```
            """,
    }

    def doc_findings(self) -> list[lintrepo.Finding]:
        return checks.docs(self.snapshot())

    def lines(self) -> list[str]:
        return [f"{finding.check}: {finding.msg}" for finding in self.doc_findings()]

    def test_the_spine_resolves(self):
        """The control: every name in these documents exists."""
        self.assertEqual(self.lines(), [])

    def test_an_alias_is_a_legal_command(self):
        """README cites `lint-test`, which no [tasks.*] is — a row declares it as alias."""
        self.assertIn("alias = \"lint-test\"", self.files[".mise/config.toml"])
        self.assertEqual(self.lines(), [], "an alias must resolve like a task name")

    def test_a_renamed_task_is_reported_with_the_document_that_cites_it(self):
        self.patch(".mise/config.toml", "[tasks.render]", "[tasks.render-one]")
        lines = self.lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("CLAUDE.md", lines[0])
        self.assertIn("mise run render", lines[0])

    def test_a_script_that_is_not_tracked_is_reported(self):
        self.patch(
            "CLAUDE.md",
            "uv run scripts/buildroots.py apps/qui",
            "uv run scripts/buildroots.py apps/qui\nbash scripts/gone.sh",
        )
        lines = self.lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("scripts/gone.sh", lines[0])

    def test_a_chdir_target_that_is_not_a_directory_is_reported(self):
        self.patch("CLAUDE.md", "-chdir=terraform", "-chdir=terraform/nope")
        lines = self.lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("-chdir=terraform/nope", lines[0])

    def test_prose_outside_a_fenced_block_is_not_judged(self):
        """Illustrative commands live in sentences on purpose; only blocks are judged."""
        self.patch(
            "CLAUDE.md",
            "that is a sentence, not a command.",
            "that is a sentence, not a command — `mise run gone` is an example.",
        )
        self.assertEqual(self.lines(), [])

    def test_a_task_table_the_commit_does_not_have_is_reported_per_document(self):
        """Both documents cite a task, so both say they cannot be judged — one line each,
        naming the document, because "cannot look" is a per-document answer."""
        self.untrack(".mise/config.toml")
        lines = self.lines()
        self.assertEqual(len(lines), 2, lines)
        self.assertTrue(all("cannot be judged" in line for line in lines), lines)
        self.assertEqual([line.split(":")[1].strip() for line in lines], ["CLAUDE.md", "README.md"])


class GitScopeTest(unittest.TestCase):
    """The scope against REAL git: staging, ignore rules, and the real repository.

    The cases above hand `snapshot()` a `tracked` set; these let git produce it, in a
    throwaway copy of this checkout's commit (`checkout()`), so what is asserted is
    the behaviour the gate has rather than a simulation of it. Each case that MUTATES
    a tree gets its own copy, made on first use (`root`) — a test that mutates a
    shared tree is order-dependent, and one that mutates THIS checkout leaves debris
    behind when it is interrupted. `.gitignore` is copied along, so the ignore rules
    under test are the repository's own.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.template = pathlib.Path(cls.tmp.name) / "template"
        cls.template.mkdir()
        checkout(cls.template)
        # Two baselines, computed once: this checkout as the developer has it, and a
        # clean checkout of the same commit (what CI has). Every case below that
        # mutates a tree mutates one copied from the second and diffs against it.
        cls.clean = lint.run(cls.template)
        cls.real = lint.run(REPO)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def setUp(self) -> None:
        self._root: pathlib.Path | None = None

    @property
    def root(self) -> pathlib.Path:
        """This case's own copy of the template, made the FIRST time it is asked for.

        A copy, not the template itself: a case stages into it (`git add`) and drops
        manifests into it, and the template has to stay the pristine tree every other
        case — and `cls.clean` — is a verdict about (see the class docstring).

        LAZY because three of these cases judge something else and never touch a copy
        (#531): the git-environment case builds its own decoy repository, the parity
        case compares two verdicts `setUpClass` already took, and the render-list case
        reads `self.template`. Copying the tracked tree for them cost 93ms each — the
        price of 780 worktree files and 665 loose objects — to produce a tree nothing
        opened. Making it four copies instead of eight changes no assertion and keeps
        every mutating case on a tree of its own.
        """
        if self._root is None:
            self._root = pathlib.Path(self.tmp.name) / self._testMethodName
            shutil.copytree(self.template, self._root, symlinks=True)
        return self._root

    def copy_verdict(self) -> tuple[str, int]:
        """The report and exit code this case's copy now produces, debris and all."""
        return lint.run(self.root)

    def test_a_fixture_git_never_writes_to_a_callers_git_dir(self):
        """The suite must survive the pre-push hook's git environment (the bug this pins).

        `git push` runs lefthook's pre-push, git EXPORTS `GIT_DIR`/`GIT_WORK_TREE`/
        `GIT_INDEX_FILE` to it, and validate.sh then runs this suite inside that
        environment. Before the fix, every `git -C <fixture> add` honoured the
        inherited `GIT_DIR` over its own `-C`: the fixtures staged into the REAL
        index (hundreds of stray entries), the suite reddened from
        `GitScopeTest.setUpClass` onward, and the push was refused — a
        developer's checkout corrupted by running the tests. The cure (every git
        call goes through `hermetic_git_env`) is pinned HERE, at the failure it
        exists for: decoy variables are set exactly as a hook would set them,
        `checkout()` — the path every case's fixture actually takes — runs inside
        them, and the write lands in the FIXTURE's own index, not the decoy's,
        which stays empty. Red before the fix (the decoy index grew the file and
        the fixture's stayed empty), green after.
        """
        with tempfile.TemporaryDirectory() as decoy_tmp, tempfile.TemporaryDirectory() as tree_tmp:
            decoy = pathlib.Path(decoy_tmp)
            tree = pathlib.Path(tree_tmp)
            # A decoy repository, as a hook's GIT_DIR would point at one. Created
            # hermetically too: under the very environment this case reproduces,
            # a bare `git init` would honour the OUTER GIT_DIR and create nothing.
            subprocess.run(
                ["git", "init", "-q", str(decoy)],
                check=True,
                capture_output=True,
                env=hermetic_git_env(),
            )
            probe = tree / "apps" / "probe" / "namespace.yaml"
            probe.parent.mkdir(parents=True)
            probe.write_text("apiVersion: v1\nkind: Namespace\nmetadata:\n  name: probe\n")
            with unittest.mock.patch.dict(
                os.environ,
                {
                    "GIT_DIR": str(decoy / ".git"),
                    "GIT_WORK_TREE": str(decoy),
                    "GIT_INDEX_FILE": str(decoy / ".git" / "index"),
                },
            ):
                # checkout() is the suite's real fixture path (setUpClass builds
                # every case's template through it): it inits AND stages.
                checkout(tree)
            # The FIXTURE's index holds the probe; the decoy's stays empty.
            # checkout() copies the whole tracked tree, so membership, not equality.
            self.assertIn("apps/probe/namespace.yaml\n", git(tree, "ls-files") + "\n")
            self.assertEqual(git(decoy, "ls-files"), "", "decoy index stayed empty")

    def test_the_real_tree_and_a_clean_checkout_of_it_agree(self):
        """CI parity without mutating anything.

        `REPO` is whatever the developer has (it may carry debris); the copy is a
        clean checkout of the same commit. Both are green, and that is a statement
        about the commit — exactly the promise validate.sh, the pre-push hook and the
        Validate workflow make when they say one pass means the other.
        """
        self.assertEqual(self.real, self.clean)
        self.assertEqual(self.clean[1], 0)

    def test_a_scratch_manifest_leaves_the_verdict_of_the_staged_set_alone(self):
        """CI parity, by mutation: the ticket's core probe, on a real checkout.

        A checkout of what was committed is what CI has. Here that checkout is
        MUTATED the way a developer mutates one — a copy of a manifest dropped into
        an app dir and never `git add`ed — and the verdict has to be identical,
        because the staged set is. Before #330 it was not: the reader walked the
        tree, so this file produced `[storage]` locally and nothing in CI, the
        disagreement this ticket removed. The second half shows the case is not
        vacuous: `git add` and the same bytes move the verdict.

        THIS IS ALSO THE PROOF OF WHAT THE GATE READS (C1). `checkout()` creates
        an index and no commit object, and nothing below makes one — so the second
        half moves the verdict on `git add` ALONE, before any commit exists. That
        is the index, which is what #330's "invisible until `git add`" described,
        and the wording in lintrepo.py ("WHAT GIT IS TRACKING") is what this pins.
        Asserted rather than inferred: the copy has no HEAD, and still judges.
        """
        rel = "apps/jellyfin/scratch-copy.yaml"
        write(self.root, rel, SCRATCH_MANIFEST)
        self.assertEqual(self.copy_verdict(), self.clean, "an untracked manifest changed the verdict")

        git(self.root, "add", "-A")
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.root, "rev-parse", "--verify", "HEAD")  # no commit exists here
        mutated = self.copy_verdict()
        self.assertNotEqual(mutated, self.clean, "a STAGED manifest must change the verdict")
        self.assertIn(f"{rel}: spec.storageClassName", mutated[0])

    def test_a_manifest_under_an_ignored_path_never_reaches_the_gate(self):
        """`.gitignore` is the scope, and it is honoured because the index is.

        `.kubeconform-cache/` is ignored anywhere (validate.sh writes it), so a
        manifest-shaped file left under it inside an app dir is debris — and the
        tree-walking reader #330 removed judged it as if Flux could apply it. Three
        assertions, so a future change cannot satisfy one by accident: git says the
        path is ignored, the index does not gain it, and the verdict does not move.
        The third is the whole difference — before #330 this debris WAS a finding.
        """
        rel = "apps/jellyfin/.kubeconform-cache/probe.yaml"
        write(self.root, rel, SCRATCH_MANIFEST)
        self.assertIn(rel, git(self.root, "check-ignore", "--no-index", rel), "fixture is not ignored")
        git(self.root, "add", "-A")
        self.assertNotIn(rel, git(self.root, "ls-files"), "an ignored path reached the index")
        self.assertEqual(self.copy_verdict(), self.clean, "an ignored manifest reached the gate")

    def test_a_scratch_manifest_in_THIS_tree_does_not_move_its_verdict(self):
        """The same mutation on the real worktree — the ticket's "both modes".

        The case above proves it on a copy; this one does it where a developer
        actually stands, and cleans up after itself. It is also the cheapest proof
        that the leftover is harmless if the cleanup is ever missed: an untracked
        file is invisible to the gate by construction, so a dropped probe cannot turn
        this repository red.
        """
        rel = "apps/jellyfin/scope-probe.yaml"
        path = write(REPO, rel, SCRATCH_MANIFEST)
        self.addCleanup(path.unlink, missing_ok=True)
        self.assertNotIn(rel, lintrepo.git_ls_files(REPO), "the probe must stay untracked")
        self.assertEqual(lint.run(REPO), self.real, "an untracked manifest changed the real verdict")

    def test_a_path_with_a_space_survives_the_commit_reader(self):
        """`git ls-files -z`: a name with a space is one path, not two.

        The file set is now the index itself, so a path the reader mangles is a path
        no check ever sees — silently, and in the direction that reads as a pass. git
        quotes and escapes such names in its default output, and `stdout.split()`
        turns one of them into two plausible-looking paths; `-z` is the form that
        cannot.
        """
        rel = "apps/jellyfin/scratch copy.yaml"
        write(self.root, rel, SCRATCH_MANIFEST)
        git(self.root, "add", "-A")
        self.assertIn(rel, lintrepo.git_ls_files(self.root))
        self.assertIn(f"{rel}: spec.storageClassName", self.copy_verdict()[0])

    def test_an_untracked_stray_cannot_move_the_verdict(self):
        """A5: debris is invisible to the gate, because the gate judges the index.

        `touch apps/jellyfin/leftover.yaml` used to leave the gate GREEN (the index does
        not have it) and the suite RED, because the parity comparison ran over the live
        worktree and the pre-#330 reader walked the tree. The pre-change reader is gone,
        so what is left to pin is the property it violated: an untracked stray cannot
        move a verdict, and a clean copy of the index reads identically either way.
        """
        rel = "apps/jellyfin/leftover.yaml"
        write(self.root, rel, SCRATCH_MANIFEST)
        self.assertEqual(lint.run(self.root), self.clean, "an untracked manifest changed the verdict")
        self.assertEqual(verdict(self.template), [])

    def test_render_list_matches_checks_root_discovery(self):
        """`buildroots.py --list` and `checks.roots` share one git-index discovery model."""
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "buildroots.py"), "--list", str(self.template)],
            capture_output=True,
            text=True,
            check=True,
            env=hermetic_git_env(),
        )
        listed_roots = set(proc.stdout.splitlines())
        snap = lintrepo.snapshot(self.template)
        inv = buildroots.classify_snapshot(snap)
        self.assertEqual(listed_roots, set(inv.renderable_roots))
        self.assertEqual(
            set(inv.renderable_plain_roots),
            {listing.path for listing in inv.plain_roots if listing.files},
        )


class CliContractTest(unittest.TestCase):
    """The entry point at the seam validate.sh uses: exit code and streams."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        for rel, body in SPINE.items():
            write(self.root, rel, body)
        modules = self.root / "scripts"
        modules.mkdir(parents=True, exist_ok=True)
        # The lint's own modules, DISCOVERED rather than listed: the CLI, the reader, the
        # judgements, the HCL text reader, the Gate Class table and the models the checks read
        # through. A hand-kept list drifted — a module added to `scripts/` and not to the list
        # made the CLI fail to import it, which reads as a lint bug rather than as a stale
        # fixture — so the fixture copies what `scripts/` holds. `scripts/checks/` is the one
        # directory, and copied below.
        for module in sorted(SCRIPTS.glob("*.py")):
            (modules / module.name).write_text(module.read_text(encoding="utf-8"), encoding="utf-8")
        shutil.copytree(SCRIPTS / "checks", modules / "checks")
        # A fixture that wants a VERDICT must be a git repository: the reader judges
        # the COMMIT (#330), and a repo-less tree is exit 2 by design.
        subprocess.run(
            ["git", "init", "-q", str(self.root)],
            check=True,
            capture_output=True,
            env=hermetic_git_env(),
        )
        self.commit()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def commit(self) -> None:
        """Stage everything on disk — the fixture's commit is its working tree."""
        subprocess.run(
            ["git", "-C", str(self.root), "add", "-A"],
            check=True,
            capture_output=True,
            env=hermetic_git_env(),
        )

    def lint(self) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["uv", "run", "--quiet", "--locked", str(self.root / "scripts" / "lint.py")],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_the_fixture_tree_judged_by_the_cli_is_green(self):
        """The spine, through the real entry point — the same verdict as the checks."""
        result = self.lint()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            result.stdout.strip(),
            "CONSISTENCY LINT: OK (4 apps, 0 substrate rows, 1 databases)",
        )
        self.assertEqual(result.stderr, "")

    def test_a_tree_missing_a_file_a_check_reads_is_exit_two(self):
        # A check told to read a file that is not there has not judged anything, so
        # the verdict is 2 ("could not look"), not a finding — the same answer the
        # pre-refactor lint gave. It is why the fixtures that want a VERDICT carry
        # the spine: absence is not a violation, it is missing input.
        #
        # Deleted from BOTH the tree and the commit (`rm` + `git add -A`): a file the
        # commit still has and the disk does not is the incomplete-checkout case below.
        (self.root / "terraform/variables.tf").unlink()
        self.commit()
        result = self.lint()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        # The LEADING path is root-relative; the OSError's own text carries the
        # absolute path it tried, which is the OS's wording and not ours.
        self.assertTrue(
            result.stderr.startswith("LINT ERROR: cannot read/parse terraform/variables.tf: "),
            result.stderr,
        )

    def test_cannot_run_is_exit_two_with_a_relative_path(self):
        write(self.root, "apps/spine/broken.yaml", "kind: [oops\n")
        self.commit()
        result = self.lint()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr.startswith("LINT ERROR: cannot read/parse apps/spine/broken.yaml: "))
        self.assertNotIn(self.tmp.name, result.stderr)

    def test_the_commit_decides_the_exit_code_in_both_directions(self):
        """The scope at the seam the gate is actually called through (#330).

        Same bytes, same tree, one `git add` between them: a scratch copy is exit 0
        and the committed copy is exit 1. This is the acceptance criterion at the CLI
        seam rather than at the snapshot seam — the exit code is what validate.sh,
        the pre-push hook and the workflow all read.
        """
        rel = "apps/spine/scratch.yaml"
        write(self.root, rel, SCRATCH_MANIFEST)
        uncommitted = self.lint()
        self.assertEqual(uncommitted.returncode, 0, uncommitted.stdout + uncommitted.stderr)
        self.assertEqual(uncommitted.stdout.strip(), "CONSISTENCY LINT: OK (4 apps, 0 substrate rows, 1 databases)")

        self.commit()
        committed = self.lint()
        self.assertEqual(committed.returncode, 1, committed.stdout + committed.stderr)
        self.assertTrue(committed.stdout.startswith("CONSISTENCY LINT: 1 violation(s)\n"), committed.stdout)
        self.assertTrue(committed.stdout.splitlines()[1].startswith(f"  [storage] {rel}: "), committed.stdout)


class GoldenTest(unittest.TestCase):
    """The assembled pipeline, on the tree that matters."""

    def test_the_real_repository_still_reports_exactly_the_golden_line(self):
        result = subprocess.run(
            ["uv", "run", "--quiet", "--locked", str(SCRIPTS / "lint.py")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            result.stdout.strip() + "\n",
            GOLDEN.read_text(encoding="utf-8"),
            "the OK line changed. If this is an intended app / database addition, update "
            f"{GOLDEN.relative_to(REPO)} in the same commit",
        )
        self.assertEqual(result.stderr, "")

    def test_jobs_selection_honours_env_and_mise_fallback(self):
        with unittest.mock.patch.dict(os.environ, {"JOBS": "3", "MISE_TASK_NAME": "validate:test-lint"}, clear=False):
            self.assertEqual(_default_jobs(), 3)
        with unittest.mock.patch.dict(os.environ, {"MISE_TASK_NAME": "validate:test-lint"}, clear=False):
            env = dict(os.environ)
            env.pop("JOBS", None)
            with unittest.mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(_default_jobs(), 4)
        with unittest.mock.patch.dict(os.environ, {"JOBS": "bogus"}, clear=True):
            self.assertEqual(_default_jobs(), 1)


# ---------------------------------------------------------------------------
# SHARDS (`--shard I/N`)
# ---------------------------------------------------------------------------
# 157 cases in one process measured 14.4s (2026-12-06) — the largest single stage of the validation
# pass, and the one stage that could not join the `$JOBS`-wide run because a suite is one process.
# Splitting it is a harness change, not a test change: the cases are untouched, and a case that
# passes alone still passes in a shard.
def _grouped(suite: unittest.TestSuite) -> list[list[unittest.TestCase]]:
    """The suite's cases, grouped by CLASS — one bucket per `TestCase` class.

    The grouping is the point: `setUpClass` is paid once per process, so a shard that took half of
    a class would pay it a second time. Whole classes per shard keeps that cost at one.
    """
    groups: list[list[unittest.TestCase]] = []
    for child in suite:
        groups.append(list(child) if isinstance(child, unittest.TestSuite) else [child])
    return groups


def shard(suite: unittest.TestSuite, index: int, count: int) -> unittest.TestSuite:
    """One shard's worth of the suite: whole classes, greedy-balanced by case count.

    Longest class first, emptiest shard next. Round-robin by CASE would have been shorter and
    worse — the expensive `setUpClass` below lints the template AND the real tree once (2.4s), and
    interleaving spreads every class across every shard, so each shard would pay it.
    """
    if count <= 1:
        return unittest.TestSuite(list(suite))
    load = [0] * count
    buckets: list[list[unittest.TestCase]] = [[] for _ in range(count)]
    for group in sorted(_grouped(suite), key=len, reverse=True):
        lightest = load.index(min(load))
        buckets[lightest].extend(group)
        load[lightest] += len(group)
    return unittest.TestSuite(buckets[index])


def _default_jobs() -> int:
    fallback = 4 if os.environ.get("MISE_TASK_NAME") == "validate:test-lint" else 1
    return reporead.parse_jobs(os.environ.get("JOBS"), default=fallback)


def _run_shards(jobs: int) -> int:
    rc = 0

    def run_one(idx: int) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, __file__, "--shard", f"{idx}/{jobs}"],
            capture_output=True,
            text=True,
            check=False,
        )

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for done in pool.map(run_one, range(jobs)):
            if done.stdout:
                sys.stdout.write(done.stdout)
            if done.stderr:
                sys.stderr.write(done.stderr)
            if done.returncode != 0:
                rc = 1
    return rc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="test_lint", description="The lint's contract suite, optionally one shard of it."
    )
    parser.add_argument(
        "--shard",
        default=None,
        metavar="I/N",
        help="run only shard I of N (0-based); whole TestCase classes, greedily balanced",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=None,
        metavar="N",
        help="run N shards in parallel (defaults to $JOBS, or 4 under validate:test-lint)",
    )
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args, rest = parser.parse_known_args(raw_argv)

    if args.shard is None and not rest:
        jobs = args.jobs if (args.jobs is not None and args.jobs >= 1) else _default_jobs()
        if jobs > 1:
            whole = unittest.TestLoader().loadTestsFromModule(sys.modules[__name__])
            count = min(jobs, max(1, len(_grouped(whole))))
            if count > 1:
                return _run_shards(count)

    if rest and args.shard is None:
        unittest.main(argv=[sys.argv[0], *rest])
        return 0

    shard_spec = "0/1" if args.shard is None else args.shard
    try:
        index, count = (int(part) for part in shard_spec.split("/"))
    except ValueError:
        index, count = -1, 0
    if count < 1 or not 0 <= index < count:
        print(f"test_lint: --shard {shard_spec!r} is not I/N with 0 <= I < N", file=sys.stderr)
        return 2

    whole = unittest.TestLoader().loadTestsFromModule(sys.modules[__name__])
    suite = shard(whole, index, count)
    ran = suite.countTestCases()
    if count > 1:
        print(f"test_lint: shard {index}/{count} — {ran} of {whole.countTestCases()} case(s)", file=sys.stderr)
        if ran == 0:
            # The same rule the stage list states for a selector that stopped matching: a shard
            # that judged nothing is a broken pass, never a green one.
            print(f"test_lint: shard {index}/{count} selected no case — the split is broken", file=sys.stderr)
            return 1
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    if count > 1:
        print(
            f"test_lint: shard {index}/{count} {'OK' if result.wasSuccessful() else 'FAILED'} ({ran} case(s))",
            file=sys.stderr,
        )
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
