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
  `checks.ORDER`         the checks — each case copies a small spine into a
                         temporary directory, overlays the one file its check is
                         about, and asserts the EXACT list of finding labels: the
                         check fires, and none of the others fire on the damage.
                         That property is the whole reason the suite exists — a
                         check that also fires on a neighbour's fixture would fail
                         its own case.
  `scripts/lint.py`      the CLI — exit code and streams, plus the golden line.

WHY A SPINE AT ALL. Several checks fail unless a declaration EXISTS somewhere in
the tree (14's "no storage class declared", 16's frozen record, 17's node table,
13's pool bounds). A two-file fixture would therefore be judged by those checks
rather than by the one under test, so the spine below is the smallest tree that
is green on every check, and each case deletes or edits exactly one thing.

WHY THE SPINE MIRRORS THE REAL REPO. It carries the App Registry's two
steps and an edge patch, an Authelia policy table that agrees with the rows, one
egress node with its policy, and the frozen record's files — i.e. every shape a
check reads, and nothing else. Extend it when a check starts reading a new kind
of file; that friction is the point.

The one case that does NOT use a fixture tree is the golden: it runs
`scripts/lint.py` over this checkout and compares stdout with
`fixtures/lint/main.stdout`. Registering an app changes that line, on purpose —
update it in the same commit (the add-app skill says so).

Usage: uv run --script scripts/tests/test_lint.py   (also in validate.sh)
"""

import pathlib
import subprocess
import sys
import tempfile
import textwrap
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
REPO = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

import checks  # noqa: E402
import lintrepo  # noqa: E402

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
    # ---- the pivot: one infra row, so a registry dep can resolve ---------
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
                    - 'grafana.example.com'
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


# ---------------------------------------------------------------------------
# The reader's contract. `snapshot()` is the only thing in the lint that touches
# the environment, so what a check may rely on is pinned here: parsed documents,
# raw text, the tracked set, and the three verdicts a read can produce.
# ---------------------------------------------------------------------------


class SnapshotContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        write(
            self.root,
            "apps/one/helmrelease.yaml",
            """\
            apiVersion: helm.toolkit.fluxcd.io/v2
            kind: HelmRelease
            metadata:
              name: one
            """,
        )
        write(
            self.root,
            "infrastructure/cilium/ippool.yaml",
            """\
            apiVersion: cilium.io/v2
            kind: CiliumLoadBalancerIPPool
            metadata:
              name: pool
            """,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def snapshot(self, tracked=frozenset()):
        return lintrepo.snapshot(self.root, tracked=tracked)

    def test_manifests_are_parsed_once_and_keyed_by_absolute_path(self):
        snap = self.snapshot()
        self.assertEqual(len(snap.docs), 2)
        self.assertIn(self.root / "apps/one/helmrelease.yaml", snap.docs)
        self.assertEqual(snap.first_doc(self.root / "apps/one/helmrelease.yaml")["kind"], "HelmRelease")

    def test_apps_is_the_directory_listing(self):
        snap = self.snapshot()
        self.assertEqual(snap.apps, ("one",))

    def test_non_mapping_first_document_is_a_shape_finding_once(self):
        write(self.root, "apps/one/httproute.yaml", "- not a mapping\n")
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
        write(self.root, "infrastructure/monitoring/zz.yaml", "- a list\n")
        snap = self.snapshot()
        self.assertEqual(len(snap.shape_findings), 1)
        self.assertEqual(snap.shape_report(), [], "no check reads it, so no finding")

    def test_unparseable_yaml_is_cannot_run_with_a_root_relative_path(self):
        write(self.root, "apps/one/broken.yaml", "kind: [oops\n")
        with self.assertRaises(lintrepo.CannotRun) as caught:
            self.snapshot()
        self.assertTrue(str(caught.exception).startswith("cannot read/parse apps/one/broken.yaml"))
        self.assertNotIn(self.tmp.name, str(caught.exception))

    def test_extra_globs_are_read_as_text(self):
        write(self.root, "CONTEXT.md", "prose\n")
        write(self.root, "docs/adr/0001-x.md", "an address 192.168.9.66\n")
        snap = self.snapshot()
        self.assertEqual(snap.read_text(self.root / "CONTEXT.md"), "prose\n")
        self.assertIn(self.root / "docs/adr/0001-x.md", snap.text)
        self.assertNotIn(self.root / "docs/adr/0001-x.md", snap.docs)

    def test_tracked_provider_is_injectable_and_not_run_for_a_fixture(self):
        snap = self.snapshot(tracked=frozenset({"docs/superpowers/README.md"}))
        self.assertEqual(snap.tracked, frozenset({"docs/superpowers/README.md"}))

    def test_exists_and_is_dir_answer_from_the_listing(self):
        snap = self.snapshot()
        self.assertTrue(snap.exists("apps/one/helmrelease.yaml"))
        self.assertFalse(snap.exists("apps/one/namespace.yaml"))
        self.assertTrue(snap.is_dir("apps/one"))
        self.assertFalse(snap.is_dir("apps/two"))

    def test_git_ls_files_is_the_production_provider(self):
        tracked = lintrepo.git_ls_files(pathlib.Path(__file__).resolve().parents[2])
        self.assertIn("scripts/lint.py", tracked)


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


class LintCheckTest(unittest.TestCase):
    """One case per numbered check: the label fires, and only that label."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        for rel, body in SPINE.items():
            write(self.root, rel, body)
        self.tracked = sorted(p for p in SPINE if p.startswith("docs/superpowers/"))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # -- helpers ------------------------------------------------------------

    def findings(self) -> list[lintrepo.Finding]:
        snap = lintrepo.snapshot(self.root, tracked=frozenset(self.tracked))
        out = list(snap.shape_findings)
        for check in checks.ORDER:
            out.extend(check(snap))
        return out

    def labels(self) -> list[str]:
        return sorted(f.check for f in self.findings())

    def patch(self, rel: str, old: str, new: str) -> None:
        """Replace one anchored fragment, indentation written exactly as it appears."""
        path = self.root / rel
        body = path.read_text()
        self.assertIn(old, body, f"{rel} does not contain the anchor the case patches")
        path.write_text(body.replace(old, new, 1), encoding="utf-8")

    def assert_only(self, label: str, message: str = "") -> None:
        self.assertEqual(self.labels(), [label], message or f"expected one [{label}] finding")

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
        # [registry] for the missing row, [registry] for the app with none, and
        # the two [edge] findings the lost gate class produces.
        self.assertEqual(self.labels(), ["edge", "edge", "registry", "registry"])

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

    # -- 3. DB sets ---------------------------------------------------------

    def test_pg_file_without_its_role_password(self):
        (self.root / "infrastructure/database/cnpg-cluster/role-password-grafana.sops.yaml").unlink()
        # [db] twice: the pg/role-password set comparison, and the role pointing
        # at a Secret that no longer exists.
        self.assertEqual(self.labels(), ["db", "db"])

    def test_cluster_role_without_its_pg_file(self):
        (self.root / "infrastructure/database/cnpg-cluster/pg-grafana.yaml").unlink()
        # [db] three times: the pg/role-password pair, the registry-db set, and
        # the Cluster role's missing file.
        self.assertEqual(self.labels(), ["db", "db", "db"])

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

    # -- 4b. Gate Classes ---------------------------------------------------

    def test_route_bearing_app_needs_a_gate_class(self):
        # Two [edge] findings, and both are the missing class seen from each side:
        # 4b's "route without a class", and its reciprocal "bypass without a row
        # classifying it".
        self.patch("clusters/home/app-registry.yaml", "      edge: sso\n", "")
        self.assertEqual(self.labels(), ["edge", "edge"])

    def test_authelia_bypass_without_a_matching_row(self):
        self.patch(
            "apps/authelia/configmap.yaml",
            "            - 'spine.example.com'",
            "            - 'spine.example.com'\n            - 'ghost.example.com'",
        )
        # Two findings, both [edge]: the stray bypass, and 4c's "no route serves it".
        self.assertEqual(self.labels(), ["edge", "edge"])

    def test_gated_app_must_not_be_in_the_bypass_list(self):
        self.patch("clusters/home/app-registry.yaml", "      edge: sso", "      edge: gated")
        self.assertEqual(self.labels(), ["edge"])

    def test_security_policy_must_be_fail_closed(self):
        self.patch(
            "infrastructure/edge/securitypolicy.yaml",
            "    failOpen: false",
            "    failOpen: true",
        )
        self.assert_only("edge")

    def test_route_must_not_hand_mount_the_retired_filter(self):
        self.patch(
            "apps/spine/httproute.yaml",
            "  rules:",
            "  rules:\n    - filters:\n        - extensionRef:\n            name: authelia-forward-auth",
        )
        self.assert_only("edge")

    # -- 5-9. per-app rules -------------------------------------------------

    def test_chart_source_must_be_the_app_template_oci(self):
        self.patch(
            "apps/spine/helmrelease.yaml",
            "  chartRef:\n    kind: OCIRepository\n    name: app-template",
            "  chart:\n    spec:\n      version: '1'",
        )
        self.assert_only("chart")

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

    # -- 10. build roots ----------------------------------------------------

    def test_manifest_in_a_kustomization_root_must_be_listed(self):
        write(
            self.root,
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

    def test_a_hand_applied_marker_is_the_way_out(self):
        write(
            self.root,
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
        write(
            self.root,
            "apps/spine/kustomization.yaml",
            "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources: []\n",
        )
        # Three [root] findings, all about this one file: check 10b rejects the
        # reappearance itself, and check 10 then judges the root it creates — its
        # empty `resources` list leaves the two manifests unlisted.
        self.assertEqual(self.labels(), ["root", "root", "root"])

    def test_a_non_manifest_yaml_in_an_app_dir(self):
        write(self.root, "apps/spine/notes.yaml", "just: a mapping\n")
        self.assert_only("root")

    def test_a_yml_file_in_an_app_dir(self):
        write(self.root, "apps/spine/extra.yml", "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: x\n")
        self.assert_only("root")

    # -- 11. namespaces -----------------------------------------------------

    def test_a_declared_namespace_must_carry_the_prune_label(self):
        write(
            self.root,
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
        write(
            self.root,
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
            "            fluxcd.controlplane.io/prune: disabled\n    - name: app",
            "    - name: app",
        )
        self.assert_only("namespace")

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

    # -- 13. VIP ownership --------------------------------------------------

    def test_a_vip_literal_must_be_declared_in_the_pool_table(self):
        self.patch(
            "infrastructure/edge/envoyproxy.yaml",
            "loadBalancerIP: 192.168.9.64",
            "loadBalancerIP: 192.168.9.65",
        )
        self.assert_only("vip")

    def test_the_comment_table_must_agree_with_the_data_table(self):
        (self.root / "infrastructure/cilium/ippool.yaml").write_text(
            (self.root / "infrastructure/cilium/ippool.yaml")
            .read_text()
            .replace("envoy-edge          pinned", "someone-else        pinned")
        )
        self.assert_only("vip")

    def test_a_vip_use_must_belong_to_its_owner(self):
        write(
            self.root,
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
        write(
            self.root,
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
        (self.root / "infrastructure/storage/storageclass.yaml").unlink()
        self.assert_only("storage")

    # -- 16. the frozen record ----------------------------------------------

    def test_an_addition_to_the_frozen_record(self):
        self.tracked.append("docs/superpowers/plans/2026-11-21-new-plan.md")
        self.assert_only("superpowers")

    def test_a_removal_from_the_frozen_record(self):
        removed = next(p for p in self.tracked if not p.endswith("README.md"))
        self.tracked.remove(removed)
        self.assert_only("superpowers")

    def test_a_gutted_tombstone(self):
        write(self.root, "docs/superpowers/README.md", "nothing to see here\n")
        self.assert_only("superpowers")

    def test_a_vanished_record_says_so_once(self):
        self.tracked = []
        self.assert_only("superpowers")

    # -- 17. direct egress --------------------------------------------------

    def test_a_node_without_its_policy(self):
        (self.root / "infrastructure/egress-gateway/policy.yaml").unlink()
        # The empty policy directory is its own finding, then the orphaned node.
        self.assertEqual(self.labels(), ["egress", "egress"])

    def test_a_policy_for_a_retired_node(self):
        # One policy per node and one node: a second document for a hostname the
        # node table does not have is an orphan, and it claims nothing else.
        write(
            self.root,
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

    def test_a_source_and_gateway_hostname_must_be_the_same_node(self):
        # The source selector names one node, the gateway another: the two fields
        # with one meaning disagree, which is the D1 split Cilium silently drops.
        self.patch(
            "infrastructure/egress-gateway/policy.yaml",
            "          kubernetes.io/hostname: home-cp-0\n  egressGateway:",
            "          kubernetes.io/hostname: home-cp-1\n  egressGateway:",
        )
        self.assert_only("egress")


class CliContractTest(unittest.TestCase):
    """The entry point at the seam validate.sh uses: exit code and streams."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        for rel, body in SPINE.items():
            write(self.root, rel, body)
        modules = self.root / "scripts"
        modules.mkdir(parents=True, exist_ok=True)
        for name in ("lint.py", "lintrepo.py", "checks.py"):
            (modules / name).write_text((SCRIPTS / name).read_text(), encoding="utf-8")
        # A fixture that wants a VERDICT must be a git repository: the reader runs
        # `git ls-files` for check 16, and a repo-less tree is exit 2 by design.
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "add", "-A"], check=True, capture_output=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_the_fixture_tree_judged_by_the_cli_is_green(self):
        """The spine, through the real entry point — the same verdict as the checks."""
        result = subprocess.run(
            ["uv", "run", "--quiet", "--script", str(self.root / "scripts" / "lint.py")],
            capture_output=True,
            text=True,
            check=False,
        )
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
        (self.root / "terraform/variables.tf").unlink()
        result = subprocess.run(
            ["uv", "run", "--quiet", "--script", str(self.root / "scripts" / "lint.py")],
            capture_output=True,
            text=True,
            check=False,
        )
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
        result = subprocess.run(
            ["uv", "run", "--quiet", "--script", str(self.root / "scripts" / "lint.py")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr.startswith("LINT ERROR: cannot read/parse apps/spine/broken.yaml: "))
        self.assertNotIn(self.tmp.name, result.stderr)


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
