"""ns-audit: namespaces that exist in the cluster and are declared nowhere (#74, #334).

Two halves, and the first is why this member was the last to become Python:

  * the DERIVATION — which namespaces this repo declares. It is pure (a temporary git checkout in,
    a set of names out), so it is asserted directly rather than through the CLI: `namespace_documents`
    notices a `kind: Namespace` wherever it lives, `registry_rows` reads the App Registry's rows
    (a row IS a declaration — nothing on disk says `kind: Namespace` for an app), and `ALLOW` is
    data with a reason per entry, asserted to still be undeclared and still say why. Its scope is
    deliberately WIDER than the lint's (`terraform/` included) and must not be aligned with it:
    lint asks about the prune marker on Flux-managed manifests, this asks whether a namespace is
    deliberate at all.
  * the CONTRACT (inherited from `auditharness.SharedContract`), including the second pass that
    counts what is INSIDE an undeclared namespace — over `kubectl api-resources`, whose document
    shape is why `api_resources` exists.

The shared harness — the contract, the stubs, the fixtures — is `scripts/tests/auditharness.py`.
"""

from __future__ import annotations

import os
import pathlib
import tempfile
import unittest

from auditharness import (  # noqa: E402
    AuditCase,
    CUSTOM_RESOURCE,
    CheckoutCase,
    Member,
    REPO,
    SharedContract,
    api_resources,
    in_namespace,
    in_process,
    library,
    load_ns_audit,
)
import outcome  # noqa: E402
import sources  # noqa: E402

# A namespace name nothing in this repo declares and nothing allow-lists, so the namespace
# audit has to report it. Deliberately one no real cluster would have, so a fixture that ever
# gains it is a mistake rather than a coincidence.
UNDECLARED = "zz-audit-test-declared-nowhere"

