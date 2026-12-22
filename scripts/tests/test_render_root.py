"""The plain-root renderer's contract: one implementation, two entry points (#335, #546).

SEAM — THE RENDERER'S STREAMS, CROSSED THROUGH BOTH CALLERS. `scripts/buildroots.py` is the one
place that decides "kustomization root, or plain root, and how to build each":
`scripts/validate.sh` renders the whole tree with it, and `mise run render` runs it for the single
root a contributor is iterating on. Since #546 neither caller goes through a shell pass-through —
both name the module directly in the project environment — so the property worth pinning is not
the module's internals but that the two INVOCATIONS answer identically: the day the task row
drifts from the gate (a dropped flag, a different module), a local render stops predicting the
gate. Every case below therefore runs the renderer, and the parity cases run BOTH callers over
the same root and compare stdout byte for byte.

WHY THE NON-MANIFEST CASE IS FIRST. The plain-root synthesis lists every `*.yaml` by
absolute path instead of letting kustomize autodetect, and that is a DECISION, not an
implementation detail: Flux's autodetection DROPS a file that is not a manifest
(silently — it neither applies nor is reported), while an explicit listing makes
kustomize refuse the whole build. That strictness is the reason a stray file is loud
locally instead of invisible in the cluster (`scripts/checks/roots.py` check 10b states the
same rule from the lint's side), and it is the part an extraction loses most easily: a
rewrite that reaches for `kustomize build --autodetect`, or that copies Flux's
behaviour "for compatibility", keeps every happy case green and quietly deletes the
guard. So a non-manifest `*.yaml` in a plain root is asserted to FAIL, through both
entry points — and, one case over, a kustomization root is asserted to IGNORE the same
file, because that difference is exactly the "decide root kind" half of the job.

WHERE THE GATE'S OWN BYTES ARE CHECKED. `scripts/validate.sh` deletes its renders, so
the parity cases below run BOTH entry points over real roots of both kinds and compare
stdout byte for byte — the property is then checked on every run rather than on the day
someone remembers. The half that cannot be seen in a render's bytes is the structural
one: that there is only ONE implementation of the synthesis for the two to share. The
last cases assert that directly — the synthesis (and its `--load-restrictor`) appears in
`scripts/buildroots.py` and in no other script or task that could run a render, and both
entry points name that module themselves. Without that, two identical implementations
would pass every parity case above and drift apart on the first edit to one of them.

THE GUARDRAIL, NOW FOLDED IN (#477). Every namespaced object in a render must name its namespace
(`sorting.instructions.md`), and `metadata.namespace` is optional in every schema, so kustomize
renders without it and kubeconform accepts it: the first object to notice used to be Flux's
server-side apply, in the cluster (2026-11-17, `configMapGenerator` without `namespace:`). That
judgement was its own audit-family member (`scripts/render-namespace-check.py`, a second `uv`
process reading the scratch directory this pass had just written); it is now part of
`--render-all`, and its cases are here because the renderer is what owns the evidence. Its
failure mode is the safe one — a kind missing from `CLUSTER_SCOPED` fails the pass, and the fix
is to add the kind in review — so the last case below is deliberately about an UNKNOWN kind.

pyyaml is declared above for the guardrail cases, which reach `buildroots.check_namespaces` in
process (the deleted member's cases ran the CLI as a subprocess and needed no dependency).

Usage: uv run scripts/tests/test_render_root.py   (also in validate.sh)
"""

import contextlib
import io
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import tomllib
import textwrap
import unittest
import unittest.mock

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
REPO = SCRIPTS.parent
BUILDROOTS = SCRIPTS / "buildroots.py"
# The retired pass-through (#546): a shell adapter between a caller and this module is what this
# file used to spend its parity cases crossing. It must not come back.
PASS_THROUGH = SCRIPTS / "render-root.sh"
sys.path.insert(0, str(SCRIPTS))

import buildroots  # noqa: E402
import rendermanifest  # noqa: E402
from harness import git, hermetic_git_env, init_git_repo  # noqa: E402

CONFIGMAP = """\
apiVersion: v1
kind: ConfigMap
metadata:
  name: {name}
  namespace: {name}
data:
  rendered: "yes"
"""

# A file Flux's autodetection would step over: YAML, .yaml suffix, no apiVersion/kind.
NOT_A_MANIFEST = """\
# A scratch note, not a Kubernetes object. kustomize create --autodetect excludes it
# (verified), so Flux would apply neither it nor anything beside it — silently.
scratch: true
"""

KUSTOMIZATION = """\
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - {listed}
"""


# The hermetic environment is `scripts/tests/harness.py`'s, shared with every other suite that
# drives fixture repositories (#477) — the reasoning for stripping `GIT_*` is stated there once.


