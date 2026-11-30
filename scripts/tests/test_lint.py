#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The lint's whole contract: the reader, every numbered check, the CLI, the real tree.

THREE SEAMS, all of them the ones a caller crosses:

  `lintrepo.snapshot()`  the reader — the only module that touches disk or git.
                         Its contract is pinned first: parsed documents, raw text,
                         the tracked set, and the three verdicts a read produces.
  `checks.ORDER`         the checks — one `Check(name, number, fn)` record each
                         (#410) — and the cases that judge them: each case copies
                         a small spine into a temporary directory, overlays the one
                         file its check is about, and asserts the EXACT list of
                         finding labels: the check fires, and none of the others
                         fire on the damage.
                         That property is the whole reason the suite exists — a
                         check that also fires on a neighbour's fixture would fail
                         its own case.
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
set the same way git does — as the `tracked` set handed to `snapshot()`. A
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
`SnapshotContractTest` (the patterns and the one file source),
`ScopeMatcherTest` (the matchers against a real glob) and `GitScopeTest` (real
git — staging, ignore rules, the real tree). `GitScopeTest` works on throwaway
copies of this checkout's commit (`checkout()`); the one case that mutates the real
worktree writes a single untracked file and removes it with `addCleanup`, because
that is the arrangement the ticket is about on the tree where it matters.

WHY THE SPINE MIRRORS THE REAL REPO. It carries the App Registry's two
steps and an edge patch, an Authelia policy table that agrees with the rows, one
egress node with its policy, the Cloudflare root's own `locals`/`variables` HCL
reduced to its two owners (#333), and the frozen record's files — i.e. every shape
a check reads, and nothing else. Extend it when a check starts reading a new kind
of file; that friction is the point.

ONE CASE PER CHECK, PLUS THREE CLASSES WITH A SUBJECT OF THEIR OWN (#331/#332/#333).
A check whose cases need more than "edit one thing, expect one label" gets its own
class, and each one opens with the anchors it edits — the exact strings, whose
indentation is part of the match — so a case never greps for a fragment:

  `RowSchemaTest`      check 1b judges TWO files against their own templates, so a
                       case edits a row and asserts the finding came from 1b; the
                       class also pins the structure that makes it one schema and
                       not two (one `ROW_FIELDS`, two rosters).
  `RegistrationGraphTest`  check 4d judges the MERGE of both registries, one case per
                       loop SHAPE, each asserting the exact PATH named.
  `CloudflareEdgeTest` check 18 compares two sets Terraform derives with the rows and
                       routes, so a case edits `locals.tf` or a row and asserts the
                       exact list of labels.

Both ResourceSets' templates are in the spine — including the `dig` defaults and the
`extraNsLabels` range — and so is the Cloudflare root's `locals.tf`/`variables.tf`,
in the same `SPINE` dict: ONE spine, extended by each ticket, never a second one. A
template edit that changes the row interface fails in `RowSchemaTest` before the real
tree notices, and a spine edit that breaks a set comparison fails in
`CloudflareEdgeTest` the same way.

The one case that does NOT use a fixture tree is the golden: it runs
`scripts/lint.py` over this checkout and compares stdout with
`fixtures/lint/main.stdout`. Registering an app changes that line, on purpose —
update it in the same commit (the add-app skill says so).

Usage: uv run --script scripts/tests/test_lint.py   (also in validate.sh)
"""

import ast
import inspect
import io
import os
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

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
REPO = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

import cfmodel  # noqa: E402
import checks  # noqa: E402
import gateclass  # noqa: E402
import lint  # noqa: E402
import lintrepo  # noqa: E402
import yamlshape  # noqa: E402

GOLDEN = HERE / "fixtures" / "lint" / "main.stdout"

# The frozen record's paths, read from the check's own data rather than restated:
# a case that adds or removes one of them is about check 16, and the spine has to
# hold the rest.
SUPERPOWERS_FILES = sorted(checks.SUPERPOWERS_FROZEN)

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
              edge: native
              deps:
                - name: edge
            - name: spine
              path: apps/spine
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
        """,
    "infrastructure/flux-webhook/httproute.yaml": """\
        apiVersion: gateway.networking.k8s.io/v1
        kind: HTTPRoute
        metadata:
          name: flux-webhook
        spec:
          hostnames: ["flux-webhook.example.com"]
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
          hostnames: ["spine.example.com"]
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
          hostnames: ["authelia.example.com"]
          rules:
            - backendRefs:
                - name: authelia
                  port: 9091
        """,
    "apps/authelia/configmap.yaml": """\
        apiVersion: v1
        kind: ConfigMap
        metadata:
          name: authelia-config
          namespace: authelia
        data:
          configuration.yml: |
            access_control:
              default_policy: deny
              rules:
                - domain:
                    - 'authelia.example.com'
                    - 'flux-webhook.example.com'
                    - 'spine.example.com'
                  policy: 'bypass'
                - domain_regex: '^.*\\.raenzo\\.com$'
                  policy: 'one_factor'
        """,
    # ---- the edge: the two policies check 4b/4c assert -------------------
    "infrastructure/edge/securitypolicy.yaml": """\
        apiVersion: gateway.envoyproxy.io/v1alpha1
        kind: SecurityPolicy
        metadata:
          name: edge
          namespace: networking
        spec:
          targetRefs:
            - kind: Gateway
              name: edge
          extAuth:
            failOpen: false
            http:
              path: /api/authz/ext-authz/
              backendRefs:
                - name: authelia
                  port: 9091
              headersToBackend: ["remote-user", "remote-groups", "remote-email", "remote-name"]
            headersToExtAuth: ["cookie", "authorization", "x-forwarded-for", "x-forwarded-proto"]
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
            home-ops.example.com/vip-ownership: |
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
    # ---- the Cloudflare derivation: check 18 READS this, never runs it --
    # ONE fixture for both tickets that need it: #331's row schema records that `edge`
    # is read OUTSIDE its ResourceSet's template and cites this path (a fixture without
    # it makes that citation unassertable), and #333 compares the sets this block
    # derives with the rows and routes. The full derivation, because the comparison is
    # what makes the citation true — a stub would satisfy #331 alone and describe
    # nothing.
    "terraform/cloudflare/locals.tf": """\
        locals {
          repo = "${path.module}/../.."

          app_rows   = { for r in yamldecode(file("${local.repo}/clusters/home/app-registry.yaml")).spec.inputs : r.name => r }
          infra_rows = { for r in yamldecode(file("${local.repo}/clusters/home/infra-pivot.yaml")).spec.inputs : r.name => r }

          app_hosts = {
            for f in fileset("${local.repo}/apps", "*/httproute.yaml") :
            dirname(f) => try(yamldecode(file("${local.repo}/apps/${f}")).spec.hostnames, [])
          }
          infra_hosts = {
            for f in fileset("${local.repo}/infrastructure", "*/httproute.yaml") :
            dirname(f) => try(yamldecode(file("${local.repo}/infrastructure/${f}")).spec.hostnames, [])
          }

          gate_class = merge(
            { for name, row in local.app_rows : name => try(row.edge, "") },
            { for name, row in local.infra_rows : name => try(row.edge, "") },
          )

          all_route_hosts = merge(local.app_hosts, local.infra_hosts)

          bypass_hosts = toset(flatten([
            for owner, hosts in local.all_route_hosts : hosts
            if contains(["native", "machine"], lookup(local.gate_class, owner, ""))
          ]))

          extra_gated_hosts  = toset(["router-ssh.${var.zone_name}"])
          extra_bypass_hosts = toset(["router-ssh.${var.zone_name}"])

          bypass_host_list = sort(tolist(setunion(local.bypass_hosts, local.extra_bypass_hosts)))

          enroll_page = "enroll.${var.zone_name}"

          enroll_rows = { for name, row in local.app_rows : name => try(row.enroll, false) }

          enrolled_hosts = toset(flatten([
            for owner, hosts in local.all_route_hosts : hosts
            if lookup(local.enroll_rows, owner, false)
          ]))

          enrolled_host_list = sort(tolist(local.enrolled_hosts))

          gated_hosts = setunion(
            toset(flatten([
              for owner, hosts in local.all_route_hosts : hosts
              if !contains(["native", "machine"], lookup(local.gate_class, owner, ""))
            ])),
            local.extra_gated_hosts,
          )
        }
        """,
    "terraform/cloudflare/variables.tf": """\
        variable "zone_name" {
          description = "Public domain served through the tunnel."
          type        = string
          default     = "example.com"
        }
        """,
    "terraform/cloudflare/enroll.tf": r"""\
        resource "cloudflare_ruleset" "zone_redirect" {
          zone_id = var.zone_id
          name    = "default"
          kind    = "zone"
          phase   = "http_request_dynamic_redirect"
          rules = concat(
            [
              {
                ref        = "list-canary"
                action     = "redirect"
                enabled    = true
                expression = "(http.host eq \"list-probe.${var.zone_name}\" and not ip.src in $my_vps)"
                action_parameters = {
                  from_value = {
                    status_code = 302
                    target_url  = { expression = "concat(\"https://${local.enroll_page}/?canary=\", http.host)" }
                  }
                }
              },
              {
                ref        = "b715e81d17864490ad906e9843c6d98d"
                action     = "redirect"
                enabled    = true
                expression = "(http.request.full_uri wildcard r\"https://example.com/*\")"
                action_parameters = {
                  from_value = {
                    status_code = 301
                    target_url = {
                      expression = "wildcard_replace(http.request.full_uri, r\"https://example.com/*\", r\"https://www.example.com/$${1}\" )"
                    }
                    preserve_query_string = true
                  }
                }
              },
            ],
            length(local.enrolled_host_list) == 0 ? [] : [
              {
                ref        = "enroll-gate"
                action     = "redirect"
                enabled    = true
                expression = "(http.host in {${join(" ", [for h in local.enrolled_host_list : format("%q", h)])}} and not ip.src in $my_vps)"
                action_parameters = {
                  from_value = {
                    status_code = 302
                    target_url  = { expression = "concat(\"https://${local.enroll_page}/?next=\", http.host)" }
                    preserve_query_string = false
                  }
                }
              },
            ],
          )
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
    "infrastructure/database/cnpg-cluster/cluster.yaml": """\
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
for _rel in SUPERPOWERS_FILES:
    if _rel.endswith("README.md"):
        SPINE[_rel] = (
            "**RETIRED** — frozen history. Nothing new is written here; "
            "see [ADR-0028](../adr/0028-superpowers-retired.md).\n"
        )
    else:
        SPINE[_rel] = "frozen\n"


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
        env=_hermetic_git_env(),
    )
    git(dest, "add", "-A")


def _hermetic_git_env() -> dict[str, str]:
    """This process's environment minus git's repo-override variables.

    `PATH` and friends must survive (git resolves through them); only the
    variables that make `-C` a lie are dropped. A heritable `GIT_DIR` is the one
    that bites — `GIT_WORK_TREE`/`GIT_INDEX_FILE` ride along with it whenever git
    exports the set to a hook.
    """
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git(root: pathlib.Path, *args: str) -> str:
    """Run one git command in `root` and return its stdout.

    HERMETIC BY STRIPPING: `GIT_DIR` and friends are dropped from the child's
    environment before `-C` is allowed to mean anything. This is not paranoia —
    it is the exact bug this suite had: git EXPORTS its repo variables to hooks,
    so a `git push` runs `scripts/validate.sh` with `GIT_DIR` pointing at the
    real checkout, and every `git -C <fixture> add` below then honoured the
    inherited `GIT_DIR` over its own `-C`, staging fixture files into the REAL
    index (hundreds of stray entries, observed: `apps/broken/namespace.yaml` and
    every other fixture path) and reddening the suite from inside the pre-push
    hook — the developer's checkout corrupted by running the tests. A suite that
    runs under the pre-push hook cannot trust its caller's git environment, so
    it inherits none of it: `checkout()`, `FixtureTree`'s init and `commit()`,
    and `git()` all go through this one env, and
    `test_a_fixture_git_never_writes_to_a_callers_git_dir` pins it with decoy
    variables set exactly as a hook sets them.
    """
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
        env=_hermetic_git_env(),
    ).stdout


def pre_change_snapshot(root: pathlib.Path) -> lintrepo.Snapshot:
    """A FROZEN COPY of the reader's body before #330, kept only to diff against.

    The old reader built its file set by walking `MANIFEST_ROOTS` (ignore rules
    unread) and took `tracked` from `git ls-files` for check 16 alone. That is the
    second reader this ticket removes, so it cannot be imported any more — but it is
    the oracle the parity criterion is stated against, and an oracle that has been
    edited is not one. Nothing in the lint calls this; only the scope cases do.
    """
    root = pathlib.Path(root).resolve()
    docs: dict[pathlib.Path, list] = {}
    text: dict[pathlib.Path, str] = {}
    shape_findings: list[tuple[pathlib.Path, lintrepo.Finding]] = []
    manifest_paths = sorted(
        {p for r in lintrepo.MANIFEST_ROOTS for p in root.glob(f"{r}/**/*.y*ml") if p.is_file()}
    )
    for path in manifest_paths:
        text[path] = lintrepo._read(root, path)
        docs[path] = lintrepo._parse(root, path)
    for pattern in lintrepo.EXTRA_GLOBS:
        for path in sorted(root.glob(pattern)):
            if path.is_file() and path not in text:
                text[path] = lintrepo._read(root, path)
    for path in manifest_paths:
        first = docs[path][0] if docs[path] else None
        if docs[path] and not isinstance(first, dict):
            shape_findings.append(
                (
                    path,
                    lintrepo.Finding(
                        "shape",
                        f"{path.relative_to(root).as_posix()}: first document is "
                        f"{type(first).__name__}, not a mapping — a manifest must be a "
                        f"YAML mapping",
                    ),
                )
            )
    return lintrepo.Snapshot(
        root=root,
        docs=docs,
        text=text,
        tracked=lintrepo.git_ls_files(root),
        apps=tuple(sorted(p.name for p in root.glob("apps/*") if p.is_dir())),
        files=frozenset(p for r in lintrepo.MANIFEST_ROOTS for p in (root / r).rglob("*") if p.is_file()),
        dirs=frozenset(p for r in lintrepo.MANIFEST_ROOTS for p in (root / r).rglob("*") if p.is_dir()),
        shape_findings=tuple(shape_findings),
    )


def verdict(root: pathlib.Path) -> list[str]:
    """The finding lines `scripts/lint.py` reports for one root.

    `lint.run()` itself — not a re-implementation — with the header dropped so the
    green case is `[]` and the red one is the findings. In-process rather than
    through `uv run`: the parity cases run it over three roots, and a subprocess
    each would be the same work three times.
    """
    return lint.run(root)[0].splitlines()[1:]


def snap_shaped(fn) -> bool:
    """A check's SHAPE: exactly one parameter, `snap`, and findings back.

    The shape is what tells a check from the readers that also take a snapshot
    (`rows`, `route_hosts`, `pivot_rows`) and return other things — by the
    annotation rather than by a list here that would drift. The module qualifier is
    dropped because a case's own probe writes `list[lintrepo.Finding]` where
    `scripts/checks.py` writes `list[Finding]`; the element type is what is being read.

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
RETIRED_NUMBERS = {"15"}


# The two SHAPE IDIOMS #416 left in the readers, as CODE rather than as prose: `x or {}`
# falls back only when `x` is FALSY, so a truthy non-mapping (`spec: 7`, `metadata: [1]`, a
# rule written as a string) reaches `.get` on an int and raises out of the pre-push gate;
# and `if not isinstance(x, ...): continue` drops a value the walk cannot use.
#
# The scan below blanks STRING and COMMENT tokens first, because the modules quote both
# idioms in their own explanations of what they stopped doing — a scan that counted those
# would demand a comment on a comment.
OR_EMPTY_GET = re.compile(r"\bor \{\}\)\.get\(")

# The modules the LINT GATE runs that read PARSED YAML DOCUMENTS: `checks.py` reads the
# repository's manifests, `autheliamodel.py` reads the Authelia ConfigMap's payload, and
# `egressmodel.py` reads the Cilium egress policies (`#417` moved check 17's policy walk
# there, so the rule follows the code) — each is a document the same way (a `policy: 7` in
# the Authelia payload and a `spec: 7` on a policy both reached `.get` on an int).
#
# NOT in the list, each for a reason that is stated rather than implied:
#   * `tfread.py` / `cfmodel.py` read HCL TEXT, where `attrs.ok` is the typed guard and there
#     is no document to read a shape off;
#   * the cluster-side audits (`ns-audit.py`, `pv-audit.py`, `pvc-audit.py`, `va-audit.py`,
#     `spegel-verify.py`, `image-audit.py`) read OBJECTS A CLUSTER RETURNED, not committed
#     documents: their input is runtime state that their own contract suite
#     (`validate:test-audits`) pins, and #416's sweep was scoped to the gate this module is.
CHECK_MODULES = tuple(
    f"checks/{path.name}" for path in sorted((SCRIPTS / "checks").glob("*.py"))
)
DOCUMENT_READERS = (*CHECK_MODULES, "autheliamodel.py", "egressmodel.py", "yamlshape.py")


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
    whose document it is. And only `checks.py` is scanned, for the reason stated on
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
    from the records being judged. The frozen `docs/superpowers/` record is scanned
    like any other document — it cites 16, which is a live check, and nothing may edit
    it to make a case pass (#228).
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


def find_lines(snap: lintrepo.Snapshot) -> list[str]:
    """The finding lines a SNAPSHOT yields — `checks.evaluate`'s assembly, over any snapshot."""
    findings, _counts = checks.evaluate(snap)
    return [lintrepo.as_line(f) for f in findings]


class FixtureTree(unittest.TestCase):
    """A fixture file set plus the COMMIT that says what the gate judges (#330).

    Defaults to pure in-memory `Snapshot.from_files` so check suites incur zero disk I/O;
    subclasses testing disk/git integration (`SnapshotContractTest`) set `use_disk = True`.
    """

    spine: dict[str, str] = {}
    use_disk: bool = False

    def setUp(self) -> None:
        self.files: dict[str, str] = {
            rel: textwrap.dedent(body) for rel, body in self.spine.items()
        }
        self.tracked = set(self.spine)
        if self.use_disk:
            self.tmp = tempfile.TemporaryDirectory()
            self.addCleanup(self.tmp.cleanup)
            self.root = pathlib.Path(self.tmp.name)
            for rel, body in self.spine.items():
                write(self.root, rel, body)

    # -- the commit -------------------------------------------------------

    def snapshot(self) -> "lintrepo.Snapshot":
        if self.use_disk:
            return lintrepo.snapshot(self.root, tracked=frozenset(self.tracked))
        return lintrepo.Snapshot.from_files(self.files, tracked=self.tracked)

    def committed(self, *rels: str) -> None:
        """Add paths to the commit without writing them (a tracked-only state)."""
        self.tracked.update(rels)

    def untrack(self, rel: str) -> None:
        """`git rm --cached`: the file stays on disk/in files, the commit loses it."""
        self.tracked.discard(rel)

    def delete(self, rel: str) -> None:
        """A committed deletion: gone from tree AND from the commit."""
        if self.use_disk:
            (self.root / rel).unlink()
        self.files.pop(rel, None)
        self.tracked.discard(rel)

    def lose(self, rel: str) -> None:
        """The incomplete checkout: still in the commit, gone from the tree."""
        if self.use_disk:
            (self.root / rel).unlink()
        self.files.pop(rel, None)

    # -- the tree ---------------------------------------------------------

    def read_fixture(self, rel: str) -> str:
        if self.use_disk:
            return (self.root / rel).read_text(encoding="utf-8")
        return self.files[rel]

    def write(self, rel: str, body: str, commit: bool = True) -> None:
        """Write a fixture file, and commit it unless it is a scratch copy."""
        dedented = textwrap.dedent(body)
        if self.use_disk:
            write(self.root, rel, body)
        self.files[rel] = dedented
        if commit:
            self.tracked.add(rel)

    def patch(self, rel: str, old: str, new: str) -> None:
        """Replace one anchored fragment, indentation written exactly as it appears."""
        body = self.read_fixture(rel)
        self.assertIn(old, body, f"{rel} does not contain the anchor the case patches")
        self.assertIn(rel, self.tracked, f"{rel} is not part of this fixture's commit")
        updated = body.replace(old, new, 1)
        if self.use_disk:
            (self.root / rel).write_text(updated, encoding="utf-8")
        self.files[rel] = updated

    # -- the verdict ------------------------------------------------------

    def findings(self) -> list[lintrepo.Finding]:
        """Every finding `checks.evaluate` yields for this fixture, in report order."""
        findings, _counts = checks.evaluate(self.snapshot())
        return findings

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
# The reader's contract. `snapshot()` is the only thing in the lint that touches
# the environment, so what a check may rely on is pinned here: parsed documents,
# raw text, the tracked set, and the three verdicts a read can produce.
# ---------------------------------------------------------------------------


class SnapshotContractTest(FixtureTree):
    """The reader's contract, judged THE COMMIT against the scope patterns.

    Everything here is a statement about the ONE file source (#330): what the
    snapshot holds is the intersection of the commit with `lintrepo.MANIFEST_SCOPE`
    / `EXTRA_SCOPE`, and the three verdicts a read can produce — a document, an
    empty document, cannot-run.
    """

    use_disk = True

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
        `git add` has run.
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

        `first_doc` used to fall back to `_parse`, which reads whatever the disk
        carries — the second reader the ticket exists to remove. The file is here on
        disk and NOT staged, which is the one arrangement that tells the two apart.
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
        """The incomplete checkout: the commit has it, the disk does not.

        A plain `rm` before `git add`. Not a silent skip and not a finding: there is
        no verdict to give, and exit 2 is the answer that cannot disagree with CI,
        where the file is present.
        """
        self.lose("apps/one/helmrelease.yaml")
        with self.assertRaises(lintrepo.CannotRun) as caught:
            self.snapshot()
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

    def test_from_files_matches_disk_snapshot_contract(self):
        """In-memory `Snapshot.from_files` matches disk `snapshot()` on docs, apps, and shape."""
        self.write("apps/one/httproute.yaml", "- not a mapping\n")
        disk_snap = self.snapshot()
        mem_snap = lintrepo.Snapshot.from_files(
            self.files, tracked=self.tracked, root=self.root
        )
        self.assertEqual(mem_snap.apps, disk_snap.apps)
        self.assertEqual(mem_snap.docs, disk_snap.docs)
        self.assertEqual(mem_snap.shape_findings, disk_snap.shape_findings)
        self.assertEqual(mem_snap.first_doc(self.root / "apps/one/httproute.yaml"), {})
        self.assertEqual(mem_snap.shape_report(), disk_snap.shape_report() if (self.root / "apps/one/httproute.yaml") in disk_snap.touched else [mem_snap.shape_findings[0][1]])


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
            "docs/superpowers/README.md",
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
        # And each record's `fn` is the module attribute of its name — a shadowed local
        # or a copied function would otherwise pass the name comparison above.
        for check in checks.ORDER:
            self.assertIs(check.fn, getattr(checks, check.name))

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

        EVERY module the gate runs that reads a parsed document is scanned — `checks.py` and
        `autheliamodel.py` (`DOCUMENT_READERS`, which names what is outside the sweep and why)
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
        source = (SCRIPTS / "yamlshape.py").read_text(encoding="utf-8")
        imported: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imported.add(node.module.split(".")[0])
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

        The Gate Class contributes the two of its five checks that read a ROW (`edge:`,
        and the hosts a class derives): `[edge]`'s cascade off a misspelled class is the
        one this sequence exists for. `authelia_oidc`, `gate_policy` and
        `retired_route_filters` read no row, so they owe nothing here.
        """
        order = [check.name for check in checks.ORDER]
        for consumer in ("route_class", "gate_bypass", "registration_graph", "cloudflare_sets"):
            self.assertLess(order.index("row_schema"), order.index(consumer), order)


class LintCheckTest(FixtureTree):
    """One case per check (or per subject, where one field has five): the label fires,
    and none of the others fire on the damage.

    Since #411 the Gate Class is five checks with five labels, so its cases are grouped
    by SUBJECT and each states the label its subject emits — `[route]`, `[oidc]`,
    `[edge]`, `[gate]`, `[retired]` — rather than all saying `[edge]`.
    """

    spine = SPINE

    def test_the_spine_alone_is_green(self):
        """The control: every case below is a single edit away from this."""
        self.assertEqual(self.labels(), [])

    def test_report_order_is_the_old_module_scope_order(self):
        """Two findings from different checks: the earlier check's line comes first.

        Pinned because ORDER is not the check numbering (5–9 ran before 4b in the
        old module), and because the whole refactor promises identical output: a
        reordering would change every failing report silently.
        """
        self.patch(
            "apps/authelia/configmap.yaml",
            "            - 'spine.example.com'",
            "            - 'spine.example.com'\n            - 'ghost.example.com'",
        )
        self.patch(
            "apps/spine/httproute.yaml",
            "  hostnames:",
            "  parentRefs:\n    - name: edge\n      namespace: networking\n  hostnames:",
        )
        messages = [f.msg for f in self.findings()]
        self.assertEqual(len(messages), 3, messages)
        # 4b first (both its findings), then 5–9's route rule: the file's order,
        # not the numbering.
        self.assertTrue(messages[0].startswith("authelia bypasses ghost"), messages)
        self.assertTrue(messages[1].startswith("authelia access_control rule #1"), messages)
        self.assertTrue(messages[2].startswith("apps/spine: httproute.yaml hand-writes"), messages)

    # -- 1. registry --------------------------------------------------------

    def test_registry_row_path_must_match_the_directory(self):
        self.patch("clusters/home/app-registry.yaml", "      path: apps/spine", "      path: apps/spin")
        self.assert_only("registry")

    def test_registry_row_pointing_at_no_app_dir(self):
        self.patch(
            "clusters/home/app-registry.yaml",
            "    - name: spine\n      path: apps/spine",
            "    - name: ghost\n      path: apps/ghost",
        )
        # [registry] for the missing row, [registry] for the app with none, and the lost
        # class seen from each side: route_class's [route] (spine has a route, no row)
        # and gate_bypass's [edge] (its bypass rule classifies nothing).
        self.assertEqual(self.labels(), ["edge", "registry", "registry", "route"])

    def test_retired_profile_field(self):
        self.patch(
            "clusters/home/app-registry.yaml",
            "      edge: sso",
            "      edge: sso\n      profile: proxy",
        )
        self.assert_only("profile")

    def test_edge_value_must_be_one_of_the_four(self):
        self.patch("clusters/home/app-registry.yaml", "      edge: sso", "      edge: so")
        # The value finding, plus 4b's "bypass with no classifying row": a value
        # outside the vocabulary classifies nothing.
        self.assertEqual(self.labels(), ["edge", "edge"])

    # -- the ResourceSet document's own shape is 1b's (#416) -----------------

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
        messages = self.messages()
        shapes = [m for m in messages if "`spec` is int" in m]
        self.assertEqual(len(shapes), 1, f"one shape, one sentence: {messages}")
        self.assertTrue(shapes[0].startswith("clusters/home/app-registry.yaml: "), messages)
        self.assertEqual(len([m for m in messages if "is int, not" in m]), 1, messages)
        self.assertEqual([m for m in messages if "spec.steps is missing" in m], [], messages)
        self.assertEqual([m for m in messages if "no HTTPRoute patch" in m], [], messages)

    def test_registry_inputs_that_are_not_a_list_are_named_once(self):
        """`inputs: 7`: the row set is 1b's, and no row is judged out of a number."""
        self.patch("clusters/home/app-registry.yaml", "  inputs:\n", "  inputs: 7\n  unused:\n")
        messages = self.messages()
        shapes = [m for m in messages if "`spec.inputs` is int" in m]
        self.assertEqual(len(shapes), 1, f"one shape, one sentence: {messages}")
        self.assertTrue(shapes[0].startswith("clusters/home/app-registry.yaml: "), messages)
        self.assertEqual(len([m for m in messages if "is int, not" in m]), 1, messages)

    # -- 2. substrate -------------------------------------------------------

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

    # -- 3. DB sets ---------------------------------------------------------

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
            "infrastructure/database/cnpg-cluster/cluster.yaml",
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
        self.assertIn("cluster.yaml", message)
        self.assertNotIn("only-role", message)

    def test_cluster_managed_roles_that_are_not_a_list_are_named(self):
        """`roles: 7` is a list of roles nobody can read, not a Cluster with no roles."""
        self.write(
            "infrastructure/database/cnpg-cluster/cluster.yaml",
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

    # -- 4. pivot -----------------------------------------------------------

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

    # -- the Gate Class, one subject per check (#411) -----------------------
    #
    # ADR-0020's field is judged by FIVE checks, one per subject, and each finding
    # names the subject that fired rather than the field it belongs to: the route's
    # class ([route]), the OIDC digests ([oidc]), the Authelia bypass diff ([edge] —
    # the 4b number and label stay with it, because that is what the ~30 prose sites
    # mean), the SecurityPolicy ([gate]) and the retired per-route filter ([retired]).
    # So a case below states its subject's label; "edge" alone was every one of them.

    # -- route_class: the route says which gate it passes through -----------

    def test_route_bearing_app_needs_a_gate_class(self):
        # The missing class seen from each side: route_class's [route] "a route with
        # no class", and gate_bypass's reciprocal [edge] "a bypass with no row
        # classifying it".
        self.patch("clusters/home/app-registry.yaml", "      edge: sso\n", "")
        self.assertEqual(self.labels(), ["edge", "route"])
        # The row side of the stray bypass is NOT this case's sentence: the row exists
        # and declares no class, and the [route] finding is what says so. The vocabulary
        # the [route] message names is the Gate Class table's, spelled from it (#412).
        route = [m for m in self.messages() if "but its registry row declares no" in m]
        self.assertEqual(len(route), 1, self.messages())
        self.assertIn("(gated | sso | native | machine)", route[0])
        stray = [m for m in self.messages() if m.startswith("authelia bypasses spine")]
        self.assertEqual(len(stray), 1, self.messages())
        self.assertIn("its row (spine) declares no `edge:` Gate Class", stray[0])

    def test_a_stray_bypass_on_an_app_with_no_row_does_not_blame_a_row(self):
        """Two shapes, two sentences: a row with no class, and no row at all.

        The deleted-row fixture reaches `_authelia_stray` with an owner it cannot look
        up, and the message used to say "its row (spine) declares no `edge:` Gate
        Class" about a row the commit does not have — asserting a cause that is check
        1's to report. This check only reports the stray bypass either way.
        """
        self.patch(
            "clusters/home/app-registry.yaml",
            "    - name: spine\n      path: apps/spine",
            "    - name: other\n      path: apps/other",
        )
        stray = [m for m in self.messages() if m.startswith("authelia bypasses spine")]
        self.assertEqual(len(stray), 1, self.messages())
        self.assertIn("has no row in either ResourceSet", stray[0])
        self.assertNotIn("declares no `edge:`", stray[0])

    # -- authelia_oidc: every client_secret is a digest go-crypt can decode -

    def test_an_oidc_digest_must_decode_under_the_crypt_alphabet(self):
        """The subject no fixture could reach before the split: a hand-minted digest.

        A `+` in the salt crashed the new authelia replica at config load — the old
        replica kept serving a config without the client — surfacing as `invalid_client`
        at the app 15 minutes late (2026-11-13, homarr first login). The spine carries no
        `identity_providers`, so this is the one subject the old 4b block had no case
        for; the salt is 22 chars with one `+` (the key is a legal 64B encoding) so the
        alphabet is the one thing wrong.
        """
        self.patch(
            "apps/authelia/configmap.yaml",
            "    access_control:",
            "    identity_providers:\n"
            "      oidc:\n"
            "        clients:\n"
            "          - client_id: grafana\n"
            "            client_secret: '$pbkdf2-sha512$310000$AAAAAAAAAAAAAAAAAAAAA+$" + "A" * 86 + "'\n"
            "    access_control:",
        )
        self.assert_only("oidc")

    # -- gate_bypass: the policy table against the table's ext-auth column -----

    def test_authelia_bypass_without_a_matching_row(self):
        self.patch(
            "apps/authelia/configmap.yaml",
            "            - 'spine.example.com'",
            "            - 'spine.example.com'\n            - 'ghost.example.com'",
        )
        # Two findings under two labels: gate_bypass's [edge] stray bypass, and 4c's
        # [edge] "no route serves it".
        self.assertEqual(self.labels(), ["edge", "edge"])

    def test_gated_app_must_not_be_in_the_bypass_list(self):
        self.patch("clusters/home/app-registry.yaml", "      edge: sso", "      edge: gated")
        self.assertEqual(self.labels(), ["edge"])

    def test_an_infra_rows_hostname_is_judged_by_its_own_row_too(self):
        """What retires `NON_APP_BYPASS` (#412): `flux-webhook` is a PIVOT row.

        Before the table, an infra row's hostname could not be derived (the old check read
        the App Registry's rows only), so four names were carried in a literal set beside
        the check. Now the row that owns the route states the class, and a `gated` pivot row
        whose hostname the file still bypasses is the same finding as a `gated` app.
        """
        self.patch("clusters/home/infra-pivot.yaml", "      edge: machine", "      edge: gated")
        self.assert_only("edge")
        (message,) = self.messages()
        self.assertTrue(message.startswith("authelia bypasses flux-webhook.example.com"), message)
        self.assertIn("edge: 'gated'", message)

    def test_a_bypass_rule_below_a_matching_rule_never_runs(self):
        """Order is half of what the file says: `access_control` is first-match-wins.

        The old check collected every `policy: bypass` domain into a set, so a rule this
        shadows still read as an exemption — green, and the `sso` client still meets
        forward-auth. The finding names both rules.
        """
        self.patch(
            "apps/authelia/configmap.yaml",
            "    access_control:\n      default_policy: deny\n      rules:\n",
            "    access_control:\n      default_policy: deny\n      rules:\n"
            "        - domain: 'spine.example.com'\n"
            "          policy: 'one_factor'\n",
        )
        self.assert_only("edge")
        (message,) = self.messages()
        self.assertTrue(message.startswith("spine.example.com is sso"), message)
        self.assertIn("A bypass rule at #2 does name it, but rule #1 matches first", message)

    def test_a_predicate_the_model_does_not_read_cannot_judge(self):
        """An unreadable placement is a finding that says so — never a silence, never a pass."""
        self.patch(
            "apps/authelia/configmap.yaml",
            "          policy: 'bypass'",
            "          subject: 'group:friends'\n          policy: 'bypass'",
        )
        # The one bypass rule names three hostnames, and not one of them can be placed.
        self.assertEqual(self.labels(), ["edge"] * 3)
        for message in self.messages():
            self.assertTrue(message.startswith("cannot judge "), message)
            self.assertIn("carries 'subject'", message)

    def test_a_policy_table_that_does_not_read_is_one_finding_not_a_silence(self):
        """No `access_control` at all: every hostname is unknowable, and one cause is one
        finding — the rule check 18 follows for an unreadable `locals` block."""
        self.patch("apps/authelia/configmap.yaml", "    access_control:", "    access_controls:")
        self.assert_only("edge")
        (message,) = self.messages()
        self.assertIn("no readable `access_control`", message)

    def test_an_oidc_block_the_model_cannot_read_is_the_oidc_subject_finding(self):
        """`identity_providers: 7` used to raise out of `read()` and take the lint down.

        It is a REASON now, and it belongs to the digest walk's subject: the policy table
        is a different subject of the same file, so `gate_bypass`'s read is untouched and
        no hostname's placement moves because a client block was malformed.
        """
        self.patch(
            "apps/authelia/configmap.yaml", "    access_control:", "    identity_providers: 7\n    access_control:"
        )
        self.assert_only("oidc")
        (message,) = self.messages()
        self.assertIn("`identity_providers` is not the mapping or list", message)

    def test_a_rule_that_is_not_a_mapping_is_reported_once_and_exempts_nothing(self):
        """A rule YAML made a number: no `policy`, no `domain`, nothing to weigh.

        Two checks read that rule list — 4b through the model, 4c inline — and both used to
        reach a `.get` on the number. A rule that names no hostname cannot match one
        (`_match` answers NO_MATCH), and it carries no `policy`, so it cannot exempt one
        either; but "nobody can read this entry" is exactly what the model's `problems`
        exists to make visible (#414), so the silent step-over is ONE finding here — not a
        `cannot judge` per hostname, which would invent an abstention out of a rule that
        decides nothing.
        """
        self.patch(
            "apps/authelia/configmap.yaml",
            "      rules:\n",
            "      rules:\n        - 7\n",
        )
        self.assert_only("edge")
        (message,) = self.messages()
        self.assertIn("`access_control.rules` #1", message)
        self.assertIn("is not a mapping", message)
        self.assertIn("exempts nothing", message)

    def test_unparseable_authelia_configuration_reports_edge_not_cannot_run(self):
        """Check 4c consumes `_authelia_model` instead of re-parsing YAML via `CannotRun`."""
        self.patch(
            "apps/authelia/configmap.yaml",
            "    access_control:\n",
            "    access_control: [\n",
        )
        self.assert_only("edge")
        (message,) = self.messages()
        self.assertIn("does not parse", message)

    def test_a_bypass_list_that_cannot_be_enumerated_declines_the_missing_rule_side(self):
        """A wildcard bypass rule makes the SET of bypassed names unknowable.

        `set(model.bypass_domains or ())` read that `None` as "no bypass rules", so an
        `sso` app whose rule sits below a matching one was accused of having no rule at
        all while the file wrote one — the check inventing a cause. The per-host answers
        still stand (the model reports what it cannot place); the reverse direction is
        declined, out loud, once.
        """
        self.patch(
            "apps/authelia/configmap.yaml",
            "    access_control:\n      default_policy: deny\n      rules:\n",
            "    access_control:\n      default_policy: deny\n      rules:\n"
            "        - domain: 'spine.example.com'\n"
            "          policy: 'one_factor'\n",
        )
        self.patch(
            "apps/authelia/configmap.yaml",
            "            - 'spine.example.com'\n",
            "",
        )
        self.patch(
            "apps/authelia/configmap.yaml",
            "        - domain_regex: '^.*",
            "        - domain: '*.example.com'\n          policy: 'bypass'\n        - domain_regex: '^.*",
        )
        messages = self.messages()
        # Two [edge] findings and no third: the declined direction, plus 4c's own "this rule
        # guards no hostname a route serves" for the wildcard the case added.
        self.assertEqual(self.labels(), ["edge", "edge"], messages)
        notes = [m for m in messages if "cannot be enumerated" in m]
        self.assertEqual(len(notes), 1, messages)

    def test_enroll_page_must_be_gated_and_above_fallback(self):
        """ADR-0047 D3: `enroll` row is `gated` and its rule sits above `domain_regex`."""
        self.patch(
            "clusters/home/app-registry.yaml",
            "    - name: authelia\n",
            "    - name: enroll\n      path: apps/enroll\n      edge: gated\n      deps:\n        - name: edge\n    - name: authelia\n",
        )
        self.write(
            "apps/enroll/helmrelease.yaml",
            """\
            apiVersion: helm.toolkit.fluxcd.io/v2
            kind: HelmRelease
            metadata:
              name: enroll
            spec:
              chartRef:
                kind: OCIRepository
                name: app-template
              releaseName: enroll
              values:
                service:
                  main:
                    ports:
                      http:
                        port: 8080
            """,
        )
        self.write(
            "apps/enroll/httproute.yaml",
            """\
            apiVersion: gateway.networking.k8s.io/v1
            kind: HTTPRoute
            metadata:
              name: enroll
            spec:
              hostnames: ["enroll.example.com"]
              rules:
                - backendRefs:
                    - name: enroll
                      port: 8080
            """,
        )
        # Missing literal rule -> fails check 4b.
        self.assert_only("edge")
        self.assertIn("no literal unpredicated rule", self.messages()[0])

        # Rule below domain_regex -> fails check 4b.
        self.patch(
            "apps/authelia/configmap.yaml",
            "          policy: 'one_factor'\n",
            "          policy: 'one_factor'\n        - domain: ['enroll.example.com']\n          policy: 'one_factor'\n",
        )
        self.assert_only("edge")
        self.assertIn("sits at or below the `domain_regex` fallback", self.messages()[0])

        # Rule moved above domain_regex -> green.
        self.patch(
            "apps/authelia/configmap.yaml",
            "        - domain_regex: '^.*\\.raenzo\\.com$'\n          policy: 'one_factor'\n        - domain: ['enroll.example.com']\n          policy: 'one_factor'\n",
            "        - domain: ['enroll.example.com']\n          policy: 'one_factor'\n        - domain_regex: '^.*\\.raenzo\\.com$'\n          policy: 'one_factor'\n",
        )
        self.assertEqual(self.messages(), [])

    # -- 4c: the forward-auth source truth (the ClientTrafficPolicy) -------
    #
    # The other reader of a shape a file can contain: `configuration.yml`'s half was
    # guarded in #412's review, and this one — the edge's client-IP trust — is a CHAIN
    # (`spec` → `clientIPDetection` → `xForwardedFor` → `trustedCIDRs`), so every level of
    # it is a shape a YAML file can put something else in. Each case asserts ONE finding
    # that names the file and the field, because the alternative on this check was a
    # traceback out of the pre-push gate (and, one level down, a string iterated into a
    # dozen one-character networks).

    def write_client_traffic_policy(self, spec: str) -> None:
        """The edge's ClientTrafficPolicy with `spec` written out by the case below.

        Each case states the WHOLE spec, so the one shape it breaks is the only thing
        wrong: a case that left `targetRefs` out would fail on that finding instead.
        """
        self.write(
            "infrastructure/edge/clienttrafficpolicy.yaml",
            "apiVersion: gateway.envoyproxy.io/v1alpha1\n"
            "kind: ClientTrafficPolicy\n"
            "metadata:\n"
            "  name: edge\n"
            "  namespace: networking\n" + spec,
        )

    def test_a_client_traffic_policy_spec_that_is_not_a_mapping(self):
        """`spec: 7`: the trust boundary cannot be read at all, and the finding says so."""
        self.write_client_traffic_policy("spec: 7\n")
        self.assert_only("edge")
        (message,) = self.messages()
        self.assertTrue(message.startswith("infrastructure/edge/clienttrafficpolicy.yaml: "), message)
        self.assertIn("`spec` is int", message)

    def test_client_traffic_policy_target_refs_that_is_not_a_list(self):
        """`targetRefs: 7` was a `TypeError` (`for t in 7`) out of the gate.

        The shape finding replaces the "must name Gateway `edge`" one rather than arriving
        beside it: one cause is one finding, and "the list is a number" is a different
        fact from "the list names no edge Gateway".
        """
        self.write_client_traffic_policy(
            "spec:\n  targetRefs: 7\n  clientIPDetection:\n    xForwardedFor:\n"
            "      trustedCIDRs: ['10.244.0.0/16']\n"
        )
        self.assert_only("edge")
        self.assertIn("`spec.targetRefs` is int", self.messages()[0])
        self.assertNotIn("must name Gateway", self.messages()[0])

    def test_client_ip_detection_that_is_not_a_mapping(self):
        self.write_client_traffic_policy(
            "spec:\n  targetRefs:\n    - kind: Gateway\n      name: edge\n  clientIPDetection: 7\n"
        )
        self.assert_only("edge")
        self.assertIn("`spec.clientIPDetection` is int", self.messages()[0])

    def test_trusted_cidrs_that_is_not_a_list_is_unreadable_not_empty(self):
        """`trustedCIDRs: 7` is not an empty CIDR list — the two mean opposite things.

        Iterating it raised; iterating a STRING would have been worse than a traceback,
        because `10.244.0.0/16` yields a dozen one-character "networks", each an `[edge]`
        finding about nothing. So the deepest level of the chain is guarded like the rest:
        a shape this check cannot read is named, and it is never the empty answer.
        """
        self.write_client_traffic_policy(
            "spec:\n  targetRefs:\n    - kind: Gateway\n      name: edge\n"
            "  clientIPDetection:\n    xForwardedFor:\n      trustedCIDRs: 7\n"
        )
        self.assert_only("edge")
        (message,) = self.messages()
        self.assertIn("`spec.clientIPDetection.xForwardedFor.trustedCIDRs` is int", message)
        self.assertNotIn("is empty or absent", message)

    def test_client_ip_detection_that_is_absent_still_says_the_cidr_list_is_empty(self):
        """The negative half: an ABSENT chain is not a shape, and keeps its old wording."""
        self.write_client_traffic_policy("spec:\n  targetRefs:\n    - kind: Gateway\n      name: edge\n")
        self.assert_only("edge")
        self.assertIn("trustedCIDRs is empty or absent", self.messages()[0])

    def test_metadata_that_is_not_a_mapping_is_named_not_a_traceback(self):
        """`metadata: 7` was the last read of its class (#414).

        `first_doc` guarantees the TOP document is a mapping and nothing below it, so
        `(ctp.get("metadata") or {}).get("namespace")` raised `AttributeError` out of the
        pre-push gate. An ABSENT `metadata` still reads as "no namespace" (the old
        sentence, unchanged, because absent is a fact about the file and not a shape); a
        `metadata` in another shape is named here instead of guessed at.
        """
        self.write(
            "infrastructure/edge/clienttrafficpolicy.yaml",
            "apiVersion: gateway.envoyproxy.io/v1alpha1\n"
            "kind: ClientTrafficPolicy\n"
            "metadata: 7\n"
            "spec:\n"
            "  targetRefs:\n"
            "    - kind: Gateway\n"
            "      name: edge\n"
            "  clientIPDetection:\n"
            "    xForwardedFor:\n"
            "      trustedCIDRs: ['10.244.0.0/16']\n",
        )
        self.assert_only("edge")
        (message,) = self.messages()
        self.assertTrue(message.startswith("infrastructure/edge/clienttrafficpolicy.yaml: "), message)
        self.assertIn("`metadata` is int", message)
        # One cause, one finding: the namespace assertion it replaces is not the same fact.
        self.assertNotIn("must declare a ClientTrafficPolicy", message)

    def test_a_networks_scope_that_cannot_be_read_cannot_judge(self):
        """`networks: 7` on the bypass rule: unreadable scope, not absent scope (#414).

        Read as "no scope", the rule exempted every client from the gate at the names it
        writes — a LAN carve-out silently promoted to a global bypass exemption. The model
        refuses the scope instead, so each hostname it names is one "cannot judge", and
        4c names the scope itself as the shape it is: the rule is the same file field, but
        the CIDRs it scopes to and whether it names an object at all are 4c's question.
        """
        self.patch(
            "apps/authelia/configmap.yaml",
            "          policy: 'bypass'",
            "          networks: 7\n          policy: 'bypass'",
        )
        # Three hostnames the rule names, one "cannot judge" each, plus 4c's own finding.
        self.assertEqual(self.labels(), ["edge"] * 4)
        judged = [message for message in self.messages() if message.startswith("cannot judge ")]
        self.assertEqual(len(judged), 3, judged)
        for message in judged:
            self.assertIn("scopes its policy with `networks:` 7", message)
            self.assertIn("slice of clients nobody can name", message)

    def test_a_rule_with_two_causes_is_two_findings_not_one_garbled_sentence(self):
        """A `domain_regex` AND `networks: 7` on one rule: two facts, two sentences.

        The wording sniffed the model's token tuple (`NETWORKS_UNREADABLE in verdict.met`)
        and quoted everything else in it as the scope, so the finding read "scopes its
        policy with `networks:` 'domain_regex', 7, which is not…" — a predicate named as a
        scope, and the scope itself unread. It switches on the REASON now, once per cause.
        """
        self.patch(
            "apps/authelia/configmap.yaml",
            "          policy: 'bypass'",
            "          domain_regex: '^grafana\\..*$'\n          networks: 7\n          policy: 'bypass'",
        )
        judged = [message for message in self.messages() if message.startswith("cannot judge ")]
        # Three hostnames the rule names, and two causes for each of them.
        self.assertEqual(len(judged), 6, judged)
        scopes = [message for message in judged if "`networks:` 7" in message]
        predicates = [message for message in judged if "'domain_regex'" in message]
        self.assertEqual(len(scopes), 3, judged)
        self.assertEqual(len(predicates), 3, judged)
        for message in self.messages():
            self.assertNotIn("`networks:` 'domain_regex'", message)

    def test_a_networks_value_4c_cannot_read_is_not_the_empty_list(self):
        """4c read `networks:` inline, and any other shape became `[]` — a silence.

        That is the reading #414 forbids ("no scope" for a slice nobody can name), and it
        meant the two checks reading ONE rule list disagreed about what the rule scopes
        to. 4c asks the model's own normalization now, so an unreadable scope is its
        finding here too — and this rule names no literal domain, so 4b has no hostname to
        abstain about: the old code said nothing at all about it.
        """
        self.patch(
            "apps/authelia/configmap.yaml",
            "          policy: 'one_factor'",
            "          networks: 7\n          policy: 'one_factor'",
        )
        self.assert_only("edge")
        (message,) = self.messages()
        self.assertIn("rule #2", message)
        self.assertIn("`networks:` is int", message)
        self.assertNotIn("names no literal `domain`", message)

    def test_a_readable_networks_scope_is_still_weighed_cidr_by_cidr(self):
        """The control: a scope the model CAN read keeps both of 4c's old sentences.

        The normalization moved, so the readable path is pinned to read exactly as it did —
        the CIDR list quoted as the file wrote it, the domain-less scope rejected, and the
        unknown network named, instead of the empty answer the unreadable shape used to get.
        """
        self.patch(
            "apps/authelia/configmap.yaml",
            "          policy: 'one_factor'",
            "          networks: ['10.42.0.0/16']\n          policy: 'one_factor'",
        )
        self.assertEqual(self.labels(), ["edge", "edge"])
        scoped, unknown = self.messages()
        self.assertIn("scopes a policy to ['10.42.0.0/16']", scoped)
        self.assertIn("names no literal `domain`", scoped)
        self.assertIn("10.42.0.0/16, which is not a network this cluster has", unknown)

    # -- gate_policy: the SecurityPolicy is the gate itself -----------------

    def test_security_policy_must_be_fail_closed(self):
        self.patch(
            "infrastructure/edge/securitypolicy.yaml",
            "    failOpen: false",
            "    failOpen: true",
        )
        self.assert_only("gate")

    # The shapes a file can contain, check 4b's sibling of 4c's chain (#414).
    #
    # `first_doc` guarantees the TOP document is a mapping and nothing below it, so every
    # read of this file was an UNGUARDED chain — `metadata.namespace`, `spec` → `extAuth` →
    # `http` → `backendRefs`, and the two header lists — and a YAML file can fill any level
    # of one with anything. Each case breaks ONE field and expects ONE `[gate]` finding that
    # names the file, the field and what it met, because the alternative was a traceback out
    # of the pre-push gate. `self.messages()` runs every check, so a read that still raised
    # would surface here AS that traceback; the assertions that depend on the unreadable
    # value are declined rather than answered from an empty default (one cause, one finding).

    def test_security_policy_metadata_that_is_not_a_mapping_is_named_not_a_traceback(self):
        """`metadata: 7`: the namespace is unread, so the identity sentence is declined.

        An ABSENT `metadata` still reads as "no namespace" and keeps its old sentence
        (absent is a fact about the file); a `metadata` in another shape is named here.
        """
        self.patch(
            "infrastructure/edge/securitypolicy.yaml",
            "metadata:\n  name: edge\n  namespace: networking",
            "metadata: 7",
        )
        self.assert_only("gate")
        (message,) = self.messages()
        self.assertTrue(message.startswith("infrastructure/edge/securitypolicy.yaml: "), message)
        self.assertIn("`metadata` is int", message)
        # One cause, one finding: "must declare a SecurityPolicy in `networking`" asserts the
        # very namespace this shape made unreadable.
        self.assertNotIn("must declare a SecurityPolicy", message)

    def test_a_security_policy_spec_that_is_not_a_mapping(self):
        """`spec: 7`: the gate cannot be read at all, and every assertion below it is declined."""
        self.write(
            "infrastructure/edge/securitypolicy.yaml",
            "apiVersion: gateway.envoyproxy.io/v1alpha1\n"
            "kind: SecurityPolicy\n"
            "metadata:\n"
            "  name: edge\n"
            "  namespace: networking\n"
            "spec: 7\n",
        )
        self.assert_only("gate")
        (message,) = self.messages()
        self.assertTrue(message.startswith("infrastructure/edge/securitypolicy.yaml: "), message)
        self.assertIn("`spec` is int", message)
        self.assertNotIn("must name Gateway", message)

    def test_security_policy_target_refs_entry_that_is_not_a_mapping(self):
        """`targetRefs: [7]` was an `AttributeError` (`(7 or {}).get(...)`) out of the gate.

        The entry names no Gateway, and neither does the list — but "the entry is a number"
        is a different fact from "the list names no edge Gateway", so the shape finding
        replaces that sentence rather than arriving beside it.
        """
        self.patch(
            "infrastructure/edge/securitypolicy.yaml",
            "  targetRefs:\n    - kind: Gateway\n      name: edge\n",
            "  targetRefs: [7]\n",
        )
        self.assert_only("gate")
        (message,) = self.messages()
        self.assertIn("`targetRefs[0]` is int, not a mapping", message)
        self.assertNotIn("must name Gateway", message)

    def test_security_policy_ext_auth_that_is_not_a_mapping(self):
        """`extAuth: 7`: `failOpen`, the path, the backend and both header lists are declined."""
        self.write(
            "infrastructure/edge/securitypolicy.yaml",
            "apiVersion: gateway.envoyproxy.io/v1alpha1\n"
            "kind: SecurityPolicy\n"
            "metadata:\n"
            "  name: edge\n"
            "  namespace: networking\n"
            "spec:\n"
            "  targetRefs:\n"
            "    - kind: Gateway\n"
            "      name: edge\n"
            "  extAuth: 7\n",
        )
        self.assert_only("gate")
        (message,) = self.messages()
        self.assertIn("`extAuth` is int", message)
        # Declined, not guessed: no fail-closed, path, backend or header claim is made from
        # an empty default.
        self.assertNotIn("failOpen", message)

    def test_security_policy_backend_refs_entry_that_is_not_a_mapping(self):
        """`backendRefs: [7]`: a number is not a Service, and saying so beats "must reach"."""
        self.patch(
            "infrastructure/edge/securitypolicy.yaml",
            "      backendRefs:\n        - name: authelia\n          port: 9091",
            "      backendRefs: [7]",
        )
        self.assert_only("gate")
        (message,) = self.messages()
        self.assertIn("`extAuth.http.backendRefs[0]` is int, not a mapping", message)
        self.assertNotIn("must reach authelia:9091", message)

    def test_a_header_entry_that_is_not_a_string_is_named_not_stringified(self):
        """`headersToExtAuth: ["cookie", 7]`: 7 is not a header name Envoy can forward.

        It used to be stringified into the required set, so the gate silently demanded a
        header called `7` that no request ever carries, and reported the three headers the
        list really was missing — a requirement invented out of a shape the file did not
        write. DECIDED: a non-string entry is a FINDING (named, by index), and the
        completeness assertion over that list is declined while one entry is unreadable.
        """
        self.patch(
            "infrastructure/edge/securitypolicy.yaml",
            '    headersToExtAuth: ["cookie", "authorization", "x-forwarded-for", "x-forwarded-proto"]',
            '    headersToExtAuth: ["cookie", 7]',
        )
        self.assert_only("gate")
        (message,) = self.messages()
        self.assertIn("`extAuth.headersToExtAuth[1]` is int, not a header name", message)
        self.assertNotIn("is missing", message)

    # -- retired_route_filters: the filter is gone, a leftover is a 500 -----

    def test_route_must_not_hand_mount_the_retired_filter(self):
        """Its own check because its failure mode is its own: silence then a 500.

        Nothing carries the filter today (verified — no match anywhere in `apps/`,
        `infrastructure/`, `clusters/`), and the Middleware it names exists in no
        namespace, so a route that reintroduces one is served 500 by Traefik with
        nothing else in the report to say why.
        """
        self.patch(
            "apps/spine/httproute.yaml",
            "  rules:",
            "  rules:\n    - filters:\n        - extensionRef:\n            name: authelia-forward-auth",
        )
        self.assert_only("retired")

    # -- 5-9. per-app rules -------------------------------------------------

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
        messages = self.messages()
        self.assertEqual([m for m in messages if "hand-writes parentRefs" in m], [], messages)
        self.assertEqual(len([m for m in messages if "`spec` is int" in m]), 1, messages)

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

    # -- 10. build roots ----------------------------------------------------

    def test_manifest_in_a_kustomization_root_must_be_listed(self):
        self.write(
            "infrastructure/edge/kustomization.yaml",
            """\
            apiVersion: kustomize.config.k8s.io/v1beta1
            kind: Kustomization
            resources:
              - securitypolicy.yaml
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
              - securitypolicy.yaml
              - clienttrafficpolicy.yaml
            """,
        )
        self.patch("infrastructure/edge/envoyproxy.yaml", "apiVersion:", "# hand-applied: pinned\napiVersion:")
        self.assertEqual(self.labels(), [])

    # -- 10b. plain roots ---------------------------------------------------

    def test_a_kustomization_yaml_reappearing_in_an_app_dir(self):
        self.write(
            "apps/spine/kustomization.yaml",
            "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources: []\n",
        )
        # Three [root] findings, all about this one file: check 10b rejects the
        # reappearance itself, and check 10 then judges the root it creates — its
        # empty `resources` list leaves the two manifests unlisted.
        self.assertEqual(self.labels(), ["root", "root", "root"])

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

    def test_a_nested_dir_without_kustomization_in_clusters_home_is_flagged(self):
        self.write(
            "clusters/home/flux-system/kustomization.yaml",
            "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources:\n  - inst.yaml\n",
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

    # -- 11. namespaces -----------------------------------------------------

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

    # -- 12. routes ---------------------------------------------------------

    def test_route_backend_service_must_be_derived_from_the_release(self):
        self.patch("apps/spine/httproute.yaml", "        - name: spine", "        - name: spine-web")
        self.assert_only("route")

    def test_route_backend_port_must_exist(self):
        self.patch("apps/spine/httproute.yaml", "port: 8080", "port: 9090")
        self.assert_only("route")

    def test_route_backend_port_must_be_stated(self):
        self.patch("apps/spine/httproute.yaml", "          port: 8080\n", "")
        self.assert_only("route")

    # The route DOCUMENT's own shape is this check's (#416), over every route file: 6
    # reads one key of it (parentRefs), the retired-filter check another, and `route_hosts`
    # derives the hostname map 4b, 4c and 18 share — so the shape is named here, once, and
    # those three decline on it.

    def test_an_infrastructure_route_document_is_judged_by_12_too(self):
        """A route file under `infrastructure/` is no app's, and still a route (#416).

        `routes` walks the app dirs for its backendRefs, but the SHAPE walk runs over every
        route file, because `route_hosts` — whose map 4b, 4c and 18 all derive from — reads
        them all: an unreadable `spec` one directory over is the same silence. The two
        `[edge]` findings beside the shape are that derivation losing the hostname it can no
        longer read, not a second opinion about the shape.
        """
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

    def test_route_rules_that_are_not_a_list_are_named(self):
        """`rules: 7` is a rules list nobody can read, not a route with no rules (#416)."""
        self.patch("apps/spine/httproute.yaml", "  rules:\n", "  rules: 7\n  unused:\n")
        self.assert_only("route")
        self.assertIn("`spec.rules` is int, not a list", self.messages()[0])

    def test_a_rule_entry_that_is_not_a_mapping_is_named_by_index(self):
        """`rules: [7]`: the entry is named by INDEX, the way a bad header is.

        "rule 0 is a number" and "no rule carries a backendRef" are different facts, and
        only the first is unreadable — so the second sentence is declined and the index says
        which entry to repair.
        """
        self.patch(
            "apps/spine/httproute.yaml",
            "  rules:\n    - backendRefs:\n",
            "  rules:\n    - 7\n    - backendRefs:\n",
        )
        self.assert_only("route")
        (message,) = self.messages()
        self.assertIn("`spec.rules[0]` is int, not a mapping", message)
        self.assertNotIn("backendRef names service", message)

    def test_a_backend_refs_list_that_is_not_a_list_is_named(self):
        """`backendRefs: 7` inside a readable rule: named, by the rule's index."""
        self.patch(
            "apps/spine/httproute.yaml",
            "    - backendRefs:\n",
            "    - backendRefs: 7\n      unused:\n",
        )
        self.assert_only("route")
        self.assertIn("`spec.rules[0].backendRefs` is int, not a list", self.messages()[0])

    def test_helmrelease_values_that_are_not_a_mapping_are_6s_finding(self):
        """`values: 7`: the shape is named ONCE, by the check that reads it for every app.

        Check 12 derives the route's backend name from the same key, but only inside its
        per-app loop, which skips an app with no `httproute.yaml` — so a `values` on such an
        app was nobody's finding. 6 reads `values` in EVERY HelmRelease (its
        `defaultPodOptions` is a field of it), so 6 owns the shape and 12 declines.
        """
        self.patch("apps/spine/helmrelease.yaml", "  values:\n", "  values: 7\n  unused:\n")
        self.assert_only("scheduling")
        (message,) = self.messages()
        self.assertIn("`spec.values` is int, not a mapping", message)
        self.assertIn("apps/spine/helmrelease.yaml", message)

    def test_values_that_are_not_a_mapping_are_named_for_an_app_with_no_route(self):
        """The case that made 12's ownership claim false: no route, so 12 never opens it.

        `routes` walks `snap.apps`, skips every app without an `httproute.yaml`, and only
        then derives the service name from `values` — so 12 could not be the owner of that
        shape for an app it never reads, and the shape was silent. 6 reads `values` in every
        HelmRelease, which is why the one sentence lives there.
        """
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

    def test_a_values_service_that_is_not_a_mapping_is_named_not_called_absent(self):
        """`values.service: 7`: an absence claim about a service the file DID write.

        `values.get("service") or {}` folded "a service key that is not a mapping" into "no
        service", so the only finding was "no enabled values.service" — a sentence that says
        the file wrote nothing where it wrote a number.
        """
        self.patch(
            "apps/spine/helmrelease.yaml",
            "    service:\n      main:\n        ports:\n          http:\n            port: 8080",
            "    service: 7",
        )
        self.assert_only("route")
        (message,) = self.messages()
        self.assertIn("`spec.values.service` is int, not a mapping", message)
        self.assertNotIn("no enabled values.service", message)

    # -- 13. VIP ownership --------------------------------------------------

    def test_a_pool_metadata_that_is_not_a_mapping_is_named_not_a_traceback(self):
        """`metadata: 7` on the pool: the table is an annotation, so nothing is readable.

        The check is the only reader of ippool.yaml's own fields, so it names the shape and
        declines — in particular it does NOT report the missing ownership table, which would
        be a sentence about a file whose `metadata` nobody read.
        """
        self.write(
            "infrastructure/cilium/ippool.yaml",
            """\
            apiVersion: cilium.io/v2alpha1
            kind: CiliumLoadBalancerIPPool
            metadata: 7
            spec:
              blocks:
                - start: 192.168.9.64
                  stop: 192.168.9.79
            """,
        )
        self.assert_only("vip")
        (message,) = self.messages()
        self.assertIn("`metadata` is int", message)
        self.assertNotIn("missing the", message)

    def test_a_pool_spec_that_is_not_a_mapping_is_named(self):
        """`spec: 7` was a `AttributeError` before the table could even be read."""
        self.write(
            "infrastructure/cilium/ippool.yaml",
            """\
            apiVersion: cilium.io/v2alpha1
            kind: CiliumLoadBalancerIPPool
            metadata:
              name: default-pool
            spec: 7
            """,
        )
        self.assertIn("`spec` is int, not a mapping", self.messages()[0])

    def test_a_vip_literal_must_be_declared_in_the_pool_table(self):
        self.patch(
            "infrastructure/edge/envoyproxy.yaml",
            "loadBalancerIP: 192.168.9.64",
            "loadBalancerIP: 192.168.9.65",
        )
        self.assert_only("vip")

    def test_the_comment_table_must_agree_with_the_data_table(self):
        self.patch(
            "infrastructure/cilium/ippool.yaml",
            "envoy-edge          pinned",
            "someone-else        pinned",
        )
        self.assert_only("vip")

    def test_a_pool_row_consumers_that_is_not_a_list_is_named(self):
        """`consumers: 7` on an ownership row: the files that may use the address are unread.

        It used to be filtered out in silence (`set(consumers if isinstance(consumers, list)
        else [])`), so the row's address lost its consumer list and a consumer file was then
        accused of using an address that is not its own — an absence claim about a value the
        table did write. Named here, where the reader is, and that ownership comparison is
        declined while it is unreadable.
        """
        self.patch(
            "infrastructure/cilium/ippool.yaml",
            "                pinned_in: infrastructure/edge/envoyproxy.yaml",
            "                pinned_in: infrastructure/edge/envoyproxy.yaml\n                consumers: 7",
        )
        self.assert_only("vip")
        self.assertIn("`row 192.168.9.64: consumers` is int, not a list", self.messages()[0])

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

    # -- 14. storage classes ------------------------------------------------

    def test_a_storage_class_reference_must_resolve(self):
        self.patch(
            "apps/spine/helmrelease.yaml",
            "  values:",
            "  values:\n    persistence:\n      data:\n"
            "        storageClassName: truenas-nfs-retian",
        )
        self.assert_only("storage")

    def test_a_snapshot_class_reference_must_resolve(self):
        self.write(
            "infrastructure/database/cnpg-cluster/backup.yaml",
            """\
            apiVersion: postgresql.cnpg.io/v1
            kind: Backup
            metadata:
              name: backup
              namespace: database
            spec:
              cluster:
                name: pg-cluster
              method: volumeSnapshot
              volumeSnapshot:
                className: truenas-csi-typo
            """,
        )
        self.assert_only("storage")

    def test_no_declared_storage_class_is_itself_a_finding(self):
        self.delete("infrastructure/storage/storageclass.yaml")
        self.assert_only("storage")

    def test_a_configmap_data_that_is_not_a_mapping_is_a_finding(self):
        """`data: 7` used to be an `AttributeError` out of the pre-push gate.

        A ConfigMap's `data` is where a Helm `valuesFrom` payload hides a
        `storageClassName`, so a `data` this check cannot read is a class reference it
        cannot weigh — the lint's contract says a shape a file can contain is a finding
        that names the file and the shape, never a traceback and never a silence.
        """
        self.write(
            "apps/spine/configmap.yaml",
            """\
            apiVersion: v1
            kind: ConfigMap
            metadata:
              name: spine
            data: 7
            """,
        )
        self.assert_only("storage")
        (message,) = self.messages()
        self.assertTrue(message.startswith("apps/spine/configmap.yaml: "), message)
        self.assertIn("`data` is int", message)
        self.assertIn("cannot", message)

    def test_a_configmap_data_that_is_a_list_is_a_finding_too(self):
        """The shape is what is wrong, not the scalar: any non-mapping is unreadable."""
        self.write(
            "apps/spine/configmap.yaml",
            """\
            apiVersion: v1
            kind: ConfigMap
            metadata:
              name: spine
            data:
              - a
              - b
            """,
        )
        self.assert_only("storage")
        self.assertIn("`data` is list", self.messages()[0])

    def test_an_unreadable_data_reaches_the_authelia_guard_at_last(self):
        """The ticket's own consequence: `_authelia_model`'s `data:` guard was unreachable.

        A crash in check 14 took the whole run down BEFORE the model could answer "no config
        text at all", so that guard was a sentence nobody could execute through the gate.
        Two subjects of one broken file are now two findings: the shape (14's, which names
        it) and the unreadable policy table (4b's).
        """
        self.write(
            "apps/authelia/configmap.yaml",
            """\
            apiVersion: v1
            kind: ConfigMap
            metadata:
              name: authelia-config
              namespace: authelia
            data: 7
            """,
        )
        self.assertEqual(self.labels(), ["edge", "storage"])
        messages = self.messages()
        self.assertTrue(
            any("`configuration.yml` is empty or absent" in m for m in messages), messages
        )
        self.assertTrue(
            any(m.startswith("apps/authelia/configmap.yaml: `data` is int") for m in messages),
            messages,
        )

    # -- 16. the frozen record ----------------------------------------------

    def test_an_addition_to_the_frozen_record(self):
        self.write("docs/superpowers/plans/2026-11-21-new-plan.md", "frozen\n")
        self.assert_only("superpowers")

    def test_a_removal_from_the_frozen_record(self):
        removed = next(
            p for p in sorted(self.tracked) if p.startswith("docs/superpowers/") and not p.endswith("README.md")
        )
        self.delete(removed)
        self.assert_only("superpowers")

    def test_a_gutted_tombstone(self):
        self.write("docs/superpowers/README.md", "nothing to see here\n")
        self.assert_only("superpowers")

    def test_a_vanished_record_says_so_once(self):
        # `git rm --cached -r docs/superpowers`: the files are on the disk in front
        # of the reader and the commit has none of them, which is the state check 16
        # has to call out (it did not exist to read through before #330).
        for rel in [r for r in self.tracked if r.startswith("docs/superpowers/")]:
            self.untrack(rel)
        self.assert_only("superpowers")

    # -- 17. direct egress --------------------------------------------------

    def test_a_node_without_its_policy(self):
        self.delete("infrastructure/egress-gateway/policy.yaml")
        # The empty policy directory is its own finding, then the orphaned node.
        self.assertEqual(self.labels(), ["egress", "egress"])

    def test_a_policy_for_a_retired_node(self):
        # One policy per node and one node: a second document for a hostname the
        # node table does not have is an orphan, and it claims nothing else.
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

    # The policy DOCUMENT's own shape is this check's (#416) — it is the only reader of
    # these files, and since #417 the reading is `scripts/egressmodel.py`'s
    # (`POLICY_SHAPE_UNMODELLED`, phrased here) — and it declines the node-table comparison
    # when a document could not be read (`EgressModel.policies_readable`), so a shape cannot
    # arrive as an accusation against a table that read fine.

    def test_a_policy_spec_that_is_not_a_mapping_does_not_accuse_the_node_table(self):
        """`spec: 7` on the egress policy: one finding, and no orphan.

        The document states nothing this model can read, so its row is missing — and a
        MISSING row is what makes the comparison report the node table's correct entry as a
        node no policy gates (`EgressModel.policies_readable`). That accusation is the silent
        direction this check exists to close, arriving from the policy side, so the shape
        finding is the whole report.
        """
        self.write(
            "infrastructure/egress-gateway/policy.yaml",
            """\
            apiVersion: cilium.io/v2
            kind: CiliumEgressGatewayPolicy
            metadata:
              name: egress-cp-0
            spec: 7
            """,
        )
        self.assert_only("egress")
        (message,) = self.messages()
        self.assertIn("`policy egress-cp-0: spec` is int, not a mapping", message)

    def test_a_selector_entry_that_is_not_a_mapping_is_named_by_index(self):
        """`selectors: [7]`: the entry is named by index, and its row is declined."""
        self.patch(
            "infrastructure/egress-gateway/policy.yaml",
            "  selectors:\n    - nodeSelector:\n",
            "  selectors:\n    - 7\n    - nodeSelector:\n",
        )
        self.assert_only("egress")
        (message,) = self.messages()
        self.assertIn("`policy egress-cp-0: spec.selectors[0]` is int, not a mapping", message)
        self.assertNotIn("gates nothing", message)

    def test_an_unreadable_policy_name_costs_the_name_not_the_comparison(self):
        """`metadata: 7` on one policy: its NAME is unread, its row is not.

        `policies_readable` used to be set by the `metadata` shape, so one unreadable name
        suppressed the node-table comparison for EVERY policy in the build root — including a
        sibling whose address disagrees. The flag now follows what the comparison actually
        uses (`gateway_host`, `egress_ip`), so the mismatch below is still weighed.
        """
        self.patch(
            "infrastructure/egress-gateway/policy.yaml",
            "metadata:\n  name: egress-cp-0",
            "metadata: 7",
        )
        self.patch(
            "infrastructure/egress-gateway/policy.yaml",
            "egressIP: 192.168.9.80",
            "egressIP: 192.168.9.81",
        )
        messages = self.messages()
        self.assertTrue(any("`metadata` is int, not a mapping" in m for m in messages), messages)
        mismatch = [m for m in messages if "egress mismatch for home-cp-0" in m]
        self.assertEqual(len(mismatch), 1, f"the address is still weighed: {messages}")
        # The policy is quoted by document number, which is what an unreadable name costs.
        self.assertIn("policy document #1", mismatch[0])

    def test_an_unreadable_policy_metadata_does_not_silence_a_sibling_conflict(self):
        """One policy with `metadata: 7` beside two readable policies on ONE address.

        The ARP fight between those two is a fact about documents this reader read in full,
        and it must survive a shape in a third: the comparison is derived from the rows
        (`gateway_host`, `egress_ip`), which is what keeps a name from deciding what can be
        said about a neighbour.
        """
        for host in ("home-cp-1", "home-cp-2"):
            self.write(
                f"infrastructure/egress-gateway/{host}.yaml",
                f"""\
                apiVersion: cilium.io/v2
                kind: CiliumEgressGatewayPolicy
                metadata:
                  name: egress-{host}
                spec:
                  selectors:
                    - nodeSelector:
                        matchLabels:
                          kubernetes.io/hostname: {host}
                  egressGateway:
                    nodeSelector:
                      matchLabels:
                        kubernetes.io/hostname: {host}
                    egressIP: 192.168.9.81
                """,
            )
        self.patch(
            "infrastructure/egress-gateway/policy.yaml",
            "metadata:\n  name: egress-cp-0",
            "metadata: 7",
        )
        messages = self.messages()
        self.assertTrue(any("`metadata` is int, not a mapping" in m for m in messages), messages)
        fights = [m for m in messages if "ARP fight" in m]
        self.assertEqual(len(fights), 1, f"one address claimed by two nodes, said once: {messages}")
        self.assertIn("192.168.9.81", fights[0])
        self.assertIn("home-cp-1", fights[0])
        self.assertIn("home-cp-2", fights[0])

    def test_the_egress_address_must_match_the_node_table(self):
        self.patch(
            "terraform/variables.tf",
            '"cp-0" = { egress_ip = "192.168.9.80" }',
            '"cp-0" = { egress_ip = "192.168.9.81" }',
        )
        self.assert_only("egress")

    def test_an_empty_egress_address_is_a_finding(self):
        self.patch(
            "terraform/variables.tf",
            '"cp-0" = { egress_ip = "192.168.9.80" }',
            '"cp-0" = { egress_ip = "" }',
        )
        self.assert_only("egress")

    def test_an_address_outside_the_pool_is_a_finding(self):
        """#399: `.84` is outside `egress_pool`, so the router's direct rule never matches.

        Both sides move, so the only thing wrong is the address itself: that agreement
        is what used to read as a pass, while the router's direct rule covers only the
        pool — so the node's traffic leaves PROXIED, which is the silent leak ADR-0032
        D5 exists to prevent, not a drop anyone would notice.
        """
        self.patch(
            "terraform/variables.tf",
            '"cp-0" = { egress_ip = "192.168.9.80" }',
            '"cp-0" = { egress_ip = "192.168.9.84" }',
        )
        self.patch(
            "infrastructure/egress-gateway/policy.yaml",
            "egressIP: 192.168.9.80",
            "egressIP: 192.168.9.84",
        )
        self.assert_only("egress")
        message = self.messages()[0]
        self.assertIn("192.168.9.84", message)
        self.assertIn("192.168.9.80/30", message)

    def test_a_node_table_larger_than_the_pool_is_a_finding(self):
        """#399: capacity counts ROWS, not addresses.

        A node with no `egress_ip` still needs one (ADR-0032 D2), so a table that has
        outgrown its pool is a finding while every address that exists is valid — the
        fifth node in the ticket's /30 is this case one node earlier. The empty address
        is the comparison's own finding, asserted here so this case cannot pass on it.
        """
        self.patch(
            "terraform/variables.tf",
            'default = "192.168.9.80/30"',
            'default = "192.168.9.80/32"',
        )
        self.patch(
            "terraform/variables.tf",
            '"cp-0" = { egress_ip = "192.168.9.80" }',
            '"cp-0" = { egress_ip = "192.168.9.80" }\n    "cp-1" = { egress_ip = "" }',
        )
        self.assertEqual(self.labels(), ["egress", "egress"])
        joined = "\n".join(self.messages())
        self.assertIn("2 nodes but `egress_pool` holds 1 address", joined)

    def test_two_nodes_declaring_one_address_is_a_finding(self):
        """#399: the table-side twin of the policy-side "one address, one node".

        The ARP fight used to be reported only through the POLICIES, so two rows sharing
        an address with one policy missing said nothing at all. The address is in-pool,
        so membership passes and the table's own duplicate is the only new finding; the
        missing policy is the comparison's.
        """
        self.patch(
            "terraform/variables.tf",
            '"cp-0" = { egress_ip = "192.168.9.80" }',
            '"cp-0" = { egress_ip = "192.168.9.80" }\n    "cp-1" = { egress_ip = "192.168.9.80" }',
        )
        self.assertEqual(self.labels(), ["egress", "egress"])
        joined = "\n".join(self.messages())
        self.assertIn("home-cp-0 and home-cp-1 both declare egress_ip 192.168.9.80", joined)

    def test_a_missing_pool_is_a_finding_not_a_silent_pass(self):
        """Without the declaration nothing is bounded — and that is not "all in bounds".

        The finding is what keeps the bounds from degrading to a no-op: a pool that
        disappeared would otherwise make every address trivially inside nothing.
        """
        self.patch(
            "terraform/variables.tf",
            'variable "egress_pool" {',
            'variable "egress_pool_retired" {',
        )
        self.assert_only("egress")
        self.assertIn('no `variable "egress_pool"` block', self.messages()[0])

    def test_a_pool_that_is_not_a_cidr_is_a_finding(self):
        """The value is named, because the fix is to correct it — not to delete it."""
        self.patch("terraform/variables.tf", 'default = "192.168.9.80/30"', 'default = "not-a-cidr"')
        self.assert_only("egress")
        self.assertIn("egress_pool is 'not-a-cidr', not a CIDR block", self.messages()[0])

    def test_an_empty_pool_is_a_finding(self):
        """An empty declaration bounds nothing — and must not read as "all in bounds"."""
        self.patch("terraform/variables.tf", 'default = "192.168.9.80/30"', 'default = ""')
        self.assert_only("egress")
        self.assertIn("egress_pool's default is empty", self.messages()[0])

    def test_a_pool_overlapping_the_load_balancer_pool_is_a_finding(self):
        """#399: one address cannot be both a node's SNAT source and a service VIP.

        A /27 widens the pool past .79, so .80 is still inside it and nothing else
        about the table changes — the overlap is the only thing wrong. Read from
        `ippool.yaml`, the one declaration of that pool (check 13 owns its own shape).
        """
        self.patch(
            "terraform/variables.tf",
            'default = "192.168.9.80/30"',
            'default = "192.168.9.64/27"',
        )
        self.assert_only("egress")
        self.assertIn("overlaps the Cilium load-balancer pool", self.messages()[0])

    def test_an_ipv6_pool_is_a_finding_not_a_traceback(self):
        """The node table is IPv4, and `ipaddress` is happy to return a v6 network.

        Comparing that network with a v4 address raises, and the gate's contract
        excludes tracebacks (exit 2 is "cannot look", not "this repo is wrong"), so a
        pool of the wrong family is named and the bounds are abandoned.
        """
        self.patch("terraform/variables.tf", 'default = "192.168.9.80/30"', 'default = "fd00::/120"')
        self.assert_only("egress")
        self.assertIn("not an IPv4 CIDR block", self.messages()[0])

    def test_a_pool_that_is_not_a_network_address_names_the_network_it_uses(self):
        """`.82/30` is a host address, not a network: the bounds use the NETWORK.

        Normalising silently would judge every address against a pool nobody declared
        and name it back as if it were theirs, so the written value and the network it
        resolves to are both in the finding.
        """
        self.patch(
            "terraform/variables.tf",
            'default = "192.168.9.80/30"',
            'default = "192.168.9.82/30"',
        )
        self.assert_only("egress")
        self.assertIn("'192.168.9.82/30'", self.messages()[0])
        self.assertIn("its network is 192.168.9.80/30", self.messages()[0])

    def test_an_egress_address_that_is_not_an_ip_address_is_a_finding(self):
        """A typo must not become "outside the pool" — nor a traceback from `ipaddress`."""
        self.patch(
            "terraform/variables.tf",
            '"cp-0" = { egress_ip = "192.168.9.80" }',
            '"cp-0" = { egress_ip = "192.168.9.8o" }',
        )
        self.patch(
            "infrastructure/egress-gateway/policy.yaml",
            "egressIP: 192.168.9.80",
            "egressIP: 192.168.9.8o",
        )
        self.assert_only("egress")
        self.assertIn("is not an IP address", self.messages()[0])

    def test_a_source_and_gateway_hostname_must_be_the_same_node(self):
        # The source selector names one node, the gateway another: the two fields
        # with one meaning disagree, which is the D1 split Cilium silently drops.
        self.patch(
            "infrastructure/egress-gateway/policy.yaml",
            "          kubernetes.io/hostname: home-cp-0\n  egressGateway:",
            "          kubernetes.io/hostname: home-cp-1\n  egressGateway:",
        )
        self.assert_only("egress")


class RowSchemaTest(FixtureTree):
    """The row schema (#331): one registration interface, judged for BOTH ResourceSets.

    A case here states a row and asserts the EXACT finding — including that nothing
    else fires, which is why these cases extend `FixtureTree` (the spine is green) and
    why the spine carries the two templates that render rows plus the one file the
    schema cites as an `edge` reader outside them.

    The three failures #331 probed on the real tree are the three cases below them:
    a misspelled `extraNsLabels`, a registry row declaring a `timeout` its template
    never reads, and the pivot's `edge: machin`. Each used to be GREEN.
    """

    spine = SPINE

    # The two row anchors the cases edit. Written once because every case about a ROW
    # states the same two lines and changes one of them.
    SPINE_ROW = "    - name: spine\n      path: apps/spine\n      edge: sso\n"
    PIVOT_ROW = "    - name: edge\n      path: infrastructure/edge\n"

    def schema_findings(self) -> list[lintrepo.Finding]:
        """Only check 1b's findings — the check is the subject, not the tree."""
        return checks.row_schema(self.snapshot())

    def schema_lines(self) -> list[str]:
        return [f"{f.check}: {f.msg}" for f in self.schema_findings()]

    def add_row_field(self, rel: str, anchor: str, extra: str) -> None:
        """Append one row key to the fixture's named row (indent written exactly)."""
        self.patch(rel, anchor, anchor + extra)

    # -- the schema is DATA, compared to the template that renders it -------

    def test_the_spine_is_green(self):
        """The control: both templates read exactly what the schema declares."""
        self.assertEqual(self.schema_lines(), [])
        self.assertEqual(self.labels(), [])

    def test_the_schema_is_one_statement_for_both_resourcesets(self):
        """One field vocabulary, two rosters — not two copies of the judgements.

        The ticket's "stated once, consumed for both": ROW_FIELDS is the whole
        vocabulary (a type and a reason per key), SCHEMAS only says which of those keys
        each ResourceSet's template renders, and one loop plus one `value_problems`
        judges a row wherever it lives. Asserted structurally, because a second copy
        would pass every behavioural case below it.
        """
        self.assertEqual(len(checks.SCHEMAS), 2)
        self.assertEqual(len({s.where for s in checks.SCHEMAS}), 2)
        for schema in checks.SCHEMAS:
            self.assertTrue(
                set(schema.fields) <= set(checks.ROW_FIELDS),
                f"{schema.where} names a field ROW_FIELDS does not describe",
            )
        self.assertEqual(
            {field for schema in checks.SCHEMAS for field in schema.fields},
            set(checks.ROW_FIELDS),
            "ROW_FIELDS and the rosters disagree about the vocabulary",
        )
        # Registered once, adjacent to the two registration checks (#332 adds its own
        # section beside them and must not have to move this one).
        order = [check.name for check in checks.ORDER]
        self.assertEqual(order[order.index("registry") + 1], "row_schema")
        self.assertEqual(order[order.index("row_schema") + 1], "substrate")

    def test_a_declared_field_the_template_never_reads(self):
        """A field added to the roster with nothing rendering it is a finding.

        The registry-`timeout` failure one level up: there a ROW carried a key its
        template ignored; here the SCHEMA claims one, and the finding names both the
        field and the template.
        """
        original = checks.registration.SCHEMAS
        self.addCleanup(setattr, checks.registration, "SCHEMAS", original)
        registry, pivot = original
        checks.registration.SCHEMAS = (
            checks.RowSchema(
                where=registry.where,
                template=registry.template,
                label=registry.label,
                fields=registry.fields + ("timeout",),
            ),
            pivot,
        )
        lines = self.schema_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(
            lines[0].startswith("registry: clusters/home/app-registry.yaml spec.steps: "), lines[0]
        )
        self.assertIn("declares 'timeout', which this template never reads", lines[0])

    def test_a_kind_that_is_not_a_validator_is_a_finding(self):
        """A3: `kind` is the validator itself, so there is no string left to mistype.

        Before this the field's `kind` was a NAME that selected a branch in
        `value_problems`, and a one-character typo (`"gate_class"` for `"gate-class"`)
        matched no branch: `value_problems(schema, "edge", "machin")` returned `[]` and
        the gate read GREEN on a class no template classifies. Both halves are asserted
        here — the declaration is reported, and the silence that follows it is the very
        thing the finding names, which is why `value_problems` still returns [] rather
        than raising.
        """
        original = checks.ROW_FIELDS["edge"]
        self.addCleanup(checks.ROW_FIELDS.__setitem__, "edge", original)
        checks.ROW_FIELDS["edge"] = checks.RowField("gate_class", original.why, original.readers)

        lines = self.schema_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("schema: checks.ROW_FIELDS: "), lines[0])
        self.assertIn("'gate_class', which is not one of ROW_VALIDATORS", lines[0])
        # The silent half, stated: the typo no longer type-checks anything, and THAT is
        # what the finding above is for.
        self.assertEqual(checks.value_problems(checks.SCHEMAS[0], "edge", "machin"), [])

    def test_every_declared_kind_is_a_validator_in_the_vocabulary(self):
        """The structural half of A3: `kind` holds a callable, and ROW_VALIDATORS lists it."""
        for field, entry in checks.ROW_FIELDS.items():
            self.assertIn(entry.kind, checks.ROW_VALIDATORS, f"ROW_FIELDS[{field!r}].kind")

    def test_a_roster_naming_a_field_the_vocabulary_lacks_is_a_finding(self):
        """A4: `SCHEMAS` naming a field `ROW_FIELDS` does not describe must not traceback.

        The pre-push gate's contract is "findings out, never an exception": a malformed
        registration used to raise `KeyError` out of `row_schema` (the same shape in
        `value_problems`), so the one breakage that leaves a field unvalidated took the
        whole gate down with it instead of reporting itself.
        """
        original = checks.registration.SCHEMAS
        self.addCleanup(setattr, checks.registration, "SCHEMAS", original)
        registry, pivot = original
        checks.registration.SCHEMAS = (
            checks.RowSchema(
                where=registry.where,
                template=registry.template,
                label=registry.label,
                fields=registry.fields + ("mystery",),
            ),
            pivot,
        )
        lines = self.schema_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("registry: clusters/home/app-registry.yaml"), lines[0])
        self.assertIn("SCHEMAS declares 'mystery', which ROW_FIELDS does not describe", lines[0])
        # And the type-check path is tolerant for the same reason: no KeyError, no silence
        # that reads as a verdict.
        self.assertEqual(checks.value_problems(registry, "mystery", "anything"), [])

    def test_a_yaml_comment_naming_a_field_does_not_satisfy_it(self):
        """A6: a commented-out read is not a read — the inert field, by the back door.

        Reproduced on this fixture the way it was reproduced on the real tree: a real
        read in the registry's `namespace` template becomes a COMMENT
        (`# (was: << inputs | dig "timeout" "5m" >>)`, rendering nothing), `timeout`
        joins the roster, and a row carries `timeout: 30m`. With the comment counted as
        a read the gate is GREEN while the rendered Kustomization still says 5m —
        #331's probed failure, reintroduced by a comment. Both ResourceSets' templates
        are YAML block scalars inside a kustomize document, so neither reader sees one.
        """
        original = checks.registration.SCHEMAS
        self.addCleanup(setattr, checks.registration, "SCHEMAS", original)
        registry, pivot = original
        checks.registration.SCHEMAS = (
            checks.RowSchema(
                where=registry.where,
                template=registry.template,
                label=registry.label,
                fields=registry.fields + ("timeout",),
            ),
            pivot,
        )
        self.patch(
            "clusters/home/app-registry.yaml",
            "          labels:\n",
            "          labels:\n"
            '            # (was: << inputs | dig "timeout" "5m" >>)\n',
        )
        self.add_row_field(
            "clusters/home/app-registry.yaml",
            self.SPINE_ROW,
            "      timeout: 30m\n",
        )
        lines = self.schema_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("declares 'timeout', which this template never reads", lines[0])

    def test_a_real_template_read_still_satisfies_the_schema(self):
        """The other direction: the stripper must not eat the read it is looking for.

        The same patch as the case above, minus the `#` — a genuine `timeout` line in the
        registry's namespace step — leaves the schema satisfied and the row's `30m`
        type-checked. And a read that shares a line with a `#` inside a QUOTED scalar is
        still a read, which is why the stripper skips quoted scalars rather than cutting
        at the first `#` it meets.
        """
        original = checks.registration.SCHEMAS
        self.addCleanup(setattr, checks.registration, "SCHEMAS", original)
        registry, pivot = original
        checks.registration.SCHEMAS = (
            checks.RowSchema(
                where=registry.where,
                template=registry.template,
                label=registry.label,
                fields=registry.fields + ("timeout",),
            ),
            pivot,
        )
        self.patch(
            "clusters/home/app-registry.yaml",
            "          labels:\n",
            "          labels:\n"
            '            note: "a # b" # trailing\n'
            '            timeout: << inputs | dig "timeout" "5m" >>\n',
        )
        self.add_row_field(
            "clusters/home/app-registry.yaml",
            self.SPINE_ROW,
            "      timeout: 30m\n",
        )
        self.assertEqual(self.schema_lines(), [])
        # And the value is judged now that the field is really read.
        self.patch(
            "clusters/home/app-registry.yaml",
            "      timeout: 30m\n",
            "      timeout: 30min\n",
        )
        lines = self.schema_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("expected a Go duration", lines[0])

    def test_a_field_the_template_reads_but_the_schema_omits(self):
        """The other direction: a template cannot grow a field obligation silently.

        This is how a new field gets validated for free — the template reads it, so the
        schema must declare it, and once declared `value_problems` checks its type.
        """
        self.patch(
            "clusters/home/infra-pivot.yaml",
            '        dependsOn: << inputs | dig "deps" list | toJson >>',
            '        dependsOn: << inputs | dig "deps" list | toJson >>\n'
            '        retryInterval: << inputs | dig "retry" "10s" >>',
        )
        lines = self.schema_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("the template reads 'retry' but ROW_FIELDS does not describe it", lines[0])

    def test_an_external_citation_the_template_also_reads(self):
        """A field cannot be "read outside the template" and inside it at once."""
        self.patch(
            "clusters/home/app-registry.yaml",
            '            <<- range $k, $v := inputs | dig "extraNsLabels" (dict) >>',
            '            gate-class: << inputs.edge >>\n'
            '            <<- range $k, $v := inputs | dig "extraNsLabels" (dict) >>',
        )
        lines = self.schema_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("'edge' is declared read OUTSIDE the template", lines[0])

    def test_an_external_citation_naming_a_file_the_commit_lost(self):
        """A citation is a path, so it is checked — a moved reader must not stay cited."""
        self.delete("terraform/cloudflare/locals.tf")
        lines = self.schema_lines()
        # Both rosters cite it for `edge`, because both read the class: `edge` is the field
        # whose reader is neither template, and Terraform reads BOTH registries' rows. The
        # registry cites it once more for `enroll` (ADR-0047 D9), which is a row field and
        # an app row's: one citation per field per roster.
        self.assertEqual(len(lines), 3, lines)
        self.assertIn("declared read outside the template by terraform/cloudflare/locals.tf", lines[0])

    def test_an_external_citation_whose_file_no_longer_reads_the_field_is_stale(self):
        """C3: a citation is a READ, not a path — the cited file must mention the field.

        The check used to stop at "the file is tracked", so `edge` could cite
        `terraform/cloudflare/variables.tf` (present, and saying nothing about a Gate
        Class) and the citation would hold: the field would stay "read outside the
        template" on the strength of a file that does not read it. The cheap
        tightening is a substring: the field's name in the reader's text. It is not a
        parser — `edge` inside a comment would satisfy it — and the docstring says so;
        what it rules out is the citation that points at the wrong file.
        """
        original = checks.registration.ROW_FIELDS["edge"]
        self.addCleanup(
            setattr,
            checks.registration,
            "ROW_FIELDS",
            {**checks.registration.ROW_FIELDS, "edge": original},
        )
        checks.registration.ROW_FIELDS = {
            **checks.registration.ROW_FIELDS,
            "edge": checks.RowField(original.kind, original.why, readers=("terraform/cloudflare/variables.tf",)),
        }
        lines = self.schema_lines()
        self.assertEqual(len(lines), 2, lines)
        for line in lines:
            self.assertIn("terraform/cloudflare/variables.tf", line)
            self.assertIn("no longer mentions 'edge'", line)

    def test_the_real_tree_gains_no_finding_from_the_row_schemas(self):
        """The parity criterion, kept as a case now that the old code is gone (#331).

        The ticket asks for an empty diff against the pre-change implementation on the
        real tree: BOTH said nothing about this repository's rows, and this pins the
        half that stays meaningful — the schema describes the two templates as they
        stand, so a green tree keeps gaining nothing from check 1b.
        """
        snap = lintrepo.snapshot(REPO)
        self.assertEqual([f.msg for f in checks.row_schema(snap)], [])

    # -- "every row", derived ONCE (`all_rows`) ------------------------------

    def test_no_name_is_registered_by_both_resourcesets(self):
        """The fact `all_rows`' precedence rests on, pinned on the real tree.

        The registry row wins a collision, and the reason that rule is harmless is
        that there is none to win: both templates render one object per name into
        flux-system, so a name in both files is one Kustomization with two owners
        whatever this lint prefers. The day one appears this fails by name, and
        the precedence stops being an academic choice.
        """
        snap = lintrepo.snapshot(REPO)
        both = sorted(set(checks.rows(snap)) & {r["name"] for r in checks.pivot_rows(snap)})
        self.assertEqual(both, [], f"registered by BOTH ResourceSets: {both}")

    def test_a_row_is_every_registration_and_the_registry_row_wins(self):
        """One derivation for "all rows", with the precedence stated once.

        `pivot()` used to take the union of names, `registration_graph()` let the
        pivot row overwrite, `cloudflare_sets()` let the registry row win — three
        rules, one documented. `all_rows` is the one rule: registry wins, because
        that is the row the Gate Class is read from (check 4b, and check 18's
        comparison after it). Spine plus a pivot row named like the app.
        """
        self.patch(
            "clusters/home/infra-pivot.yaml",
            "    - name: edge\n      path: infrastructure/edge\n",
            "    - name: edge\n      path: infrastructure/edge\n"
            "    - name: spine\n      path: infrastructure/edge\n      edge: machine\n",
        )
        snap = self.snapshot()
        merged = checks.all_rows(snap)
        self.assertEqual(set(merged), {"authelia", "spine", "edge", "flux-webhook"})
        self.assertEqual(merged["spine"]["edge"], "sso", "the registry row wins")
        self.assertEqual(merged["spine"]["path"], "apps/spine")
        # The per-ResourceSet views are untouched — check 1 and check 4 read those.
        self.assertEqual(set(checks.rows(snap)), {"authelia", "spine"})
        self.assertIn("spine", {r["name"] for r in checks.pivot_rows(snap)})

    def test_deps_of_reads_a_dep_declared_by_either_resourceset(self):
        """`deps_of` sees both rows — it used to see the App Registry's alone."""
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

    # -- the three probed failures ------------------------------------------

    def test_a_misspelled_extraNsLabels_is_a_finding(self):
        """#331 probe 1: the privileged app's namespace lost its pod-security labels.

        The rendered Namespace silently lost all three `pod-security.kubernetes.io/*`
        labels because the template reads `extraNsLabels` and the row said
        `extraNsLabel`. Green before this check; now the row's inert key is named.
        """
        self.add_row_field(
            "clusters/home/app-registry.yaml",
            self.SPINE_ROW,
            "      extraNsLabel:\n        pod-security.kubernetes.io/enforce: privileged\n",
        )
        self.assert_only("registry")
        (finding,) = self.schema_findings()
        self.assertEqual(finding.check, "registry")
        self.assertIn("row 'spine' carries 'extraNsLabel'", finding.msg)
        self.assertIn("clusters/home/app-registry.yaml spec.steps", finding.msg)
        self.assertIn("never reads", finding.msg)

    def test_a_registry_row_declaring_its_own_timeout_is_a_finding(self):
        """#331 probe 2: `timeout: 30m` rendered 5m and nothing said so.

        The registry's `app` step hardcodes `timeout: 5m`, so a row-level `timeout` is
        inert — a caller who set it believed something untrue. The acceptance criterion
        allows either resolution (render it, or report it); reporting it keeps the
        template's constant authoritative.
        """
        self.add_row_field(
            "clusters/home/app-registry.yaml", self.SPINE_ROW, "      timeout: 30m\n"
        )
        self.assert_only("registry")
        (finding,) = self.schema_findings()
        self.assertIn("row 'spine' carries 'timeout'", finding.msg)
        self.assertIn("never reads", finding.msg)

    def test_a_pivot_row_with_a_misspelled_gate_class(self):
        """#331 probe 3: `edge: machin` on the pivot — validated nowhere before.

        `flux-webhook` is `edge: machine`, which is what keeps GitHub (a non-browser
        client) out of the zone WAF's challenge. The value check lived in the registry
        loop, so the pivot's copy of the field went unvalidated. The finding names the
        class set the value belongs to.
        """
        self.add_row_field(
            "clusters/home/infra-pivot.yaml", self.PIVOT_ROW, "      edge: machin\n"
        )
        self.assert_only("edge")
        (finding,) = self.schema_findings()
        self.assertIn("clusters/home/infra-pivot.yaml: row 'edge'", finding.msg)
        self.assertIn("not a Gate Class", finding.msg)
        for gate_class in gateclass.NAMES:
            self.assertIn(gate_class, finding.msg)

    # -- values, in both ResourceSets ---------------------------------------

    def test_a_registry_row_with_a_misspelled_gate_class(self):
        self.patch("clusters/home/app-registry.yaml", "      edge: sso", "      edge: so")
        # The value finding, plus 4b's "bypass with no classifying row": a value
        # outside the vocabulary classifies nothing. That cascade is the pre-#331
        # behaviour and is kept — this case pins that 1b ADDS the value finding.
        self.assertEqual(self.labels(), ["edge", "edge"])

    def test_a_dep_entry_that_is_a_bare_string(self):
        """`deps` entries are OBJECTS; the template renders them as Flux `dependsOn`."""
        self.patch(
            "clusters/home/app-registry.yaml",
            self.SPINE_ROW + "      deps:\n        - name: edge\n",
            self.SPINE_ROW + "      deps:\n        - edge\n",
        )
        # The shape finding, and nothing else: the checks that walk deps used to
        # crash on this shape (`TypeError`), which is why `dep_names` exists.
        self.assert_only("deps")
        (finding,) = self.schema_findings()
        self.assertIn("declares deps entry #1: 'edge' — not an object", finding.msg)

    def test_a_dep_entry_carrying_a_key_dependsOn_does_not_have(self):
        self.patch(
            "clusters/home/app-registry.yaml",
            "      deps:\n        - name: edge\n  steps:",
            "      deps:\n        - name: edge\n          retry: true\n  steps:",
        )
        self.assert_only("deps")

    def test_a_path_with_a_leading_dot_slash(self):
        """Both templates prefix `./`; a row carrying one renders `././apps/...`."""
        self.patch("clusters/home/app-registry.yaml", "      path: apps/spine", "      path: ./apps/spine")
        # The convention lives in 1b now, and check 1's own `!= apps/<name>` states the
        # same fact from the App Registry's side.
        self.assertEqual(self.labels(), ["registry", "registry"])

    def test_a_non_boolean_wait(self):
        self.add_row_field(
            "clusters/home/infra-pivot.yaml", self.PIVOT_ROW, '      wait: "no"\n'
        )
        # Quoted, so it stays a STRING — unquoted `no` is YAML 1.1's false, and a
        # string here renders into a field Flux types as bool.
        self.assert_only("pivot")

    def test_a_timeout_that_is_not_a_duration(self):
        self.add_row_field(
            "clusters/home/infra-pivot.yaml", self.PIVOT_ROW, "      timeout: 30\n"
        )
        self.assert_only("pivot")

    def test_extraNsLabels_with_a_nested_value(self):
        """A nested label value renders as `map[...]`, which the API server rejects."""
        self.add_row_field(
            "clusters/home/app-registry.yaml",
            self.SPINE_ROW,
            "      extraNsLabels:\n        pod-security.kubernetes.io/enforce:\n          nested: map\n",
        )
        self.assert_only("registry")

    def test_extraNsLabels_overriding_a_prune_marker(self):
        """The row's labels are ranged in AFTER the markers, so a row can re-arm prune.

        Check 11 reads the template's literal lines and cannot see an override; this is
        the one place that override is visible offline.
        """
        self.add_row_field(
            "clusters/home/app-registry.yaml",
            self.SPINE_ROW,
            "      extraNsLabels:\n        kustomize.toolkit.fluxcd.io/prune: enabled\n",
        )
        self.assert_only("registry")

    def test_the_retired_profile_key_is_reported_wherever_it_appears(self):
        """The tombstone is data now (RETIRED_FIELDS), and it applies to the pivot too."""
        self.add_row_field(
            "clusters/home/infra-pivot.yaml", self.PIVOT_ROW, "      profile: gpu\n"
        )
        self.assert_only("profile")
        (finding,) = self.schema_findings()
        self.assertIn("`profile` is retired (#217", finding.msg)

    def test_a_row_omitting_a_field_its_template_cannot_default(self):
        """Requiredness is derived, not declared: no `dig` default means the row needs it.

        The operator renders templates with `missingkey=error`, so a row that omits
        `path` fails the whole ResourceSet render — in-cluster, with a Go template error
        naming no row. Here it names the row.
        """
        self.patch(
            "clusters/home/app-registry.yaml",
            "    - name: spine\n      path: apps/spine\n      edge: sso\n",
            "    - name: spine\n      edge: sso\n",
        )
        lines = self.schema_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("row 'spine' declares no 'path'", lines[0])
        self.assertIn("missingkey=error", lines[0])

    def test_a_misspelled_key_names_the_field_it_probably_meant(self):
        """The finding carries a suggestion when one is that close.

        The ticket's first probe is a one-letter typo on a long key; `difflib` on the
        declared vocabulary turns "a finding" into "this word, with one letter too
        few", which is the difference between a reader checking their row and a reader
        grepping the template.
        """
        self.add_row_field(
            "clusters/home/app-registry.yaml",
            self.SPINE_ROW,
            "      extraNsLabel:\n        pod-security.kubernetes.io/enforce: privileged\n",
        )
        (finding,) = self.schema_findings()
        self.assertIn("Did you mean 'extraNsLabels'?", finding.msg)

    # -- the row-field rule (ADR-0047 D9): `enroll` is legal on `native` only ------

    NATIVE_ROW = "    - name: authelia\n      path: apps/authelia\n      edge: native\n"

    def test_enroll_true_on_a_native_row_is_the_legal_combination(self):
        """The control: the ONE class whose cell says `enroll?` may carry the field.

        `enroll` renders nothing in Kubernetes — Terraform reads it (the citation check
        above requires `terraform/cloudflare/locals.tf` to mention it) — so a legal row is
        green here and the row's name lands in `local.enrolled_hosts`. (Non-IdP row: `authelia`
        is `native` too but cannot enroll.)
        """
        self.patch(
            "clusters/home/app-registry.yaml",
            self.SPINE_ROW,
            "    - name: tv\n      path: apps/tv\n      edge: native\n      enroll: true\n      deps:\n        - name: edge\n"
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
              hostnames: ["tv.example.com"]
              rules:
                - backendRefs:
                    - name: tv
                      port: 8080
            """,
        )
        self.patch(
            "apps/authelia/configmap.yaml",
            "            - 'spine.example.com'\n",
            "            - 'spine.example.com'\n            - 'tv.example.com'\n",
        )
        self.assertEqual(self.schema_lines(), [])
        self.assertEqual(self.labels(), [])

    def test_enroll_true_on_a_row_that_is_not_native(self):
        """ADR-0047 D9: `gated`/`sso` already have a browser gate and `machine` has no human.

        The finding is the Gate Class's (`edge`), because the rule is one the TABLE states:
        the row asks the enrollment gate for a name whose class says it may not have one.
        Terraform reads the row FIELD and not the class, so without this check the name
        would sit on `enrolled_hosts` while the table said `none`.
        """
        self.add_row_field(
            "clusters/home/app-registry.yaml", self.SPINE_ROW, "      enroll: true\n"
        )
        self.assert_only("edge")
        (finding,) = self.schema_findings()
        self.assertIn("row 'spine'", finding.msg)
        self.assertIn("enroll: true", finding.msg)
        self.assertIn("edge: 'sso'", finding.msg)
        self.assertIn("native", finding.msg)

    def test_enroll_false_is_not_a_way_to_say_no(self):
        """Absent is the field's only "no": a `false` reads as a decision that is not taken."""
        self.add_row_field(
            "clusters/home/app-registry.yaml", self.NATIVE_ROW, "      enroll: false\n"
        )
        self.assert_only("registry")
        (finding,) = self.schema_findings()
        self.assertIn("declares enroll: False", finding.msg)

    def test_enroll_that_is_not_a_boolean(self):
        self.add_row_field(
            "clusters/home/app-registry.yaml", self.NATIVE_ROW, "      enroll: \"true\"\n"
        )
        self.assert_only("registry")

    def test_enroll_on_a_pivot_row_names_the_registration_it_belongs_to(self):
        """The enrollment surface is a route hostname's gate, so the field is an APP row's."""
        self.add_row_field(
            "clusters/home/infra-pivot.yaml", self.PIVOT_ROW, "      enroll: true\n"
        )
        self.assert_only("pivot")
        (finding,) = self.schema_findings()
        self.assertIn("is a field of the registry rows", finding.msg)

    def test_enroll_on_a_pivot_row_is_ONE_finding_whatever_its_class(self):
        """One mistake, one finding: `enroll` is not a pivot field, so the unknown-key rule owns it.

        The row-field rule the class table states would ALSO fire on a pivot row carrying
        `edge: machine` + `enroll: true` — two findings for one key, one of them describing a
        field the roster never accepted. The unknown-key finding is the honest one (it names
        where the field belongs), so the class rule declines on a schema that does not declare
        the field at all.
        """
        self.patch(
            "clusters/home/infra-pivot.yaml",
            "    - name: flux-webhook\n      path: infrastructure/flux-webhook\n      edge: machine\n",
            "    - name: flux-webhook\n      path: infrastructure/flux-webhook\n"
            "      edge: machine\n      enroll: true\n",
        )
        self.assert_only("pivot")
        (finding,) = self.schema_findings()
        self.assertIn("carries 'enroll'", finding.msg)
        self.assertIn("is a field of the registry rows", finding.msg)

    def test_a_row_that_opts_in_must_serve_a_hostname(self):
        """An opted-in row with no route contributes NOTHING, which is fail-open.

        `local.enrolled_hosts` (terraform/cloudflare/locals.tf) is built from the route files
        whose directory is named after the row, so an app with no `apps/<name>/httproute.yaml`
        puts no name on the enrollment gate: the row says the host is closed while it stays
        EDGE-OPEN. Check 18 compares `locals.tf` with served routes, so the row interface is
        where an unrouted opt-in has to be rejected.
        """
        self.patch(
            "clusters/home/app-registry.yaml",
            self.SPINE_ROW,
            "    - name: tv\n      path: apps/tv\n      edge: native\n      enroll: true\n      deps:\n        - name: edge\n"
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
            """,
        )
        (finding,) = self.schema_findings()
        self.assertEqual(finding.check, "edge")
        self.assertIn("row 'tv'", finding.msg)
        self.assertIn("apps/tv/httproute.yaml", finding.msg)
        self.assertIn("EDGE-OPEN", finding.msg)

    def test_authelia_cannot_enroll(self):
        """ADR-0047 D3/D6: the IdP row is `native` and may never carry `enroll: true`."""
        self.add_row_field("clusters/home/app-registry.yaml", self.NATIVE_ROW, "      enroll: true\n")
        (finding,) = self.schema_findings()
        self.assertEqual(finding.check, "edge")
        self.assertIn("authelia", finding.msg)
        self.assertIn("redirect loop", finding.msg)

    def test_a_row_that_is_not_a_mapping(self):
        """A malformed row is ONE finding, not a traceback out of the pre-push gate."""
        self.patch(
            "clusters/home/app-registry.yaml",
            "    - name: spine\n      path: apps/spine\n",
            "    - path: apps/spine\n",
        )
        # The row shape finding (1b), then check 1's "apps/spine has no row" and the
        # lost Gate Class seen from each side — route_class's [route] and gate_bypass's
        # [edge].
        self.assertEqual(self.labels(), ["edge", "registry", "registry", "route"])
        (finding,) = self.schema_findings()
        # The row index is the one in the FILE (row #2 — authelia is #1), which is what
        # a reader counts.
        self.assertIn("input row #2 is", finding.msg)
        self.assertIn("not a mapping with a `name`", finding.msg)


class RegistrationGraphTest(FixtureTree):
    """4d. The deps graph must be a DAG, and a cycle names its path (#332).

    A row's `deps` is the only thing that orders a deploy: the ResourceSet templates
    render it into `spec.dependsOn`, so Flux applies the graph in that order and
    health-checks between steps. Check 4 cannot judge the graph's SHAPE — it asserts
    every dep RESOLVES, and a cycle resolves perfectly (probed: `moviepilot` added to
    `jellyfin`'s deps leaves both sides resolving, and the failure only appears
    in-cluster as two Kustomizations each waiting for the other to become Ready).

    These cases live in their own class rather than extending `LintCheckTest`: one case
    per loop SHAPE, all four of them spanning the two ResourceSets differently, and
    each asserts the exact PATH the finding names — a bare "cycle in the graph" would
    send a reader hunting through every row.

    Anchors: the spine's two dep lists (`authelia`/`spine` → `edge` in the registry, one
    bare `edge` row in the pivot) and `infra_row()`, which appends a whole row plus the
    ConfigMap build root it points at — a loop needs rows that RESOLVE, or check 4
    reports the dangling dep instead and the case stops being about shape.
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
            "      deps:\n        - name: edge\n    - name: spine",
            "      deps:\n        - name: edge\n        - name: spine\n    - name: spine",
        )
        self.patch(
            "clusters/home/app-registry.yaml",
            "      edge: sso\n      deps:\n        - name: edge\n",
            "      edge: sso\n      deps:\n        - name: edge\n        - name: authelia\n",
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

    def test_a_self_dependency_names_its_path(self):
        self.patch(
            "clusters/home/app-registry.yaml",
            "      edge: sso\n      deps:\n        - name: edge\n",
            "      edge: sso\n      deps:\n        - name: edge\n        - name: spine\n",
        )
        self.assertEqual(self.labels(), ["deps"])
        self.assertEqual(len(self.cycle_lines()), 1, self.cycle_lines())
        self.assertIn("cycle: spine → spine", self.cycle_lines()[0])

    def test_the_same_loop_prints_the_same_path_from_either_end(self):
        """Rotation: `b → a → b` and `a → b → a` are one cycle, not two findings.

        The walk enters a loop wherever the depth-first order reaches it first, which
        depends on unrelated rows; rotating the path to its alphabetically first row
        is what makes two runs of the same damage print the same line.
        """
        self.infra_row("zeta", ["alpha"])
        self.infra_row("alpha", ["zeta"])
        self.assertEqual(len(self.cycle_lines()), 1, self.cycle_lines())
        self.assertIn("cycle: alpha → zeta → alpha", self.cycle_lines()[0])

    def test_a_component_with_several_loops_reports_once(self):
        """Three rows, two simple cycles, ONE finding — they are one repair.

        alpha → beta → alpha and alpha → gamma → alpha are distinct cycles through the
        same three rows, so this is one strongly connected component; enumerating the
        simple cycles would print the same advice twice and grow combinatorially with
        the size of a real tangle.
        """
        self.infra_row("alpha", ["beta", "gamma"])
        self.infra_row("beta", ["alpha"])
        self.infra_row("gamma", ["alpha"])
        self.assertEqual(self.labels(), ["deps"])
        self.assertEqual(len(self.cycle_lines()), 1, self.cycle_lines())
        self.assertIn("cycle: alpha → beta → alpha", self.cycle_lines()[0])

    def test_two_unrelated_loops_are_two_findings(self):
        """Two separate tangles, both named — fixing one must not hide the other."""
        self.infra_row("alpha", ["beta"])
        self.infra_row("beta", ["alpha"])
        self.infra_row("zeta", ["zeta"])
        self.assertEqual(self.labels(), ["deps", "deps"])
        self.assertEqual(
            [m.split(" — ")[0] for m in self.cycle_lines()],
            ["cycle: alpha → beta → alpha", "cycle: zeta → zeta"],
        )


class CloudflareEdgeTest(FixtureTree):
    """Check 18: Terraform's Cloudflare sets against the rows and the routes (#333).

    The spine's Cloudflare side is the REAL derivation reduced to two owners:
    `authelia` is `native` (WAF skip, no Access application) and `spine` is `sso`
    (Access application, no skip), plus one hand-written non-HTTP exception in
    both sets — the `router-ssh` shape. Each case below changes exactly one thing
    in `terraform/cloudflare/locals.tf` or in a row, and asserts the EXACT list of
    finding labels, so a case cannot pass by firing somebody else's check.

    No case runs terraform: reading the root is the whole point of the check (a
    `terraform plan` needs credentials and a network, and this must fail in a
    pre-push hook on a laptop), so every case is offline by construction.

    Anchors: the `locals` attributes themselves (`gated_hosts`, `bypass_hosts`,
    `bypass_host_list`, the two `extra_*` sets) and the one class filter each derivation
    applies — patched by their own text, because the point of a case is usually that
    the EXPRESSION changed, not that a name disappeared. `zone_name`'s default in
    `variables.tf` is the other anchor: every hostname here is written with
    `${var.zone_name}` spliced in, so a renamed zone moves all of them at once.
    """

    spine = SPINE

    def test_the_spine_alone_is_green(self):
        """The control, and the negative half of every case below."""
        self.assertEqual(self.messages(), [])

    def test_a_route_bearing_pivot_row_with_no_gate_class(self):
        """Absence, which is nobody else's question — as distinct from a typo.

        An out-of-vocabulary `edge:` is check 1b's finding, in one place, for both
        ResourceSets (`RowSchemaTest.test_a_pivot_row_with_a_misspelled_gate_class`);
        re-asserting it here would be the second finding for one typo this check was
        written to avoid. A MISSING class is a different mistake and nothing else
        reports it: `route_class` asks an App Registry row for the field, 1b requires only
        what a template reads, and a class-less row drops out of BOTH Cloudflare
        surfaces — Terraform reads the rows into `gate_class` with an empty default,
        so the name lands on the ACCESS side of the complement filter.
        """
        self.patch(
            "clusters/home/infra-pivot.yaml",
            "      edge: machine\n",
            "",
        )
        self.assert_only("edge")
        self.assertIn("flux-webhook", self.messages()[0])
        self.assertIn("declares no `edge:` Gate Class", self.messages()[0])
        self.assertIn("flux-webhook.example.com", self.messages()[0])

    def test_a_pivot_row_with_no_gate_class_and_no_route_is_green(self):
        """The negative half: `infrastructure/edge` is such a row, in the spine.

        The staged window that measures the edge serves one scratch route, so a class
        there would gate a name nothing is meant to see — the row's own comment says
        so, and this is the case that keeps the rule above from accusing it.
        """
        self.assertEqual(self.messages(), [])

    def test_the_surface_a_class_requests_is_the_tables_waf_column(self):
        """`requested_by` is the row → surface mapping, ONE cell away from the table.

        Every case below compares a set this function built, so until now an edit to it was
        caught 119 cases later, in a message about a hostname — or, worse, not caught at
        all if the two edits cancelled out. Written out for all four rows, so the failure
        lands here and names `requested_by`.

        The column it reads is `waf_skip`, NOT `ext_auth`: `gated` and `sso` both ask for an
        Access application and differ only in who signs in, so "bypass ⇒ WAF skip" — the
        plausible-looking edit — is exactly what this pins out. The last two assertions are
        the same fact from the table's side: the two Cloudflare columns are complements,
        and the requested surface is the one the row asks FOR (never both, never neither).
        """
        want = {
            "gated": cfmodel.Surface.ACCESS_APPLICATION,
            "sso": cfmodel.Surface.ACCESS_APPLICATION,
            "native": cfmodel.Surface.WAF_SKIP,
            "machine": cfmodel.Surface.WAF_SKIP,
        }
        self.assertEqual({row.name: checks.requested_by(row) for row in gateclass.ROWS}, want)
        for row in gateclass.ROWS:
            self.assertIs(
                checks.requested_by(row) is cfmodel.Surface.WAF_SKIP,
                row.waf_skip,
                row.name,
            )
            self.assertIs(
                checks.requested_by(row) is cfmodel.Surface.ACCESS_APPLICATION,
                row.access_app,
                row.name,
            )

    def test_a_hostname_terraform_gates_that_the_rows_do_not(self):
        """A hand-written name inside `gated_hosts` — the shape this check forbids.

        Terraform's set has it, the derivation from the rows does not: an Access
        application would appear in front of a name no row classifies gated, and
        nothing else in the report would say so.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            "  gated_hosts = setunion(\n",
            '  gated_hosts = setunion(\n            toset(["ghost.${var.zone_name}"]),\n',
        )
        self.assert_only("edge")
        self.assertIn("ghost.example.com", self.messages()[0])

    def test_a_hostname_the_rows_gate_that_terraform_drops(self):
        """The other direction: the rows say gated, Terraform gates nothing.

        `sso` added to the exclusion list makes every `sso` name edge-OPEN while
        its row still says the Edge Gate applies — the polarity ADR-0020
        inverted, back, and invisible to any local probe (the edge is only in the
        path from outside).
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            '      if !contains(["native", "machine"], lookup(local.gate_class, owner, "")',
            '      if !contains(["native", "machine", "sso"], lookup(local.gate_class, owner, "")',
        )
        self.assert_only("edge")
        self.assertIn("spine.example.com", self.messages()[0])
        self.assertIn("EDGE-OPEN", self.messages()[0])

    def test_a_waf_exempt_hostname_nothing_accounts_for(self):
        """A literal in the enforced WAF expression: no row, no exception set.

        The retired hand-kept allowlist's disease, one file over: a name exempt
        from the zone's geo challenge because somebody typed it there, with
        nothing in the rows to keep it honest.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            "  bypass_host_list = sort(tolist(setunion(local.bypass_hosts, local.extra_bypass_hosts)))",
            '  bypass_host_list = sort(tolist(setunion(local.bypass_hosts, local.extra_bypass_hosts, toset(["ghost.${var.zone_name}"]))))',
        )
        self.assert_only("edge")
        self.assertIn("ghost.example.com", self.messages()[0])

    def test_a_non_http_tunnel_origin_is_a_legitimate_exception(self):
        """AC4: the hand-written sets are INPUTS to the derivation, not drift.

        A name with no row and no route — the `router-ssh` shape — is added to
        both sets and the gate stays green. This is the case that stops the check
        from being an accusation against every exception a future reader adds.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            '  extra_gated_hosts  = toset(["router-ssh.${var.zone_name}"])',
            '  extra_gated_hosts  = toset(["router-ssh.${var.zone_name}", "truenas-ssh.${var.zone_name}"])',
        )
        self.patch(
            "terraform/cloudflare/locals.tf",
            '  extra_bypass_hosts = toset(["router-ssh.${var.zone_name}"])',
            '  extra_bypass_hosts = toset(["router-ssh.${var.zone_name}", "truenas-ssh.${var.zone_name}"])',
        )
        self.assertEqual(self.messages(), [])

    def test_an_exception_that_contradicts_a_row_is_a_finding(self):
        """The other half of AC4: a name that DISAGREES with the rows.

        `spine` is `sso`, so the Edge Gate applies to it and the WAF must still
        challenge it. Exempting it by hand is the retired per-name list wearing a
        different hat, and it is exactly what a reader cannot see by looking at
        either file alone.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            '  extra_bypass_hosts = toset(["router-ssh.${var.zone_name}"])',
            '  extra_bypass_hosts = toset(["router-ssh.${var.zone_name}", "spine.${var.zone_name}"])',
        )
        self.assert_only("edge")
        self.assertIn("spine.example.com", self.messages()[0])

    def test_the_skip_class_filter_must_be_the_one_the_rows_agree_with(self):
        """AC3 read literally: a class added to the WAF-exempt filter.

        Exempting `sso` from the zone WAF is not a narrative choice — an `sso`
        name still authenticates at the Edge Gate, and a browser can answer the
        challenge, so skipping it removes a gate rather than an obstruction.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            '    if contains(["native", "machine"], lookup(local.gate_class, owner, ""))',
            '    if contains(["native", "machine", "sso"], lookup(local.gate_class, owner, ""))',
        )
        self.assert_only("edge")
        self.assertIn("spine.example.com", self.messages()[0])
        self.assertIn("exempt it from the zone WAF", self.messages()[0])

    def test_the_access_filter_is_the_complement_of_the_waf_filter(self):
        """The polarity itself: gating the class the WAF already skips.

        `gated_hosts` is `!contains([...])` on purpose (ADR-0020 §9). Dropping
        the `!` gates the very names the other surface exempts, and every
        native/machine name then sits behind a browser login it deliberately
        does not have.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            '      if !contains(["native", "machine"], lookup(local.gate_class, owner, ""))',
            '      if contains(["native", "machine"], lookup(local.gate_class, owner, ""))',
        )
        messages = self.messages()
        # The polarity itself, and then every name the inverted filter moves: the
        # two native/machine hosts gain an Access application they must not have,
        # and the `sso` one loses the gate its row says it has.
        self.assertEqual(len(messages), 4, messages)
        self.assertEqual(self.labels(), ["edge"] * 4)
        self.assertTrue(messages[0].startswith("terraform/cloudflare/locals.tf: `gated_hosts`'s class filter is not negated"), messages[0])
        for host, phrase in (
            ("authelia.example.com", "put an Access application in front of it"),
            ("flux-webhook.example.com", "put an Access application in front of it"),
            ("spine.example.com", "EDGE-OPEN"),
        ):
            self.assertTrue(
                any(m.startswith(host) and phrase in m for m in messages), (host, messages)
            )

    def test_a_machine_name_losing_the_waf_skip_is_the_measured_outage(self):
        """The reverse direction of AC3, and the exact 2026-10-30 failure.

        The skip filter narrowed to `native` alone leaves the `machine` class
        challenged: GitHub's webhook POST answered `403` with `Cf-Mitigated:
        challenge` for every delivery, which is why the WAF rule exists at all.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            '    if contains(["native", "machine"], lookup(local.gate_class, owner, ""))',
            '    if contains(["native"], lookup(local.gate_class, owner, ""))',
        )
        self.assert_only("edge")
        self.assertIn("flux-webhook.example.com", self.messages()[0])
        self.assertIn("CHALLENGE", self.messages()[0])

    def test_a_wildcard_in_an_exception_set_is_the_retired_wildcard_gate(self):
        """A `*.` entry exempts (or gates) the whole zone, Cloudflare-edge names included.

        That is the object ADR-0020 retired on 2026-10-30: it caught workers and
        R2 custom domains this repo has no say over, and no derivation could
        reach them. An exception set is a list of origins, never a suffix.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            '  extra_bypass_hosts = toset(["router-ssh.${var.zone_name}"])',
            '  extra_bypass_hosts = toset(["router-ssh.${var.zone_name}", "*.${var.zone_name}"])',
        )
        self.assert_only("edge")
        self.assertIn("wildcard", self.messages()[0])
        self.assertIn("*.example.com", self.messages()[0])

    def test_a_heredoc_the_reader_cannot_attribute_is_a_finding(self):
        """Shape drift, not a guess: an indented heredoc is outside the reader.

        The reader accepts multi-line expressions (a `locals` block is made of
        them) and refuses everything else by name, so a value it cannot attribute
        disables the comparison with a finding rather than comparing against a
        partly-read derivation.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            "  repo = \"${path.module}/../..\"",
            "  repo = <<-EOT\n    ${path.module}/../..\n  EOT",
        )
        self.assert_only("edge")
        self.assertIn("not a shape this reader can attribute", self.messages()[0])

    def test_an_extra_hostname_outside_the_zone_is_a_finding(self):
        """A typo in an exception set, caught before an apply reads it as a no-op.

        A hostname the tunnel does not serve is not an exception — it is a
        misspelling that exempts nothing, in a file whose only reader is a plan
        diff.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            '  extra_bypass_hosts = toset(["router-ssh.${var.zone_name}"])',
            '  extra_bypass_hosts = toset(["router-ssh.${var.zone_name}", "geodata.raenzo.co"])',
        )
        self.assert_only("edge")
        self.assertIn("geodata.raenzo.co", self.messages()[0])

    def test_the_waf_expression_must_include_the_exception_set(self):
        """A surface that forgets its exceptions is the outage this set prevents.

        `bypass_host_list` is what `waf.tf` renders; a version that unions only
        `local.bypass_hosts` skips nothing for `router-ssh`, and `cloudflared
        access ssh` cannot answer a Managed Challenge.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            "  bypass_host_list = sort(tolist(setunion(local.bypass_hosts, local.extra_bypass_hosts)))",
            "  bypass_host_list = sort(tolist(local.bypass_hosts))",
        )
        self.assert_only("edge")
        self.assertIn("extra_bypass_hosts", self.messages()[0])

    def test_the_derivation_must_read_the_rows_and_the_routes(self):
        """Provenance: the reconstruction assumes the HCL reads the same inputs.

        Two things are modelled rather than executed — applying the class filter
        to the rows, and reading hostnames off the routes keyed by owner. If the
        root stops reading them, the model is describing a derivation that no
        longer exists, so the inputs are asserted rather than assumed.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            '"${local.repo}/apps", "*/httproute.yaml"',
            '"${local.repo}/apps", "*/routes.yaml"',
        )
        self.assert_only("edge")
        self.assertIn("app_hosts", self.messages()[0])

    def test_an_unreadable_exception_set_is_a_finding_not_an_empty_set(self):
        """Shape drift fails LOUD: comparing against a phantom empty set is the trap.

        An interpolation this reader cannot resolve is reported, because treating
        it as "no exceptions" would accuse every correct route-derived name of
        inverting the class — the empty-set trap check 17 warns about.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            '  extra_bypass_hosts = toset(["router-ssh.${var.zone_name}"])',
            '  extra_bypass_hosts = toset(["router-ssh.${var.other_name}"])',
        )
        self.assert_only("edge")
        self.assertIn("${var.other_name}", self.messages()[0])

    def test_an_exception_set_built_from_a_variable_is_a_finding_not_empty(self):
        """A7: an expression with NO literals yielded an empty exception set — silently.

        The reader collected string literals, so `toset(var.tunnel_exceptions)` read
        as "no exceptions" and the check compared nothing. Reproduced on the real
        tree: the variable's DEFAULT named an `sso` row's hostname, the WAF skip
        for it was hand-written by that route, and the gate was GREEN — precisely
        the second-opinion-about-a-row finding this check exists to file. The
        docstring's promise is that an unreadable construct is reported as shape
        drift, never read as an empty set; a set with no literal IS unreadable.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            '  extra_bypass_hosts = toset(["router-ssh.${var.zone_name}"])',
            "  extra_bypass_hosts = toset(var.tunnel_exceptions)",
        )
        self.patch(
            "terraform/cloudflare/variables.tf",
            'variable "zone_name" {',
            'variable "tunnel_exceptions" {\n'
            "  type        = set(string)\n"
            '  default     = ["spine.example.com"]\n'
            "}\n\n"
            'variable "zone_name" {',
        )
        self.assert_only("edge")
        self.assertIn("extra_bypass_hosts", self.messages()[0])
        self.assertIn("var.tunnel_exceptions", self.messages()[0])
        self.assertIn("not modelled", self.messages()[0])

    def test_an_exception_set_partly_built_from_a_variable_names_what_it_could_not_read(self):
        """A7, the partial case: the literals beside the unreadable piece are not enough.

        `setunion(toset([…]), var.more)` still yields the two literals, so the old
        reader took them and moved on — `var.more` unchecked, its members (which the
        review's reproduction loaded with an `sso` name) never compared. The finding
        has to say WHICH piece it could not read, because the literals are right
        there in the file and a reader would otherwise assume they were the set.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            '  extra_bypass_hosts = toset(["router-ssh.${var.zone_name}"])',
            '  extra_bypass_hosts = setunion(toset(["router-ssh.${var.zone_name}"]), var.more)',
        )
        self.assert_only("edge")
        self.assertIn("extra_bypass_hosts", self.messages()[0])
        self.assertIn("var.more", self.messages()[0])

    def test_a_cloudflare_file_the_index_lacks_is_cannot_run(self):
        """Absence is "I could not look", not "the repo is wrong" (#330's rule).

        The root is scoped through `EXTRA_GLOBS`, so a file that is not staged is
        `CannotRun` — the same answer check 17 gets for its node table, and the
        reason this check cannot silently compare against an empty set.
        """
        self.delete("terraform/cloudflare/locals.tf")
        with self.assertRaises(lintrepo.CannotRun) as caught:
            for check in checks.ORDER:
                check.fn(self.snapshot())
        self.assertEqual(caught.exception.where, "terraform/cloudflare/locals.tf")
        self.assertIn("not tracked", str(caught.exception))

    def test_the_zone_is_read_from_the_variables_file(self):
        """`${var.zone_name}` is expanded from its own default, like check 17.

        The exception sets are written with the zone spliced in, so a renamed
        zone must move every hostname here — read from the same file Terraform
        reads, never guessed.
        """
        self.patch(
            "terraform/cloudflare/variables.tf",
            'default     = "example.com"',
            'default     = "example.net"',
        )
        # Adopted apex redirect rule in enroll.tf also carries the literal zone name.
        self.patch(
            "terraform/cloudflare/enroll.tf",
            'www.example.com',
            'www.example.net',
        )
        self.assertEqual(self.messages(), [])

    # -- how the sets are COMPOSED (#333 review, A8) -----------------------
    # The two enforced sets are each a composition: `bypass_host_list` is the
    # route-derived skip set UNION the hand-written exceptions, and `gated_hosts`
    # is the complement-filtered route set UNION its exceptions. `TF_DERIVATION`
    # only asserted that the references still APPEAR in each expression, so a
    # set operator could be swapped under it with the gate green: `setunion` →
    # `setsubtract` on `gated_hosts` silently DROPS every exception from the Access
    # surface (`router-ssh` loses its application), and `setunion` →
    # `setintersection` on `bypass_host_list` leaves it as the intersection of a
    # route-derived set with a non-route exception set — the EMPTY set — so every
    # native/machine name loses the WAF skip, which is the 2026-10-30 outage
    # arrived at by editing an operator instead of a filter. Both reproduced on the
    # real `locals.tf` with the lint green. The composition is now MODELLED, and
    # an operator outside the model is a finding in the same words every time.

    def test_a_union_that_subtracts_the_exceptions_from_the_access_set_is_a_finding(self):
        """A8, the Access surface: `setunion(..., local.extra_gated_hosts)` → `setsubtract`.

        Every token `TF_DERIVATION` names is still there, so the provenance check
        passes; only the OPERATOR changed, and with it the meaning: `router-ssh`
        leaves the Access surface and `cloudflared access ssh` stops logging in.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            "  gated_hosts = setunion(\n",
            "  gated_hosts = setsubtract(\n",
        )
        self.assert_only("edge")
        self.assertIn("`gated_hosts`", self.messages()[0])
        self.assertIn("this shape is not modelled", self.messages()[0])
        self.assertIn("setsubtract", self.messages()[0])

    def test_an_intersection_instead_of_a_union_on_the_waf_skip_is_a_finding(self):
        """A8, the WAF surface: `bypass_host_list`'s `setunion` → `setintersection`.

        The intersection of a route-derived set with an exception set that holds
        no route name is empty, so every native/machine hostname is challenged —
        and `TF_DERIVATION` was content, because both references are still named.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            "  bypass_host_list = sort(tolist(setunion(local.bypass_hosts, local.extra_bypass_hosts)))",
            "  bypass_host_list = sort(tolist(setintersection(local.bypass_hosts, local.extra_bypass_hosts)))",
        )
        self.assert_only("edge")
        self.assertIn("`bypass_host_list`", self.messages()[0])
        self.assertIn("this shape is not modelled", self.messages()[0])
        self.assertIn("setintersection", self.messages()[0])

    def test_a_reversed_class_filter_in_the_route_comprehension_is_a_finding(self):
        """A8, the filter inside `bypass_hosts`: `contains` → `!contains`.

        The polarity is a PARAMETER of the modelled shape — both directions are
        structure the check reads — so this is judged by the comparison rather than
        refused: the polarity finding names the surface, and every native/machine
        host then reports that Terraform would challenge it. What the model adds is
        that the polarity is read from the comprehension AS WRITTEN, structurally,
        instead of scraped off the whole attribute's text.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            '    if contains(["native", "machine"], lookup(local.gate_class, owner, ""))',
            '    if !contains(["native", "machine"], lookup(local.gate_class, owner, ""))',
        )
        messages = self.messages()
        self.assertTrue(
            messages[0].startswith("terraform/cloudflare/locals.tf: `bypass_hosts`'s class filter is negated"),
            messages[0],
        )
        self.assertIn("bypass_hosts KEEPS its native/machine classes", messages[0])
        for host in ("authelia.example.com", "flux-webhook.example.com"):
            self.assertTrue(any(m.startswith(host) and "CHALLENGE" in m for m in messages), (host, messages))

    def model(self) -> "cfmodel.CfModel":
        """This fixture's derivation, read by the module the check now calls.

        The zone is the fixture's own default, and the locals text is the file as
        written — comments included, because stripping them is the model's first act.
        """
        snap = self.snapshot()
        return cfmodel.read(
            snap.read_text(snap.abs("terraform/cloudflare/locals.tf")),
            snap.read_text(snap.abs("terraform/cloudflare/variables.tf")),
            snap.read_text(snap.abs("terraform/cloudflare/enroll.tf")),
        )

    def test_a_route_comprehension_filtered_on_something_else_is_a_finding(self):
        """A8: the comprehension's `if` must place a route under its ROW.

        `lookup(local.gate_class, owner, "")` is what places a route under a row; a
        filter that does not read it derives a set from the routes alone, and the
        class of each row stops mattering on that surface. The model marks the set
        unmodelled — so the comparison places no host on a surface nobody can read —
        and that is the ONE finding for the edit: the token-provenance entry that
        used to restate it is gone (#404), because the composition refuses the shape
        structurally and strictly stronger. Asserted on the model as well as the
        report, so the case cannot pass by the finding alone while the comparison
        still guesses.
        """
        self.patch(
            "terraform/cloudflare/locals.tf",
            '    if contains(["native", "machine"], lookup(local.gate_class, owner, ""))',
            '    if length(hosts) > 0',
        )
        self.assert_only("edge")
        self.assertIn("`bypass_hosts` — this shape is not modelled", self.messages()[0])
        model = self.model()
        self.assertFalse(model.surface(cfmodel.Surface.WAF_SKIP).knowable)
        self.assertIsNone(model.surface(cfmodel.Surface.WAF_SKIP).filter)

    def test_the_real_composition_of_both_sets_is_modelled_and_green(self):
        """The control for the four cases above: the shape the file actually has.

        Pinned by evaluating the model rather than by a patch, so a case that
        passes because nothing was read cannot pass this: both surfaces are knowable
        and the reading reported nothing.
        """
        model = self.model()
        self.assertEqual(model.diagnostics, ())
        self.assertTrue(model.surface(cfmodel.Surface.ACCESS_APPLICATION).knowable)
        self.assertTrue(model.surface(cfmodel.Surface.WAF_SKIP).knowable)

    def test_a_missing_derivation_attribute_is_a_finding(self):
        """One name this check reads, gone: the deletion is reported by name."""
        self.patch(
            "terraform/cloudflare/locals.tf",
            "  extra_gated_hosts  = toset([\"router-ssh.${var.zone_name}\"])\n",
            "",
        )
        self.assertEqual(self.labels(), ["edge", "edge"])
        self.assertIn("extra_gated_hosts", "\n".join(self.messages()))

    def test_an_opted_in_native_row_is_green_when_enrollment_matches(self):
        """ADR-0047 D9: opting a non-IdP native row into `enroll: true` matches `cfmodel`."""
        self.patch(
            "clusters/home/app-registry.yaml",
            "      edge: sso\n",
            "      edge: native\n      enroll: true\n",
        )
        self.assertEqual(self.messages(), [])

    def test_enroll_gate_dropping_my_vps_fails(self):
        """ADR-0047 D8: dropping `not ip.src in $my_vps` from `enroll-gate` is caught by check 18."""
        self.patch(
            "terraform/cloudflare/enroll.tf",
            'expression = "(http.host in {${join(" ", [for h in local.enrolled_host_list : format("%q", h)])}} and not ip.src in $my_vps)"',
            'expression = "(http.host in {${join(" ", [for h in local.enrolled_host_list : format("%q", h)])}})"',
        )
        self.assert_only("edge")
        self.assertIn("my_vps", self.messages()[0])

    def test_enroll_canary_matching_a_real_route_fails(self):
        """A canary hostname served by a real HTTPRoute has blast radius and is rejected."""
        self.patch(
            "apps/spine/httproute.yaml",
            'hostnames: ["spine.example.com"]',
            'hostnames: ["spine.example.com", "list-probe.example.com"]',
        )
        self.assertIn("list-canary", "\n".join(self.messages()))

    def test_missing_adopted_apex_rule_fails(self):
        """Dropping the adopted dashboard rule in `enroll.tf` is caught by check 18."""
        self.patch(
            "terraform/cloudflare/enroll.tf",
            'ref        = "b715e81d17864490ad906e9843c6d98d"',
            'ref        = "other"',
        )
        self.assert_only("edge")
        self.assertIn("b715e81d17864490ad906e9843c6d98d", self.messages()[0])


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
        self.assertIn("data:", self.read_fixture("apps/two/configmap.yaml"))
        self.assertEqual(self.lines(), [])

    def test_a_vendored_document_is_exempt_and_the_table_says_why(self):
        self.assertIn("infrastructure/snapshot-controller/20-controller.yaml", checks.VENDORED)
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
            run = "bash scripts/render-root.sh"

            [tasks."validate:lint"]
            description = "the consistency lint"
            alias = "lint-test"
            run = "uv run --script scripts/lint.py"
            """,
        "scripts/render-root.sh": "#!/usr/bin/env bash\n",
        "scripts/lint.py": "#!/usr/bin/env python3\n",
        "scripts/bin/terraform": "#!/usr/bin/env bash\n",
        "terraform/backend.tf": "# the directory a documented -chdir may name\n",
        "CLAUDE.md": """\
            # Repo notes

            ```bash
            mise run render apps/qui
            bash scripts/render-root.sh apps/qui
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
        self.assertIn("alias = \"lint-test\"", self.read_fixture(".mise/config.toml"))
        self.assertEqual(self.lines(), [], "an alias must resolve like a task name")

    def test_a_renamed_task_is_reported_with_the_document_that_cites_it(self):
        self.patch(".mise/config.toml", "[tasks.render]", "[tasks.render-root]")
        lines = self.lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("CLAUDE.md", lines[0])
        self.assertIn("mise run render", lines[0])

    def test_a_script_that_is_not_tracked_is_reported(self):
        self.patch(
            "CLAUDE.md",
            "bash scripts/render-root.sh apps/qui",
            "bash scripts/render-root.sh apps/qui\nbash scripts/gone.sh",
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
    the behaviour the gate has rather than a simulation of it. Each case gets its own
    copy — a test that mutates a shared tree is order-dependent, and one that mutates
    THIS checkout leaves debris behind when it is interrupted. `.gitignore` is copied
    along, so the ignore rules under test are the repository's own.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.template = pathlib.Path(cls.tmp.name) / "template"
        cls.template.mkdir()
        checkout(cls.template)
        # Two baselines, computed once: this checkout as the developer has it, and a
        # clean checkout of the same commit (what CI has). Every case below mutates a
        # fresh copy and diffs against the second.
        cls.clean = lint.run(cls.template)
        cls.real = lint.run(REPO)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def setUp(self) -> None:
        self.root = pathlib.Path(self.tmp.name) / self._testMethodName
        shutil.copytree(self.template, self.root, symlinks=True)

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
        call goes through `_hermetic_git_env`) is pinned HERE, at the failure it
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
                env=_hermetic_git_env(),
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
        """`.gitignore` is the scope, and it is honoured because the commit is.

        `.kubeconform-cache/` is ignored anywhere (validate.sh writes it), so a
        manifest-shaped file left under it inside an app dir is debris — and the
        tree-walking reader judged it as if Flux could apply it. Three assertions, so
        a future change cannot satisfy one by accident: git says the path is ignored,
        the commit does not gain it, and the verdict does not move. A fourth names the
        reader this ticket removed, which DID judge it: the difference is bought, not
        asserted by construction.
        """
        rel = "apps/jellyfin/.kubeconform-cache/probe.yaml"
        write(self.root, rel, SCRATCH_MANIFEST)
        self.assertIn(rel, git(self.root, "check-ignore", "--no-index", rel), "fixture is not ignored")
        git(self.root, "add", "-A")
        self.assertNotIn(rel, git(self.root, "ls-files"), "an ignored path reached the commit")
        self.assertEqual(self.copy_verdict(), self.clean, "an ignored manifest reached the gate")
        self.assertIn(
            rel,
            [p.relative_to(self.root).as_posix() for p in pre_change_snapshot(self.root).docs],
            "the pre-change reader judged this debris — the disagreement #330 removed",
        )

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
        # And the reader this ticket removed DID judge it: the mutation is meaningful.
        self.assertIn(
            rel,
            [p.relative_to(REPO).as_posix() for p in pre_change_snapshot(REPO).docs],
        )

    def test_a_path_with_a_space_survives_the_commit_reader(self):
        """`git ls-files -z`: a name with a space is one path, not two.

        The file set is now the commit itself, so a path the reader mangles is a path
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

    def test_the_parity_diff_against_the_pre_change_reader_is_empty(self):
        """The commit, judged by both readers: identical output, finding for finding.

        The decision is allowed to be "same verdicts" — this ticket's point is that the
        two readers DISAGREED on debris, not that they disagreed on a clean commit. So
        the parity claim is stated the only way it can be falsified: run the pre-change
        reader (a frozen copy of its body, above) and the new one over the SAME tree and
        diff the reports.

        That tree is a COPY of the commit (this case's own `self.root`, copied from the
        checkout `setUpClass` made), never the developer's `REPO`. The old reader walks
        the working tree, so a single untracked stray in the real checkout moved exactly
        one side of this comparison and turned the suite red — the debris the decision
        says must not matter, failing the gate that decision belongs to. A clean copy is
        the tree both readers can be expected to agree on; the case below proves the
        stray no longer reaches here.
        """
        self.assertEqual(find_lines(lintrepo.snapshot(self.root)), find_lines(pre_change_snapshot(self.root)))
        # Not vacuous: the same verdict is the green one this commit is at.
        self.assertEqual(verdict(self.root), [])

    def test_an_untracked_stray_cannot_redden_the_parity_case(self):
        """A5: debris moves ONE of the two readers, so the comparison may never see it.

        `touch apps/jellyfin/leftover.yaml` used to leave the gate GREEN (the commit does
        not have it) and the suite RED (the comparison ran over the live worktree, and
        the pre-change reader walks the tree) — `bash scripts/validate.sh` failing on a
        file no check is responsible for. Both halves are asserted: the new reader's
        verdict is unchanged by the stray, the old reader's IS moved by it (so the case
        is not vacuous), and a fresh copy of the commit — what the parity case above
        runs on — compares empty either way.
        """
        rel = "apps/jellyfin/leftover.yaml"
        write(self.root, rel, SCRATCH_MANIFEST)
        self.assertEqual(lint.run(self.root), self.clean, "an untracked manifest changed the verdict")
        self.assertIn(
            rel,
            [p.relative_to(self.root).as_posix() for p in pre_change_snapshot(self.root).docs],
            "the pre-change reader walks the tree, so the stray IS what used to redden the diff",
        )
        fresh = pathlib.Path(self.tmp.name) / "parity-copy"
        shutil.copytree(self.template, fresh, symlinks=True)
        self.assertEqual(find_lines(lintrepo.snapshot(fresh)), find_lines(pre_change_snapshot(fresh)))
        self.assertEqual(verdict(fresh), [])

    def test_render_root_list_matches_checks_root_discovery(self):
        """`render-root.sh --list` and `checks.roots` discover the exact same live build roots."""
        proc = subprocess.run(
            ["bash", str(SCRIPTS / "render-root.sh"), "--list", str(self.template)],
            capture_output=True,
            text=True,
            check=True,
        )
        shell_roots = set(proc.stdout.splitlines())
        snap = lintrepo.snapshot(self.template)
        python_roots = set(checks.roots.kustomization_root_dirs(snap)) | {
            rel for rel, _ in checks.roots.plain_root_dirs(snap) if snap.files_under(rel, ".yaml")
        }
        self.assertEqual(shell_roots, python_roots)


class CliContractTest(unittest.TestCase):
    """The entry point at the seam validate.sh uses: exit code and streams."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        for rel, body in SPINE.items():
            write(self.root, rel, body)
        modules = self.root / "scripts"
        modules.mkdir(parents=True, exist_ok=True)
        # the lint's own modules: the CLI, the reader, the judgements, the HCL text
        # reader, the Cloudflare model behind check 18 (#404), and since #412 the Gate
        # Class table and the Authelia model the two bypass checks read through
        for name in (
            "lint.py",
            "lintrepo.py",
            "tfread.py",
            "cfmodel.py",
            "egressmodel.py",
            "gateclass.py",
            "autheliamodel.py",
            "yamlshape.py",
        ):
            (modules / name).write_text((SCRIPTS / name).read_text(), encoding="utf-8")
        shutil.copytree(SCRIPTS / "checks", modules / "checks")
        # A fixture that wants a VERDICT must be a git repository: the reader judges
        # the COMMIT (#330), and a repo-less tree is exit 2 by design.
        subprocess.run(
            ["git", "init", "-q", str(self.root)],
            check=True,
            capture_output=True,
            env=_hermetic_git_env(),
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
            env=_hermetic_git_env(),
        )

    def lint(self) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["uv", "run", "--quiet", "--script", str(self.root / "scripts" / "lint.py")],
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
            "CONSISTENCY LINT: OK (2 apps, 0 substrate rows, 1 databases)",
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
        self.assertEqual(uncommitted.stdout.strip(), "CONSISTENCY LINT: OK (2 apps, 0 substrate rows, 1 databases)")

        self.commit()
        committed = self.lint()
        self.assertEqual(committed.returncode, 1, committed.stdout + committed.stderr)
        self.assertTrue(committed.stdout.startswith("CONSISTENCY LINT: 1 violation(s)\n"), committed.stdout)
        self.assertTrue(committed.stdout.splitlines()[1].startswith(f"  [storage] {rel}: "), committed.stdout)


class GoldenTest(unittest.TestCase):
    """The assembled pipeline, on the tree that matters."""

    def test_the_real_repository_still_reports_exactly_the_golden_line(self):
        result = subprocess.run(
            ["uv", "run", "--quiet", "--script", str(SCRIPTS / "lint.py")],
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


if __name__ == "__main__":
    unittest.main()