# ns-audit (#74, #334). The original of the family, and the last to become a Python
# member: it was bash, reinstating the contract by hand, until #334 gave it the same
# single read verb as the rest (outcome.kubectl_json) and made its derivation
# importable. `primary` is therefore the namespaces read itself — there is no
# `cluster-info` preflight any more, because the read IS the reachability test and its
# failure already says "could not look".
#
# Its `finding` case carries a namespace nothing declares plus the built-in kinds a
# namespace's contents are counted from: the count is what the audit uses to tell debris
# from something needing a human, so the fixtures for those kinds are the INPUT to that
# judgement, not decoration.
MEMBER = Member(
    program="ns-audit",
    script=os.path.join(REPO, "scripts", "ns-audit.py"),
    primary="ns",
    clean={"ns": library("ns")["items"]},
    finding={
        "ns": library("ns")["items"]
        + [{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": UNDECLARED}}],
        "all": [],
        "cm": [],
        "secret": [],
        "pvc": [in_namespace(library("pvc")["items"][0], UNDECLARED)],
        "sa": [],
        "role": [],
        "rolebinding": [],
    },
    finding_name=UNDECLARED,
    empty_read={"ns": []},
    empty_exit=2,
    empty_expects="no namespaces",
)


class NsAuditContract(SharedContract, AuditCase):
    member = MEMBER

    def test_the_member_reaches_the_cluster_only_through_the_source_record(self):
        """Acceptance criterion 3, stated as an identity rather than as a behaviour.

        The audit is a Python member now, so it must take the family's Source record rather than
        shell out: the `SOURCES` it defaults to IS this module's `SOURCES`, and the module has no
        `subprocess` attribute at all — i.e. there is no second path to the cluster for the tests
        to miss. Until #334 this could not be true, which is why the stub had to serve a jsonpath
        name list, a `--no-headers` table and a `cluster-info` preflight.
        """
        ns = load_ns_audit()

        self.assertIs(ns.SOURCES, sources.SOURCES)
        self.assertFalse(hasattr(ns, "subprocess"), "ns-audit must not reach anything but its Sources")

    def test_a_failed_namespace_read_is_exit_2_not_a_finding(self):
        """The bug this case found in the bash member, now unreachable by construction.

        Under `set -e` with `pipefail`, a failed `kubectl get ns` aborted the shell script with
        kubectl's own status — 1, the code that means "undeclared namespaces found" — so a broken
        read read as a detection, the exact confusion the three codes exist to prevent. The bash
        version had to guard the read by hand (`|| true`) to keep it out of that path; the Python
        member cannot get it wrong, because `kubectl_json` produces 2 and nothing else on failure.
        The case stays because the CONTRACT stays: it is asserted per member, not per language.
        """
        proc = self.run_in_process(self.member, self.member.clean, fail=("ns",))

        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("kubectl get ns failed", proc.stderr)

    def test_ok_line_names_the_live_count(self):
        """The shape is the shared test's business; this pins what the line has to say.

        The declared count is deliberately NOT asserted: it moves with the repo's app list, so
        pinning it would make this test fail on the day someone adds an app — a false alarm about
        the audit. The live count is DERIVED from the fixture, so retiring an app (drop it from
        ns.json, ADR-0023) needs no second edit here: a hardcoded literal was exactly that hidden
        second edit until 2026-11-13 (glance retirement).
        """
        proc = self.run_in_process(self.member, self.member.clean)

        self.assertIn(f"{len(library('ns')['items'])} live namespaces, all accounted for", proc.stdout)

    def test_an_allowlisted_namespace_is_not_a_finding(self):
        """The clean case carries both of them, so this is what says that is load-bearing.

        flux-system and cilium-secrets are live, undeclared and explained. Take either out of the
        allow-list and the audit must report it: an exception that stops being needed is drift,
        and an exception that stops being HONOURED is a bug — this case fails on the second.
        """
        live = library("ns")["items"]
        self.assertTrue({n["metadata"]["name"] for n in live} >= set(self.ns_allowlist()), "fixture precondition")

        proc = self.run_in_process(self.member, {"ns": live})

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"{len(self.ns_allowlist())} allow-listed", proc.stdout)

    def ns_allowlist(self) -> dict:
        return load_ns_audit().ALLOW

    def test_an_undeclared_namespace_with_contents_needs_a_human(self):
        """One half of the judgement the content count exists for.

        The count is what a reader uses to decide between deleting a namespace and investigating
        it, so both halves of the wording are pinned rather than one.
        """
        proc = self.run_in_process(self.member, self.member.finding)

        self.assertIn(UNDECLARED, proc.stderr)
        self.assertIn("resource(s), needs a human", proc.stderr)

    def test_the_custom_pass_asks_for_qualified_names(self):
        """`pods` and `pods.metrics.k8s.io` are two resources with ONE `name` in the document.

        The APIResourceList's `name` field is the bare plural and the group is a separate field, so
        passing the field straight to `kubectl get` silently counts one of the two and skips the
        other — on this cluster, Pods and PodMetrics. The composed form is what `-o name` prints and
        what `get` accepts, and it is derived from the document rather than from `-o name`'s text
        because the family reads documents. This case fails if the composition is dropped.
        """
        ns = load_ns_audit()
        listing = api_resources(
            "pods",
            "pods.metrics.k8s.io",
            "configmaps",
            "serviceaccounts",
            "httproutes.gateway.networking.k8s.io",
        )

        self.assertEqual(
            ns.custom_types(listing),
            ["pods", "pods.metrics.k8s.io", "httproutes.gateway.networking.k8s.io"],
            "the core duplicates are skipped by bare name, and everything else is qualified",
        )

    def test_a_custom_resource_in_the_namespace_also_counts(self):
        """The second pass's *effect*, not just its execution.

        The audit counts the built-in kinds first, and only when that comes out zero does it ask
        the API for the custom ones and count those too. The debris case below proves that pass
        runs; this proves it counts — a namespace holding only an HTTPRoute is not debris, and
        before that pass existed it reported zero (the bash member's own comment records the
        verification). The listing is the APIResourceList document the real call returns, because
        the family reads everything through `kubectl -o json`.
        """
        fixtures = {
            **self.member.finding,
            "pvc": [],  # nothing built-in
            "api-resources": api_resources(CUSTOM_RESOURCE),
            CUSTOM_RESOURCE: [in_namespace(library("pvc")["items"][0], UNDECLARED)],
        }

        proc = self.run_in_process(self.member, fixtures)

        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("resource(s), needs a human", proc.stderr)

    def test_the_built_in_duplicates_are_not_asked_for_twice(self):
        """configmaps and serviceaccounts are already in the built-in list, so the custom pass
        drops them — and this case is what catches a regression that asks for them again.

        Nothing here provides a `configmaps` or `serviceaccounts` fixture, so an audit that asked
        for either in the second pass would fail the read instead of counting: the wording it
        printed would be "could not read", not "empty", and this assertion would say so. (Asking
        twice would also double-count in a real cluster, since the stub is not what filters the
        auto-created pair out — the audit's own AUTO_CREATED set is.)
        """
        fixtures = {
            **self.member.finding,
            "pvc": [],
            "api-resources": api_resources("configmaps", "serviceaccounts", CUSTOM_RESOURCE),
            CUSTOM_RESOURCE: [],
        }

        proc = self.run_in_process(self.member, fixtures)

        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("no resources (only the auto-created defaults)", proc.stderr)

    def test_an_undeclared_namespace_holding_only_defaults_is_called_debris(self):
        """The other half, and the case that exercises the custom pass end to end.

        With the built-in kinds coming back empty, the audit asks for the custom ones and counts
        those too — so this is the only case that drives the resource list and the second table.
        Before that pass existed, a namespace holding nothing but an HTTPRoute reported zero and
        read as debris (the bash member's own comment records the verification), which is exactly
        the judgement this wording carries.
        """
        fixtures = {
            **self.member.finding,
            "pvc": [],  # nothing in it beyond the auto-created defaults
            "api-resources": api_resources(CUSTOM_RESOURCE),
            CUSTOM_RESOURCE: [],
        }

        proc = self.run_in_process(self.member, fixtures)

        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("no resources (only the auto-created defaults)", proc.stderr)

    def test_a_namespace_it_cannot_inspect_is_not_called_empty(self):
        """The one wording change from bash, and the reason for it.

        The bash count degraded every failure to 0 — load-bearing, because a non-zero kubectl
        bubbled out of the assignment and killed the audit after its header — but the degraded 0
        then printed the same words as a real one. Here the report still completes and still exits
        1, and the finding says its contents could not be read: "could not look" and "nothing
        there" are the two answers this family's three codes exist to keep apart.
        """
        proc = self.run_in_process(self.member, self.member.finding, fail=("pvc",))

        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn(UNDECLARED, proc.stderr)
        self.assertIn("contents could not be read", proc.stderr)
        self.assertNotIn("no resources (only the auto-created defaults)", proc.stderr)
        # The cause is still named, so a reader can tell an RBAC denial from a broken cluster.
        self.assertIn("kubectl", proc.stderr)


class NsAuditDerivation(CheckoutCase):
    """The offline half: which namespaces this repo DECLARES, and which are allow-listed.

    This is the seam #334 exists to create. The bash member derived the declared set in a python
    heredoc and handed it to the shell as a space-delimited string, so the only thing a test could
    assert about the derivation was what the finished audit printed — and the allow-list was a
    string whose reasons were prose. Both halves are callable here: `declared_namespaces(root)`
    over a temporary tree, and `ALLOW` as data.

    The temporary trees are minimal on purpose. Each case writes the smallest shape that answers
    its question, because the derivation's whole job is "notice a declaration wherever it lives",
    and a fixture copied from the real tree would test this checkout rather than the rule.
    """

    def setUp(self):
        super().setUp()
        self.ns = load_ns_audit()
        # Every temporary tree carries a registry, because every real tree does: this repo's
        # registry is a tracked file, and its absence means "this is not the repo this audit
        # knows", which the derivation reports as a broken run rather than as every app an orphan.
        # The cases that are not about the registry get the empty one so they test one thing.
        self.write_registry()

    def write_registry(self, *rows: str) -> None:
        """A minimal App Registry with those rows, or none.

        Written as one literal rather than through dedent, because the rows are interpolated and
        dedent only strips a block's common prefix — a generated row at the wrong indent would
        parse as a different document and fail the case for a reason it is not about.
        """
        inputs = "".join(f"    - name: {row}\n      path: apps/{row}\n" for row in rows)
        (self.root / "clusters" / "home").mkdir(parents=True, exist_ok=True)
        (self.root / "clusters" / "home" / "app-registry.yaml").write_text(
            "apiVersion: fluxcd.controlplane.io/v1\n"
            "kind: ResourceSet\n"
            "metadata:\n"
            "  name: app-registry\n"
            "spec:\n"
            "  inputs:\n" + inputs + "  steps: []\n",
            encoding="utf-8",
        )
        self.stage("clusters/home/app-registry.yaml")

    def test_an_empty_derivation_is_a_broken_script_and_reads_nothing(self):
        """Acceptance criterion 2's first half, and the guard the bash member learned to need.

        Verified on the bash original: without the guard an empty derivation reports every
        namespace as undeclared and exits 1 — the right DIRECTION (nothing passes silently) with
        the wrong diagnosis, sending the reader after orphans that do not exist.

        BOTH HALVES ARE REAL HERE, which is why this case lives with the derivation cases after the
        Source port: `root` is an EMPTY temporary checkout, so the blank derivation is produced by
        the derivation itself rather than by substituting it, and every verb of the recorder raises
        if it is called — so "no read happens when there is nothing to judge" is proved rather than
        assumed. Before the port this case bound `declared_namespaces` and `kubectl_json` on the
        module, a substitution that also hid whether a read had happened.
        """

        def no_read(*args):
            raise AssertionError("a blank derivation must not read the cluster")

        blind = sources.Sources(
            kubectl=no_read,
            talosctl=lambda address, path: None,
            metrics=lambda expr: [],
            appliance=lambda path: None,
        )
        ns = load_ns_audit()
        with in_process() as (out, err):
            rc = outcome.run_cli(ns.PROGRAM, lambda: ns.main(root=str(self.root), reads=blind))

        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "", "could-not-look must never print OK")
        self.assertIn("this script is broken, not the cluster", err.getvalue())

    def test_a_namespace_document_anywhere_in_the_manifest_trees_is_a_declaration(self):
        """Found by what a manifest SAYS, not by its filename — lint's own rule for this kind.

        Two of the repo's protected namespaces are not `namespace.yaml` at all (truenas-csi is
        declared inside the storage driver's manifest, networking beside the edge component), so a
        derivation keyed on a conventional filename would have missed both.
        """
        self.write("apps/somewhere/namespace.yaml", "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: from-its-own-file\n")
        self.write(
            "infrastructure/storage/driver.yaml",
            """\
            apiVersion: v1
            kind: Namespace
            metadata:
              name: beside-its-driver
            ---
            apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: driver
              namespace: beside-its-driver
            """,
        )

        declared = self.ns.declared_namespaces(str(self.root))

        self.assertEqual(declared, {"from-its-own-file", "beside-its-driver"})

    def test_a_multi_document_manifest_declares_every_document(self):
        """The safe_load/safe_load_all leg, proven on this member's own reader.

        pv-audit's header records what a single-document read costs: `safe_load` raises
        ComposerError on a two-document file, the swallow turns that into "declared nothing", and
        everything the file renders is reported as an orphan. The same shape costs this audit a
        namespace, and the fixture above already carries two documents — this case states the
        property on its own so a rewrite back to `safe_load` fails here by name.
        """
        self.write(
            "clusters/home/pair.yaml",
            """\
            apiVersion: v1
            kind: Namespace
            metadata:
              name: first
            ---
            apiVersion: v1
            kind: Namespace
            metadata:
              name: second
            """,
        )

        self.assertEqual(self.ns.declared_namespaces(str(self.root)), {"first", "second"})

    def test_a_comment_naming_a_namespace_is_not_a_declaration(self):
        """Read as documents rather than grepped — the reason lint parses instead of grepping too.

        A string scan reports a commented-out name as declared, which is the worst direction for
        this audit: the namespace then stops being a finding while nothing in the repo creates it.
        """
        self.write(
            "apps/qui/configmap.yaml",
            """\
            # was: metadata.namespace: mentioned-only-in-a-comment
            apiVersion: v1
            kind: ConfigMap
            metadata:
              name: settings
              namespace: mentioned-only-in-a-comment
            """,
        )

        self.assertEqual(self.ns.declared_namespaces(str(self.root)), set())

    def test_an_app_registry_row_is_a_declaration(self):
        """The registry IS the declaration for most of this repo's namespaces (ADR-0016).

        No `kind: Namespace` document exists on disk for an app: the registry renders one per row
        through spec.steps, so a derivation that only walked documents would report every
        registered app as an orphan — the failure the bash version's registry read prevents.
        """
        self.write_registry("one-app", "another-app")

        self.assertEqual(self.ns.declared_namespaces(str(self.root)), {"one-app", "another-app"})

    def test_terraform_counts_because_a_terraform_declared_namespace_is_deliberate(self):
        """The one scope difference from lint, asserted rather than left to the prose.

        lint asks "does each namespace declared in a Flux-managed manifest carry the prune marker?",
        so it walks apps/infrastructure/clusters. This audit asks "is each live namespace declared
        SOMEWHERE?", and one declared by a Terraform-rendered manifest is deliberate even though no
        Flux marker protects it — nothing in Flux owns it to prune. Aligning the scopes would report
        such a namespace as an orphan forever, so this case fails if `terraform/` is dropped from
        DECLARING_ROOTS. (Today `terraform/` contributes no namespace: its inline Cilium manifests
        went when Cilium became Flux-managed. The rule is what is being pinned, not a live file.)
        """
        self.write(
            "terraform/manifests/cilium-namespace.yaml",
            """\
            apiVersion: v1
            kind: Namespace
            metadata:
              name: installed-by-terraform
            """,
        )

        self.assertEqual(self.ns.declared_namespaces(str(self.root)), {"installed-by-terraform"})

    def test_an_untracked_declaration_hides_no_live_namespace(self):
        """C2: the file set is git's index — the lint's (#330) — not the working tree.

        Until #334's rewrite this walked the tree, so an UNTRACKED declaration on a
        developer's disk made the live namespace it named read as declared, and the audit
        — whose output is "which live namespaces should a human look at" — said nothing.
        The cluster will never have that file (the lint refuses to push until it is
        staged; Flux applies only what is pushed), so as far as the cluster is concerned
        the namespace IS an orphan. Written but not staged: not declared. Staged: declared
        (and no commit is needed, which is the same moment the file becomes pushable).
        """
        self.write("apps/fakeapp/namespace.yaml", "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: fakeapp\n", stage=False)
        self.assertNotIn("fakeapp", self.ns.declared_namespaces(str(self.root)))

        self.stage("apps/fakeapp/namespace.yaml")
        self.assertIn("fakeapp", self.ns.declared_namespaces(str(self.root)))

        # And the reverse: `git rm --cached` takes it back out while the bytes remain.
        self.unstage("apps/fakeapp/namespace.yaml")
        self.assertTrue((self.root / "apps/fakeapp/namespace.yaml").is_file())
        self.assertNotIn("fakeapp", self.ns.declared_namespaces(str(self.root)))

    def test_a_root_that_is_not_a_checkout_is_a_broken_run_not_a_walk(self):
        """C2: no index, no verdict — never a fallback to reading the directory.

        A walk would be the second reader this decision removes, and it would disagree
        with the lint on exactly the debris that matters. The derivation raises, and the
        entry point exits 2 (the contract suite's empty-derivation case is the same guard
        on the same message).
        """
        with tempfile.TemporaryDirectory() as plain:
            path = pathlib.Path(plain) / "clusters" / "home"
            path.mkdir(parents=True)
            (path / "app-registry.yaml").write_text(
                "apiVersion: fluxcd.controlplane.io/v1\nkind: ResourceSet\nspec:\n  inputs: []\n",
                encoding="utf-8",
            )
            with self.assertRaises(outcome.CouldNotLook):
                self.ns.declared_namespaces(plain)

    def test_an_unparseable_manifest_is_skipped_and_never_fatal(self):
        """A file this script cannot read is lint's problem, not the audit's.

        lint fails the push over a malformed manifest, so dying here would make this audit fail
        for an unrelated reason — and skipping it cannot hide a namespace, because lint already
        refused the change that broke the file.
        """
        self.write("apps/broken/namespace.yaml", "apiVersion: v1\nkind: Namespace\nmetadata: [unclosed\n")
        self.write("apps/fine/namespace.yaml", "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: fine\n")

        self.assertEqual(self.ns.declared_namespaces(str(self.root)), {"fine"})

    def test_an_unreadable_registry_is_a_broken_run_not_a_skip(self):
        """The one input whose absence is exit 2: without it, 28 apps become "orphans".

        Unlike a manifest — where skipping cannot hide anything, because lint fails the push —
        skipping the registry silently converts a missing file into a report of every registered
        app. That is a broken run, so the derivation raises and the entry point exits 2 (the case
        that asserts the exit code is NsAuditContract's empty-derivation one, which is the same
        guard on the same message).
        """
        (self.root / "clusters" / "home" / "app-registry.yaml").unlink()

        with self.assertRaises(outcome.CouldNotLook):
            self.ns.declared_namespaces(str(self.root))

    def test_an_untracked_registry_is_rejected_not_read_from_disk(self):
        """An unstaged registry file on disk must not satisfy git-index derivation."""
        self.write_registry("hidden")
        self.unstage("clusters/home/app-registry.yaml")
        self.assertTrue((self.root / "clusters/home/app-registry.yaml").is_file())

        with self.assertRaises(outcome.CouldNotLook):
            self.ns.declared_namespaces(str(self.root))