def run_renderer(*argv: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """The renderer as `scripts/validate.sh` reaches it: the module, in the project environment.

    `sys.executable` rather than `uv run`, deliberately: the suite is itself run by `uv run`, so
    this is the same interpreter uv would pick, without a second uv start (and without uv's
    project sync) per case. What the real invocation spells is asserted structurally instead
    (`test_both_entry_points_name_the_module_directly`).
    """
    return subprocess.run(
        [sys.executable, str(BUILDROOTS), *argv],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def run_task(directory: str) -> subprocess.CompletedProcess:
    """`mise run render`, as a contributor calls it. -q drops mise's own chatter."""
    return subprocess.run(
        ["mise", "-q", "run", "render", directory],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        check=False,
    )


class RenderRootTest(unittest.TestCase):
    def setUp(self) -> None:
        for tool in ("kustomize", "mise"):
            if shutil.which(tool) is None:
                self.fail(f"{tool} not on PATH — `mise install` provides it (validate.sh requires it too)")
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, name: str, body: str) -> None:
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as fh:
            fh.write(textwrap.dedent(body))

    # ---------------------------------------------------------------- plain roots
    def test_a_plain_root_renders_every_yaml_beside_it(self) -> None:
        """No kustomization.yaml: the file list IS the directory's manifests."""
        self.write("one.yaml", CONFIGMAP.format(name="one"))
        self.write("two.yaml", CONFIGMAP.format(name="two"))
        out = run_renderer(self.dir)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("name: one", out.stdout)
        self.assertIn("name: two", out.stdout)

    def test_a_non_manifest_yaml_in_a_plain_root_fails_loudly(self) -> None:
        """The stricter-than-Flux decision, which an extraction is most likely to lose."""
        self.write("one.yaml", CONFIGMAP.format(name="one"))
        self.write("scratch.yaml", NOT_A_MANIFEST)
        out = run_renderer(self.dir)
        self.assertNotEqual(out.returncode, 0, "a non-manifest *.yaml must not render silently")
        self.assertEqual(out.stdout, "", "a failed render must not leave a partial build on stdout")
        self.assertIn("scratch.yaml", out.stderr, "the failure must name the file to move or rename")

    def test_the_task_fails_loudly_on_the_same_file(self) -> None:
        """Entry-point parity of the failure, not just of the happy path."""
        self.write("one.yaml", CONFIGMAP.format(name="one"))
        self.write("scratch.yaml", NOT_A_MANIFEST)
        out = run_task(self.dir)
        self.assertNotEqual(out.returncode, 0)
        self.assertEqual(out.stdout, "")
        self.assertIn("scratch.yaml", out.stderr)

    def test_a_plain_root_with_no_manifests_is_not_a_build_root(self) -> None:
        """Says so, rather than handing kustomize an unexpanded glob (the old message)."""
        out = run_renderer(self.dir)
        self.assertNotEqual(out.returncode, 0)
        self.assertEqual(out.stdout, "")
        self.assertIn("no kustomization.yaml and no *.yaml", out.stderr)

    def test_a_missing_directory_is_a_usage_error(self) -> None:
        out = run_renderer(os.path.join(self.dir, "nope"))
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("no such directory", out.stderr)

    # --------------------------------------------------------- kustomization roots
    def test_a_kustomization_root_is_built_by_kustomize_build(self) -> None:
        """The kind decision: here the kustomization decides, so an unlisted file is ignored."""
        self.write("kustomization.yaml", KUSTOMIZATION.format(listed="listed.yaml"))
        self.write("listed.yaml", CONFIGMAP.format(name="listed"))
        self.write("unlisted.yaml", NOT_A_MANIFEST)
        out = run_renderer(self.dir)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("name: listed", out.stdout)
        self.assertEqual(
            out.stdout,
            subprocess.run(
                ["kustomize", "build", self.dir], capture_output=True, text=True, check=True
            ).stdout,
            "a kustomization root must render exactly as kustomize build renders it",
        )

    # ------------------------------------------------------------------- parity
    def test_both_entry_points_agree_byte_for_byte_on_a_plain_root(self) -> None:
        """A real app dir: plain since #72, no kustomization.yaml to build."""
        root = str((REPO / "apps" / "whoami").resolve()) + "/"  # trailing slash on purpose
        gate, task = run_renderer(root), run_task(root)
        self.assertEqual(gate.returncode, 0, gate.stderr)
        self.assertEqual(task.returncode, 0, task.stderr)
        self.assertEqual(task.stdout, gate.stdout, "mise run render stopped matching the gate")
        # The one stderr line `mise run render` may carry is the Cluster Domain's fallback note
        # (ADR-0082 D3), and it is MACHINE-DEPENDENT ON PURPOSE: the render this case drives is
        # a real app dir, so a checkout with the age key substitutes the real zone silently and
        # a keyless one (CI) says which value it used. A fallback that read as a normal render is
        # the one answer `server-dry-run`'s contract forbids, so the note is asserted, not
        # suppressed — and the parity property is on stdout, which is what both entries agree on.
        for line in task.stderr.splitlines():
            self.assertIn("cluster domain not decrypted", line, task.stderr)

    def test_both_entry_points_agree_byte_for_byte_on_a_kustomization_root(self) -> None:
        root = str((REPO / "clusters" / "home" / "flux-system").resolve())
        gate, task = run_renderer(root), run_task(root)
        self.assertEqual(gate.returncode, 0, gate.stderr)
        self.assertEqual(task.returncode, 0, task.stderr)
        self.assertEqual(task.stdout, gate.stdout, "mise run render stopped matching the gate")

    def test_both_entry_points_agree_on_the_flux_sync_path(self) -> None:
        """clusters/home is a PLAIN root holding the ResourceSets — the Flux sync.path."""
        root = str((REPO / "clusters" / "home").resolve())
        gate, task = run_renderer(root), run_task(root)
        self.assertEqual(gate.returncode, 0, gate.stderr)
        self.assertEqual(task.returncode, 0, task.stderr)
        self.assertEqual(task.stdout, gate.stdout)

    # ------------------------------------------------- exactly one implementation
    def test_the_synthesis_lives_in_exactly_one_file(self) -> None:
        """Parity of OUTPUT cannot tell one implementation from two identical copies.

        A second copy renders identically today and diverges the first time one is edited —
        which is the whole defect #335 removes. So assert the source of truth directly: the
        synthetic kustomization (and the load restrictor it needs) appears in
        `scripts/buildroots.py`, and in no OTHER tooling file (`scripts/*.py`, `scripts/*.sh`,
        or `.mise/config.toml`).
        """
        owner = BUILDROOTS.read_text(encoding="utf-8")
        self.assertIn("apiVersion: kustomize.config.k8s.io/v1beta1", owner)
        self.assertIn("LoadRestrictionsNone", owner)
        candidates = [
            REPO / ".mise" / "config.toml",
            *sorted(SCRIPTS.glob("*.sh")),
            *sorted(SCRIPTS.glob("*.py")),
        ]
        others = [
            path
            for path in candidates
            if path.name != "buildroots.py"
            and "apiVersion: kustomize.config.k8s.io/v1beta1" in path.read_text(encoding="utf-8", errors="replace")
            and "kind: Kustomization" in path.read_text(encoding="utf-8", errors="replace")
        ]
        self.assertEqual(others, [], "a second copy of the plain-root synthesis")

    def test_both_entry_points_name_the_module_directly(self):
        """`mise run render` and the pass must cross the SAME code path — and no adapter (#546).

        The pass-through that used to be that path (`scripts/render-root.sh`) cost the parity
        property nothing and the readership more: the module is the artifact, and both callers
        can name it. So the invocation itself is asserted: `uv run --quiet --locked` (the one
        project environment, #537) around `scripts/buildroots.py`, in the gate's body and in the
        task row alike.
        """
        gate = (SCRIPTS / "validate.sh").read_text(encoding="utf-8")
        self.assertIn("uv run --quiet --locked scripts/buildroots.py --render-all", gate)
        self.assertNotIn("--load-restrictor", gate, "the pass synthesises nothing itself any more")
        with open(REPO / ".mise" / "config.toml", "rb") as fh:
            tasks = tomllib.load(fh)["tasks"]
        body = tasks["render"]["run"]
        body = " ".join(body) if isinstance(body, list) else body
        self.assertIn("uv run --quiet --locked scripts/buildroots.py", body)
        self.assertNotIn("kustomize build", body, "the task must not build roots itself any more")
        self.assertNotIn("scripts/render-root.sh", body)
        # Nothing may route a render back through a shell script: that is the adapter #546 retired.
        self.assertFalse(PASS_THROUGH.exists(), f"{PASS_THROUGH.name} is back — both callers name the module")
        for path in [*sorted(SCRIPTS.glob("*.sh")), *sorted(SCRIPTS.glob("*.py")), REPO / ".mise" / "config.toml"]:
            self.assertNotIn(
                PASS_THROUGH.name,
                path.read_text(encoding="utf-8", errors="replace"),
                f"{path.name} still routes a render through {PASS_THROUGH.name}",
            )


class RootDiscoveryTest(unittest.TestCase):
    """Single-authority git-index build-root listing and batch render (`scripts/buildroots.py`)."""

    def _init_git(self, root: pathlib.Path, files: dict[str, str]) -> None:
        init_git_repo(root, files)

    def test_list_discovers_kustomize_minus_components_and_all_plain_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            self._init_git(
                root,
                {
                    "apps/whoami/helmrelease.yaml": CONFIGMAP.format(name="whoami"),
                    "apps/empty/.gitkeep": "",
                    "infrastructure/edge/gateway.yaml": CONFIGMAP.format(name="edge"),
                    "infrastructure/components/edge-parentref/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1alpha1\nkind: Component\nresources: []\n"
                    ),
                    "infrastructure/dns/kustomization.yaml": KUSTOMIZATION.format(listed="hr.yaml"),
                    "clusters/home/app-registry.yaml": CONFIGMAP.format(name="registry"),
                    "clusters/home/flux-system/kustomization.yaml": KUSTOMIZATION.format(listed="inst.yaml"),
                },
            )
            proc = run_renderer("--list", str(root), env=hermetic_git_env())

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout.splitlines(),
            [
                "clusters/home/flux-system",
                "infrastructure/dns",
                "apps/whoami",
                "infrastructure/edge",
                "clusters/home",
            ],
        )

    def test_an_app_with_a_kustomization_is_only_a_kustomization_root(self) -> None:
        """A kustomization.yaml in an app dir makes it one root, not a root plus a plain root.

        `renderable_roots` is what `--render-all` iterates, so a duplicate entry renders the
        same directory twice and writes two manifest records for it.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            self._init_git(
                root,
                {
                    "apps/foo/kustomization.yaml": KUSTOMIZATION.format(listed="x.yaml"),
                    "apps/foo/x.yaml": CONFIGMAP.format(name="foo"),
                },
            )
            inv = buildroots.discover_tracked(root)
        self.assertEqual(inv.kustomization_roots, ("apps/foo",))
        self.assertEqual(inv.renderable_plain_roots, ())
        self.assertEqual(inv.renderable_roots, ("apps/foo",))

    def test_list_ignores_untracked_dirs_while_single_render_reads_disk(self) -> None:
        """Gated `--list` matches CI's git index; local single-root render works before `git add`."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            self._init_git(root, {"apps/whoami/cm.yaml": CONFIGMAP.format(name="whoami")})
            untracked = root / "apps" / "scratch" / "cm.yaml"
            untracked.parent.mkdir(parents=True, exist_ok=True)
            untracked.write_text(CONFIGMAP.format(name="scratch"), encoding="utf-8")

            listed = run_renderer("--list", str(root), env=hermetic_git_env())
            self.assertEqual(listed.returncode, 0, listed.stderr)
            self.assertEqual(listed.stdout.splitlines(), ["apps/whoami"])

            single = run_renderer(str(untracked.parent))
            self.assertEqual(single.returncode, 0, single.stderr)
            self.assertIn("name: scratch", single.stdout)

    def test_nested_kustomizations_are_discovered_with_the_roots(self) -> None:
        """A root's own tree ends where a nested kustomization begins — stated once, in the model.

        Check 10 used to re-derive that by walking every path's parents looking for a
        `kustomization.yaml` (#546). The inventory answers it now, so both callers read the same
        nesting, and the two shapes that elicit it are pinned here: a nested BUILD ROOT (which the
        listing renders on its own) and a local COMPONENT (which is in no list of roots, but whose
        tree is still not the enclosing root's to judge).
        """
        component = "apiVersion: kustomize.config.k8s.io/v1alpha1\nkind: Component\npatches: []\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            self._init_git(
                root,
                {
                    "infrastructure/dns/kustomization.yaml": KUSTOMIZATION.format(listed="hr.yaml"),
                    "infrastructure/dns/hr.yaml": CONFIGMAP.format(name="dns"),
                    "infrastructure/dns/sub/kustomization.yaml": KUSTOMIZATION.format(listed="cm.yaml"),
                    "infrastructure/dns/sub/cm.yaml": CONFIGMAP.format(name="sub"),
                    "infrastructure/dns/tls/kustomization.yaml": component,
                    "infrastructure/dns/tls/patch.yaml": CONFIGMAP.format(name="tls"),
                },
            )
            inv = buildroots.discover_tracked(root)

        self.assertEqual(
            inv.nested_roots["infrastructure/dns"],
            ("infrastructure/dns/sub", "infrastructure/dns/tls"),
            "a nested root and a component are both where this root's tree ends",
        )
        self.assertIn("infrastructure/dns/sub", inv.kustomization_roots)
        self.assertNotIn("infrastructure/dns/tls", inv.kustomization_roots, "a Component is not a root")
        self.assertEqual(inv.nested_roots["infrastructure/dns/sub"], (), "it is a root of its own")
        self.assertTrue(inv.owns_file("infrastructure/dns", "infrastructure/dns/hr.yaml"))
        self.assertFalse(inv.owns_file("infrastructure/dns", "infrastructure/dns/sub/cm.yaml"))
        self.assertFalse(inv.owns_file("infrastructure/dns", "infrastructure/dns/tls/patch.yaml"))

    def test_list_refuses_non_git_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_renderer("--list", tmp, env=hermetic_git_env())
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn("buildroots:", proc.stderr)

    def _write_flux_operator_stub(self, path: pathlib.Path) -> pathlib.Path:
        path.write_text(
            textwrap.dedent("""\
                #!/usr/bin/env python3
                import pathlib
                import sys

                if sys.argv[1:4] != ["build", "resourceset", "-f"] or len(sys.argv) != 5:
                    sys.stderr.write(f"unexpected args: {sys.argv[1:]}\\n")
                    raise SystemExit(2)
                rset = pathlib.Path(sys.argv[4])
                text = rset.read_text(encoding="utf-8")
                if "FAIL_TEMPLATE" in text:
                    sys.stderr.write("template evaluation failed\\n")
                    raise SystemExit(1)
                sys.stdout.write(
                    "apiVersion: v1\\nkind: ConfigMap\\nmetadata:\\n"
                    f"  name: rendered-{rset.stem}\\n  namespace: default\\n"
                )
            """),
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    def test_render_all_renders_tracked_roots_and_attributes_failures_on_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            out_dir = pathlib.Path(tmp) / "out"
            self._init_git(
                root,
                {
                    "apps/broken/note.yaml": NOT_A_MANIFEST,
                    "apps/whoami/cm.yaml": CONFIGMAP.format(name="whoami"),
                },
            )
            # Untracked directory must be ignored by --render-all just like --list.
            (root / "apps" / "untracked").mkdir(parents=True)
            (root / "apps" / "untracked" / "cm.yaml").write_text(
                CONFIGMAP.format(name="untracked"), encoding="utf-8"
            )

            proc = run_renderer(
                "--render-all", str(out_dir), "--jobs", "2", "--repo", str(root), env=hermetic_git_env()
            )

            self.assertEqual(proc.returncode, 1, proc.stderr)
            self.assertIn(":: rendering 2 build roots on 2 workers", proc.stdout)
            files = sorted(p.name for p in out_dir.glob("*.yaml"))
            self.assertEqual(files, ["001.yaml"])
            records = rendermanifest.read(out_dir)
            self.assertEqual(
                [(r.file, r.kind, r.root, r.name, r.conform, r.failure is not None) for r in records],
                [
                    ("000.yaml", "root", "apps/broken", None, None, True),
                    ("001.yaml", "root", "apps/whoami", None, None, False),
                ],
            )
            self.assertIn("kustomize build FAILED", records[0].failure or "")
            self.assertIn(":: apps/broken — kustomize build FAILED", proc.stderr)
            self.assertIn("    ", proc.stderr)
            self.assertIn("note.yaml", proc.stderr)
            self.assertIn("name: whoami", (out_dir / "001.yaml").read_text())

    def test_render_all_renders_tracked_resourcesets_and_ignores_untracked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            out_dir = pathlib.Path(tmp) / "out"
            stub = self._write_flux_operator_stub(pathlib.Path(tmp) / "flux-operator")
            rset_crlf = (
                "apiVersion: fluxcd.controlplane.io/v1\r\n"
                "kind: \"ResourceSet\"\r\n"
                "metadata:\r\n"
                "  name: apps\r\n"
                "  namespace: flux-system\r\n"
            )
            self._init_git(
                root,
                {
                    "apps/whoami/cm.yaml": CONFIGMAP.format(name="whoami"),
                    "clusters/home/apps.yaml": rset_crlf,
                },
            )
            (root / "clusters" / "home" / "untracked.yaml").write_text(
                "apiVersion: fluxcd.controlplane.io/v1\nkind: ResourceSet\nmetadata:\n  name: untracked\n# FAIL_TEMPLATE if accidentally picked up\n",
                encoding="utf-8",
            )

            proc = run_renderer(
                "--render-all",
                str(out_dir),
                "--jobs",
                "2",
                "--repo",
                str(root),
                "--require-resourcesets",
                "--flux-operator",
                str(stub),
                env=hermetic_git_env(),
            )

            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(":: ResourceSet render: 1 file(s)", proc.stdout)
            files = sorted(p.name for p in out_dir.glob("*.yaml"))
            self.assertEqual(files, ["000.yaml", "001.yaml", "002.yaml"])
            records = rendermanifest.read(out_dir)
            self.assertEqual(
                [(r.file, r.kind, r.root, r.name) for r in records],
                [
                    ("000.yaml", "root", "apps/whoami", None),
                    ("001.yaml", "root", "clusters/home", None),
                    ("002.yaml", "resourceset", None, "apps"),
                ],
            )
            self.assertIn("rendered-apps", (out_dir / "002.yaml").read_text())

    def test_render_all_attributes_resourceset_failure_and_omits_partial_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            out_dir = pathlib.Path(tmp) / "out"
            stub = self._write_flux_operator_stub(pathlib.Path(tmp) / "flux-operator")
            self._init_git(
                root,
                {
                    "apps/whoami/cm.yaml": CONFIGMAP.format(name="whoami"),
                    "clusters/home/apps.yaml": "apiVersion: fluxcd.controlplane.io/v1\nkind: ResourceSet\nmetadata:\n  name: apps\n",
                    "clusters/home/broken.yaml": "apiVersion: fluxcd.controlplane.io/v1\nkind: ResourceSet\nmetadata:\n  name: broken\n# FAIL_TEMPLATE\n",
                },
            )

            proc = run_renderer(
                "--render-all",
                str(out_dir),
                "--jobs",
                "2",
                "--repo",
                str(root),
                "--flux-operator",
                str(stub),
                env=hermetic_git_env(),
            )

            self.assertEqual(proc.returncode, 1, proc.stderr)
            files = sorted(p.name for p in out_dir.glob("*.yaml"))
            self.assertIn("002.yaml", files)
            self.assertNotIn("003.yaml", files)
            self.assertFalse(any(name.endswith(".buildfail") for name in files), files)
            records = rendermanifest.read(out_dir)
            self.assertEqual(
                [r.file for r in records], ["000.yaml", "001.yaml", "002.yaml", "003.yaml"]
            )
            self.assertEqual(
                (records[2].kind, records[2].name, records[2].failure),
                ("resourceset", "apps", None),
            )
            self.assertEqual((records[3].kind, records[3].name, records[3].conform), ("resourceset", "broken", None))
            self.assertIn("ResourceSet render FAILED", records[3].failure or "")
            self.assertIn(":: clusters/home/broken.yaml — ResourceSet render FAILED", proc.stderr)
            self.assertIn("    template evaluation failed", proc.stderr)

    def test_render_all_require_resourcesets_fails_when_none_matched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            out_dir = pathlib.Path(tmp) / "out"
            stub = self._write_flux_operator_stub(pathlib.Path(tmp) / "flux-operator")
            self._init_git(root, {"apps/whoami/cm.yaml": CONFIGMAP.format(name="whoami")})

            proc = run_renderer(
                "--render-all",
                str(out_dir),
                "--jobs",
                "1",
                "--repo",
                str(root),
                "--require-resourcesets",
                "--flux-operator",
                str(stub),
                env=hermetic_git_env(),
            )

            self.assertEqual(proc.returncode, 1)
            self.assertIn(":: no ResourceSets matched in clusters/home", proc.stderr)

    def test_validate_sh_delegates_root_discovery_to_the_module(self) -> None:
        gate = (SCRIPTS / "validate.sh").read_text(encoding="utf-8")
        self.assertIn("uv run --quiet --locked scripts/buildroots.py --render-all", gate)
        self.assertIn("--require-resourcesets", gate)
        self.assertNotIn("find apps infrastructure clusters -name kustomization.yaml", gate)
        self.assertNotIn("compgen -G", gate)
        self.assertNotIn("render_root()", gate)
        self.assertNotIn(".buildfail", gate)
        self.assertNotIn("save_render", gate)
        self.assertNotIn("rset_files", gate)


class NamespaceGuardrail(unittest.TestCase):
    """The judgement itself: rendered text in, the objects missing their namespace out.

    The table and the sentences moved into `buildroots.py` from a deleted member of the audit
    family, so these cases moved with them — and they assert the same things, because the
    judgement is what a reader reviews, not the module that hosts it.
    """

    def findings(self, text: str, render: str = "001__apps__probe.yaml") -> list[str]:
        return list(buildroots.check_namespaces(textwrap.dedent(text), render).findings)

    def test_a_generated_configmap_without_a_namespace_is_a_finding(self) -> None:
        """The 2026-11-17 shape, hash suffix included: the generator had no `namespace:`."""
        found = self.findings(
            """\
            apiVersion: v1
            kind: ConfigMap
            metadata:
              name: pve-freeze-watchdog-622g6c624d
            """
        )
        self.assertEqual(
            found,
            [
                "001__apps__probe.yaml: ConfigMap/pve-freeze-watchdog-622g6c624d has no "
                "metadata.namespace (generated name — look for a configMapGenerator/secretGenerator "
                "without `namespace:`)"
            ],
        )

    def test_a_namespaced_object_is_clean(self) -> None:
        self.assertEqual(
            self.findings(
                """\
                apiVersion: v1
                kind: ConfigMap
                metadata:
                  name: whoami
                  namespace: whoami
                """
            ),
            [],
        )

    def test_cluster_scoped_kinds_are_exempt(self) -> None:
        self.assertEqual(
            self.findings(
                """\
                apiVersion: cilium.io/v2alpha1
                kind: CiliumLoadBalancerIPPool
                metadata:
                  name: default-pool
                ---
                apiVersion: rbac.authorization.k8s.io/v1
                kind: ClusterRole
                metadata:
                  name: something
                ---
                apiVersion: v1
                kind: Namespace
                metadata:
                  name: monitoring
                """
            ),
            [],
        )

    def test_an_unknown_kind_is_demanded_a_namespace(self) -> None:
        """The allowlist's failure mode is the safe one: unknown means "demand a namespace"."""
        self.assertEqual(
            self.findings(
                """\
                apiVersion: example.com/v1
                kind: Widget
                metadata:
                  name: w
                """
            ),
            ["001__apps__probe.yaml: Widget/w has no metadata.namespace"],
        )

    def test_list_items_are_unwrapped(self) -> None:
        self.assertEqual(
            self.findings(
                """\
                apiVersion: v1
                kind: List
                items:
                  - apiVersion: v1
                    kind: ConfigMap
                    metadata:
                      name: loose
                  - apiVersion: v1
                    kind: ConfigMap
                    metadata:
                      name: fine
                      namespace: somewhere
                """
            ),
            ["001__apps__probe.yaml: ConfigMap/loose has no metadata.namespace"],
        )

    def test_an_object_with_no_kind_is_a_warning_and_a_finding(self) -> None:
        """It cannot be classified, so it cannot be called clean either."""
        judged = buildroots.check_namespaces("apiVersion: v1\nmetadata:\n  name: nameless\n", "r.yaml")
        self.assertEqual(judged.warnings, ("r.yaml: object with no kind — cannot classify it",))
        self.assertEqual(judged.findings, ("r.yaml: object with no kind",))

    def test_a_render_nobody_can_parse_is_the_render_failure(self) -> None:
        with self.assertRaises(buildroots.BuildRootsError) as err:
            buildroots.check_namespaces("kind: [unclosed\n", "001__apps__broken.yaml")
        self.assertIn("cannot read/parse 001__apps__broken.yaml", str(err.exception))
        self.assertEqual(err.exception.code, 1)

    def test_the_count_is_what_the_clean_line_reports(self) -> None:
        judged = buildroots.check_namespaces(
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: a\n  namespace: a\n"
            "---\napiVersion: v1\nkind: Namespace\nmetadata:\n  name: b\n",
            "r.yaml",
        )
        self.assertEqual((judged.checked, judged.findings), (2, ()))


class RenderAllChecksNamespaces(unittest.TestCase):
    """The pass half: `--render-all` fails on a render Flux's apply would reject.

    The point of folding the guardrail into the renderer is that this is ONE process and ONE
    parse — so what is asserted here is the reason: a root that renders perfectly and deploys
    into nowhere is not a green pass, and the line that says so names the render file, which is
    the only thing that leads a reader back to the source.
    """

    APP = """\
apiVersion: v1
kind: ConfigMap
metadata:
  name: {name}
{namespace}
"""

    def setUp(self) -> None:
        if shutil.which("kustomize") is None:
            self.fail("kustomize not on PATH — `mise install` provides it")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = init_git_repo(self.tmp.name)

    def build(self, app: str, namespace: str) -> tuple[int, pathlib.Path, str, str]:
        """One plain app root, rendered and judged; `(rc, render dir, stdout, stderr)`.

        `render_all` writes its progress and its clean line to stdout and everything else to the
        stream it is handed, so both are captured: which stream carries a verdict is half of this
        family's contract, and the guardrail inherited it from the member it came from.
        """
        path = self.root / "apps" / app / "configmap.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.APP.format(name=app, namespace=namespace), encoding="utf-8")
        git(self.root, "add", "-A")
        out = pathlib.Path(self.tmp.name) / "renders"
        err, log = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(log):
            rc = buildroots.render_all(self.root, out, jobs=1, err_stream=err)
        return rc, out, log.getvalue(), err.getvalue()

    def test_a_namespaced_root_passes_and_says_what_it_checked(self) -> None:
        rc, out, log, err = self.build("probe", "  namespace: probe")
        self.assertEqual(rc, 0, err)
        self.assertIn(
            ":: namespaces: 1 rendered object(s) in 1 render(s), every namespaced one names its namespace",
            log.splitlines(),
        )
        # The ONE stderr line a clean pass carries: the fixture is not this repo, so it has no
        # `cluster-settings.sops.yaml` and the render says which value it substituted instead
        # (ADR-0082; `server-dry-run.py`'s "a skip must never read as a pass", #488).
        self.assertIn("rendering the Cluster Domain as example.com", err)
        self.assertEqual(len(err.strip().splitlines()), 1, err)
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["000.yaml", "manifest.json"])
        records = rendermanifest.read(out)
        self.assertEqual(
            [(r.file, r.kind, r.root, r.name, r.conform, r.failure) for r in records],
            [("000.yaml", "root", "apps/probe", None, None, None)],
        )

    def test_an_unnamespaced_root_fails_the_pass_and_names_the_render(self) -> None:
        rc, _, log, err = self.build("probe", "")
        self.assertEqual(rc, 1, err)
        self.assertIn(":: apps/probe: ConfigMap/probe has no metadata.namespace", err)
        self.assertIn("Flux's apply is where it breaks", err)
        self.assertNotIn("namespaces:", log, "a failing guardrail must not print its clean line")

    def test_conform_out_withholds_sops_ciphertext_and_parses_each_render_once(self) -> None:
        """`--conform-out` drops SOPS docs, skips empty conform files, and parses once per render."""
        for rel, body in {
            "apps/clean/configmap.yaml": self.APP.format(name="clean", namespace="  namespace: clean"),
            "apps/mixed/configmap.yaml": self.APP.format(name="mixed", namespace="  namespace: mixed"),
            "apps/mixed/secret.sops.yaml": (
                "apiVersion: v1\nkind: Secret\nmetadata:\n  name: mixed\n  namespace: mixed\n"
                "sops:\n  version: 3.13.2\nstringData:\n  TOKEN: ENC[AES256_GCM,data:abc=]\n"
            ),
            "apps/cipher/secret.sops.yaml": (
                "apiVersion: ENC[AES256_GCM,data:Fx8=]\nkind: ENC[AES256_GCM,data:eGn8=]\n"
                "metadata:\n  name: ENC[AES256_GCM,data:gyq=]\n  namespace: ENC[AES256_GCM,data:ns=]\n"
            ),
        }.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        git(self.root, "add", "-A")
        out = self.root / "renders"
        conform = self.root / "conform"
        err, log = io.StringIO(), io.StringIO()
        with (
            unittest.mock.patch.object(buildroots.yamlio, "load_all", wraps=buildroots.yamlio.load_all) as load_spy,
            contextlib.redirect_stdout(log),
        ):
            rc = buildroots.render_all(self.root, out, jobs=1, conform_dir=conform, err_stream=err)
        self.assertEqual(rc, 0, err.getvalue())
        self.assertEqual(load_spy.call_count, 3)
        self.assertEqual(
            sorted(p.name for p in out.glob("*.yaml")),
            ["000.yaml", "001.yaml", "002.yaml"],
        )
        self.assertEqual(
            sorted(p.name for p in conform.glob("*.yaml")),
            ["001.yaml", "002.yaml"],
        )
        self.assertEqual(
            (conform / "001.yaml").read_text(encoding="utf-8"),
            (out / "001.yaml").read_text(encoding="utf-8"),
        )
        mixed_conform = (conform / "002.yaml").read_text(encoding="utf-8")
        self.assertIn("kind: ConfigMap", mixed_conform)
        self.assertNotIn("sops:", mixed_conform)
        self.assertIn(
            ":: conform: 2 render(s) for the schema pass, 2 ciphertext document(s) withheld",
            log.getvalue(),
        )
        records = rendermanifest.read(out)
        self.assertEqual(
            [(r.file, r.root, r.conform) for r in records],
            [
                ("000.yaml", "apps/cipher", None),
                ("001.yaml", "apps/clean", "001.yaml"),
                ("002.yaml", "apps/mixed", "002.yaml"),
            ],
        )

    def test_an_all_ciphertext_tree_still_writes_a_manifest_record_for_admission(self) -> None:
        """The fail-open this refactor closes: empty conform dir, non-empty manifest record.

        `validate.sh` gates admission on the manifest having a record, not on the schema
        directory being non-empty, so this render must still reach `server-dry-run`.
        """
        path = self.root / "apps" / "cipher" / "secret.sops.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "apiVersion: ENC[AES256_GCM,data:Fx8=]\nkind: ENC[AES256_GCM,data:eGn8=]\n"
            "metadata:\n  name: ENC[AES256_GCM,data:gyq=]\n  namespace: ENC[AES256_GCM,data:ns=]\n",
            encoding="utf-8",
        )
        git(self.root, "add", "-A")
        out = self.root / "renders"
        conform = self.root / "conform"
        err, log = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(log):
            rc = buildroots.render_all(self.root, out, jobs=1, conform_dir=conform, err_stream=err)
        self.assertEqual(rc, 0, err.getvalue())
        self.assertEqual(
            sorted(p.name for p in out.glob("*.yaml")), ["000.yaml"]
        )
        self.assertEqual(sorted(p.name for p in conform.glob("*.yaml")), [])
        records = rendermanifest.read(out)
        self.assertEqual(len(records), 1, "admission is gated on the manifest record count")
        self.assertEqual(
            (records[0].file, records[0].kind, records[0].root, records[0].conform),
            ("000.yaml", "root", "apps/cipher", None),
        )
        count = io.StringIO()
        with contextlib.redirect_stdout(count):
            self.assertEqual(rendermanifest.main(["--count", str(out)]), 0)
        self.assertEqual(count.getvalue().strip(), "1", "validate.sh's admission gate sees a record")
        self.assertIn(
            ":: conform: 0 render(s) for the schema pass, 1 ciphertext document(s) withheld",
            log.getvalue(),
        )

    def test_default_jobs_honours_and_clamps_jobs_env(self) -> None:
        with unittest.mock.patch.dict(os.environ, {"JOBS": "2"}):
            self.assertEqual(buildroots._default_jobs(), 2)
        with unittest.mock.patch.dict(os.environ, {"JOBS": "99"}):
            self.assertEqual(buildroots._default_jobs(), 8)
        with unittest.mock.patch.dict(os.environ, {"JOBS": "bogus"}):
            self.assertGreaterEqual(buildroots._default_jobs(), 1)
            self.assertLessEqual(buildroots._default_jobs(), 8)


if __name__ == "__main__":
    unittest.main()