class NsAuditAllowList(unittest.TestCase):
    """The allow-list as DATA, which is the property the bash version could not have.

    In bash it was `ALLOW='flux-system cilium-secrets'` — a space-delimited string — with the
    reasons in a comment above it. A reader had to trust that the two matched; nothing could
    check that an entry still said why it was there, or that it was still needed. These cases are
    the "nothing to trust" version: each entry must carry a stated reason, and must still be
    undeclared by this repo, or the entry is a lie about what is unexplained.
    """

    def setUp(self):
        self.ns = load_ns_audit()

    def test_every_allowlisted_namespace_states_its_reason(self):
        """An entry without a reason is drift wearing an exception's clothes."""
        for name, reason in self.ns.ALLOW.items():
            with self.subTest(namespace=name):
                self.assertIsInstance(reason, str)
                self.assertTrue(reason.strip(), f"{name} is allow-listed with no reason")
                # A placeholder ("todo", "n/a", "-") would pass the check above, and the whole
                # point of the map is a reason a reader can act on.
                self.assertGreater(
                    len(reason.split()), 4, f"{name}'s reason is a placeholder, not a reason: {reason!r}"
                )

    def test_every_allowlisted_namespace_is_still_undeclared(self):
        """A dead entry silently widens the allow-list, so the repo has to keep earning it.

        Verified against the live repo rather than a fixture: the question is about THIS tree's
        declarations and this tree's exceptions, and the two can only disagree here. If the repo
        ever legitimately declares one of these names, the entry has to go — which is what this
        failure asks for.
        """
        declared = self.ns.declared_namespaces(str(self.ns.REPOSITORY))

        for name in self.ns.ALLOW:
            with self.subTest(namespace=name):
                self.assertNotIn(name, declared, f"{name} is allow-listed but this repo now declares it")

    def test_a_live_namespace_is_allowlisted_or_ignored_by_rule(self):
        """Which live names a namespace audit has to answer for, stated directly.

        Four answers, and the audit has to keep them apart: Kubernetes' own names (ignored), an
        allow-listed name (explained), a declared name (explained), and everything else (a
        finding). The rules are checked here rather than only through a fixture's totals.
        """
        declared = {"declared-app"}
        allowlisted = next(iter(self.ns.ALLOW))

        self.assertFalse(self.ns.is_reportable(allowlisted, declared))
        self.assertFalse(self.ns.is_reportable("declared-app", declared))
        for owned in ("default", "kube-system", "kube-public", "kube-node-lease"):
            with self.subTest(namespace=owned):
                self.assertFalse(self.ns.is_reportable(owned, declared))
        self.assertTrue(self.ns.is_reportable(UNDECLARED, declared))


class NsAuditInProcess(unittest.TestCase):
    """The offline seam: `judge` over namespaces, and the count that must not read as zero."""

    def test_ns_judge_and_tolerant_contents(self):
        ns = load_ns_audit()
        declared = ns.declared_namespaces()
        live_items = library("ns")["items"]
        assessed = ns.judge(live_items, declared)
        self.assertIsInstance(assessed, ns.Assessment)
        self.assertEqual(len(assessed.live), len(live_items))
        self.assertEqual(assessed.undeclared, ())
        self.assertEqual(assessed.declared, len(declared))

        assessed = ns.judge(live_items + [{"metadata": {"name": UNDECLARED}}], declared)
        self.assertEqual(assessed.undeclared, (UNDECLARED,))

        empty = ns.judge([], declared)
        self.assertIsInstance(empty, outcome.Refusal)
        self.assertIn("the cluster returned no namespaces", empty.reason)

        blank = ns.judge(live_items, set())
        self.assertIsInstance(blank, outcome.Refusal)
        self.assertIn("this script is broken, not the cluster", blank.reason)

        def forbidden(*args):
            raise outcome.CouldNotLook("namespaces is forbidden")

        count, reason = ns.contents_of(
            UNDECLARED,
            reads=sources.Sources(
                kubectl=forbidden,
                talosctl=lambda address, path: None,
                metrics=lambda expr: [],
                appliance=lambda path: None,
            ),
        )
        self.assertIsNone(count)
        self.assertEqual(reason, "namespaces is forbidden")


if __name__ == "__main__":
    unittest.main()
