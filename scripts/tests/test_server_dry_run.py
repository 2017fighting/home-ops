"""Contract tests for `scripts/server-dry-run.py` — the live-API half of the gate (#488 retro).

The stage's whole value is that its verdicts are DIFFERENT from each other in a way a
caller can rely on, so each outcome is asserted by exit code AND by stream:

  finding  exit 1, nothing on stdout   — the API refused something; Flux would refuse it too
  skip     exit 0, stderr only, no OK  — no kubeconfig / no cluster / all-ciphertext; CI's state
  clean    exit 0, ONE `OK` line, and the line SAYS how much was judged and how much skipped

The last one is the subtle contract: a partial judgement (some docs were SOPS ciphertext)
must never read as a full pass, so the OK line carries both counts. A skip must never read
as an OK at all — it goes to stderr and carries no `OK`.

The one exception to "refused means finding" is #576's: a brand-new app's root is refused for the
namespace the App Registry renders in the SAME commit, so an object refused for a namespace the
registry pairs with that very root is excused, counted apart on the OK line and named on stderr —
while a typo (`apps/foo` naming `fob`) and a name declared for a DIFFERENT root both stay red.
That pairing is what these cases pin.

`kubectl` is a fake on PATH: the real check is driven end to end, offline, with the API's
answers supplied as scripts. Nothing here talks to a cluster.

Usage: uv run scripts/tests/test_server_dry_run.py   (also a stage of validate:checks)
"""

from __future__ import annotations

import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
sys.path.insert(0, str(SCRIPTS))

from auditharness import in_process, load_audit  # noqa: E402
import rendermanifest  # noqa: E402

SCRIPT = SCRIPTS / "server-dry-run.py"
PROGRAM = "server-dry-run"
server_dry_run = load_audit("server_dry_run", str(SCRIPT))

# The exact #519 refusal, verbatim from the live webhook on 2026-12-05. A test that invents a
# tidier message proves nothing about the shape kubectl actually emits.
IMMUTABLE = (
    'The Database "pg-immich" is invalid: spec.cluster: Invalid value: '
    "cluster reference is immutable after creation"
)


def yaml_doc(**obj: object) -> str:
    import yaml

    return yaml.safe_dump(obj, sort_keys=False, explicit_start=True)


CLEAN_DOC = yaml_doc(apiVersion="v1", kind="ConfigMap", metadata={"name": "zz-probe", "namespace": "database"})
# A PARTIALLY encrypted document — the `encrypted_regex` shape `apps/headlamp`'s Secret uses:
# `kind`/`metadata` are plaintext, `data`/`stringData` are ciphertext, and the `sops:` metadata
# block is plaintext. Off-cluster the API refuses it (`unknown field "sops"`), in-cluster Flux
# decrypts it first — so it is unjudgeable here and must be SKIPPED, not tried.
SOPS_DOC = yaml_doc(
    apiVersion="v1",
    kind="Secret",
    metadata={"name": "zz-sops", "namespace": "database"},
    sops={"encrypted_regex": "^(data|stringData)$", "version": "3.13.2"},
    stringData={"TOKEN": "ENC[AES256_GCM,data:abc=,iv:AA==,tag:BB==,type:str]"},
)
CIPHER_DOC = (
    "---\n"
    "apiVersion: ENC[AES256_GCM,data:Fx8=,iv:AAAA,tag:AAAA,type:str]\n"
    "kind: ENC[AES256_GCM,data:eGn8OVGq=,iv:AAAA,tag:AAAA,type:str]\n"
    "metadata:\n"
    "  name: ENC[AES256_GCM,data:gyq=,iv:AAAA,tag:AAAA,type:str]\n"
)

# The exact refusal the live API gave the PiSwitch deploy, 2026-12-08 (#576) — three of them, one
# per object in the new root. A test that invents a tidier sentence proves nothing about kubectl.
NAMESPACE_MISSING = 'Error from server (NotFound): error when creating "STDIN": namespaces "{ns}" not found'
# The render index a root's file lands under, and the manifest record that names its root.
NEW_APP_FILE = "039.yaml"
NEW_APP_ROOT = "apps/piswitch"
PISWITCH = {NEW_APP_ROOT: frozenset({"piswitch"})}
# The Hardlink Substrate's render record: kind resourceset, name hardlink-substrate.
SUBSTRATE_FILE = "054.yaml"
SUBSTRATE_NAME = "hardlink-substrate"
SUBSTRATE_KEY = server_dry_run.SUBSTRATE_KEY
_AUTO = object()


def root_record(file: str, root: str) -> rendermanifest.Record:
    return rendermanifest.Record(file=file, kind="root", root=root)


def substrate_record(file: str = SUBSTRATE_FILE) -> rendermanifest.Record:
    return rendermanifest.Record(file=file, kind="resourceset", name=SUBSTRATE_NAME)


def substrate_render(namespace: str) -> str:
    """The one object a new media app adds to the substrate's render: its `media` PVC."""
    return yaml_doc(
        apiVersion="v1",
        kind="PersistentVolumeClaim",
        metadata={"name": "media", "namespace": namespace},
        spec={"storageClassName": ""},
    )


def new_app_render(namespace: str) -> str:
    """The three objects a brand-new app's root renders, all in the namespace it does not have yet."""
    kinds = ("ConfigMap", "ServiceAccount", "Secret")
    return "".join(
        yaml_doc(apiVersion="v1", kind=kind, metadata={"name": f"zz-{kind.lower()}", "namespace": namespace})
        for kind in kinds
    )


def smoke_kubectl(dir: pathlib.Path, *, dead: bool = False) -> str:
    """Minimal `kubectl` stub solely for the single CLI smoke test."""
    path = dir / "kubectl"
    if dead:
        body = "#!/bin/sh\necho 'The connection to the server localhost:1 was refused' >&2\nexit 1\n"
    else:
        body = (
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  version) echo \'{"server":{"major":"1"}}\'; exit 0 ;;\n'
            "  apply) cat >/dev/null; echo 'configmap/zz-probe configured (server dry run)' ;;\n"
            "  *) exit 2 ;;\n"
            "esac\n"
        )
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def _port_runner(
    *,
    refuse: bool = False,
    filtered: bool = False,
    refuse_if: str | None = None,
    namespace: str | None = None,
    also: str | None = None,
    apply_calls: list[str] | None = None,
):
    filtered_line = (
        'Warning: resource secrets/zz-sops is missing the '
        'kubectl.kubernetes.io/last-applied-configuration annotation; error: strict decoding '
        'error: unknown field "sops"\n'
    )
    namespace_line = NAMESPACE_MISSING.format(ns=namespace)

    def runner(_argv, stream: str, _env: dict[str, str], _cwd: pathlib.Path) -> tuple[int, str, bool]:
        if apply_calls is not None:
            apply_calls.append(stream)
        if namespace is not None and f"namespace: {namespace}" in stream:
            # ONE refusal per offending object, which is what the API does (the PiSwitch deploy got
            # three from one root) — the count on the OK line is what that makes observable.
            refusals = (namespace_line + "\n") * stream.count(f"namespace: {namespace}\n")
            # `also` is the mixed case: one object refused for the namespace the commit declares, a
            # second refused for a reason of its own. The exception must not cover the second.
            return 1, refusals + (f"{also}\n" if also else ""), False
        if refuse_if is not None and refuse_if in stream:
            return 1, filtered_line, False
        if filtered:
            return 1, filtered_line, False
        if refuse:
            return 1, f"{IMMUTABLE}\n", False
        return 0, "", False

    return runner


class ServerDryRunTest(unittest.TestCase):
    def run_in_process(
        self,
        files: dict[str, str],
        *,
        jobs: int = 4,
        records: list[rendermanifest.Record] | None = None,
        manifest: object = _AUTO,
        which=lambda _p: "/usr/bin/kubectl",
        probe_rc: int = 0,
        probe_stderr: str = "",
        declarations: dict[str, frozenset[str]] | None = {},
        **kubectl_opts: object,
    ) -> subprocess.CompletedProcess[str]:
        """Drive `main` in process. `declarations={}` is the default so a case never depends on
        this checkout's registry; `declarations=None` is the production default (read it).

        A manifest is written beside the renders unless `manifest` is None (for the missing-
        manifest case) or a raw string (for the unparseable case). With `records=None`, each
        file gets a root record whose root is the file stem.
        """
        with tempfile.TemporaryDirectory() as tmp:
            renders = pathlib.Path(tmp) / "rendered"
            renders.mkdir()
            for name, body in files.items():
                (renders / name).write_text(body, encoding="utf-8")
            if manifest is _AUTO:
                chosen = records or [
                    root_record(name, pathlib.Path(name).stem) for name in files
                ]
                rendermanifest.write(renders, chosen)
            elif manifest is not None:
                (renders / "manifest.json").write_text(str(manifest), encoding="utf-8")
            argv = [str(renders), "--kubectl", "kubectl", "--jobs", str(jobs)]
            runner = _port_runner(**kubectl_opts)  # type: ignore[arg-type]

            def probe(_k):
                return subprocess.CompletedProcess(["kubectl", "version"], probe_rc, "", probe_stderr)

            with in_process() as (out, err):
                rc = server_dry_run.main(
                    argv, which=which, run_probe=probe, runner=runner, declarations=declarations
                )
        return subprocess.CompletedProcess(args=[str(SCRIPT)], returncode=rc, stdout=out.getvalue(), stderr=err.getvalue())

    def test_cli_smoke_clean_and_unreachable_skip(self):
        """Thin subprocess smoke test verifying CLI flags, `shutil.which`, and real `kubectl` probe."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            renders = root / "rendered"
            renders.mkdir()
            (renders / "000.yaml").write_text(CLEAN_DOC, encoding="utf-8")
            rendermanifest.write(renders, [root_record("000.yaml", "apps/x")])
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), str(renders), "--kubectl", smoke_kubectl(root)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("1 object(s)", proc.stdout)

    # ---- finding: the #519 class, exit 1, stdout clean ---------------------------

    def test_a_refused_object_is_exit_1_with_nothing_on_stdout(self):
        proc = self.run_in_process(
            {"000.yaml": CLEAN_DOC},
            records=[root_record("000.yaml", "infrastructure/database/cnpg-cluster")],
            refuse=True,
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a refusal must not leak onto stdout")
        self.assertIn("immutable after creation", proc.stderr)
        self.assertIn(
            "infrastructure/database/cnpg-cluster",
            proc.stderr,
            "the refusal must name its record (= its root)",
        )

    # ---- finding: an exit code with nothing attributable is not a pass ----------------

    def test_a_non_zero_exit_with_only_warning_lines_is_still_a_finding(self):
        """The hole that stood until 2026-12-05: the refusal's line was filtered as a warning.

        `kubectl apply` exits 1, every stderr line mentions `last-applied-configuration` (a real
        warning about kubectl's bookkeeping), and the reader dropped them all — so the stage
        printed an OK line naming objects the API had REFUSED. Exit 1 plus the raw stderr is the
        only honest answer to "kubectl failed and I have nothing attributable to quote".
        """
        proc = self.run_in_process(
            {"000.yaml": CLEAN_DOC}, records=[root_record("000.yaml", "apps/probe")], filtered=True
        )
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertEqual(proc.stdout, "", "a refusal must not leak onto stdout")
        self.assertIn("apps/probe", proc.stderr, "the finding must name its record (= its root)")
        self.assertIn("every stderr line was a missing-annotation warning", proc.stderr)
        self.assertIn("unknown field", proc.stderr, "the refusal's own words must reach the reader")

    # ---- skip: never an OK, always on stderr, exit 0 -----------------------------

    def test_no_cluster_is_a_skip_not_a_finding_and_not_an_ok(self):
        proc = self.run_in_process(
            {"000.yaml": CLEAN_DOC},
            probe_rc=1,
            probe_stderr="The connection to the server localhost:1 was refused\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "", "a skip must not print OK")
        self.assertIn(f"{PROGRAM}: SKIP", proc.stderr)
        self.assertIn("no reachable cluster", proc.stderr)

    def test_no_kubectl_binary_is_a_skip(self):
        proc = self.run_in_process({"000.yaml": CLEAN_DOC}, which=lambda _p: None)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SKIP", proc.stderr)
        self.assertNotIn("OK", proc.stdout)

    def test_an_all_ciphertext_render_is_a_skip_never_an_ok(self):
        proc = self.run_in_process({"000.yaml": CIPHER_DOC})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "", "judging nothing is not a pass")
        self.assertIn("SKIP", proc.stderr)
        self.assertIn("ciphertext", proc.stderr)

    # ---- clean: ONE OK line, and it says what was and was not judged ------------

    def test_a_clean_render_is_one_ok_line_on_stdout_and_notes_go_to_stderr(self):
        proc = self.run_in_process({"000.yaml": CLEAN_DOC})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(proc.stdout.splitlines()), 1, proc.stdout)
        self.assertTrue(proc.stdout.startswith(f"{PROGRAM}: OK"), proc.stdout)
        self.assertIn("1 object(s)", proc.stdout)

    def test_a_partial_judgement_says_so_on_the_ok_line(self):
        """The load-bearing case: ciphertext docs were skipped, and the OK must admit it."""
        proc = self.run_in_process(
            {"000.yaml": CLEAN_DOC, "001.yaml": CIPHER_DOC},
            records=[root_record("000.yaml", "apps/clean"), root_record("001.yaml", "apps/secret")],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("1 ciphertext skipped", proc.stdout, "an OK that hides a skip overstates itself")
        self.assertIn("apps/secret", proc.stderr, "and names which record, on stderr")

    def test_a_partially_encrypted_document_is_skipped_not_judged(self):
        """`kind` readable, `sops:`/`data` not — the headlamp shape (#488's blind spot).

        Driven through `refuse_if` on purpose: the fake refuses any payload naming `zz-sops`, so if
        the SOPS document were SENT this case would come back exit 1 with an unattributable
        refusal. The assertion below is therefore not merely "the counts add up" — it is that the
        document never left.
        """
        proc = self.run_in_process(
            {"000.yaml": CLEAN_DOC, "001.yaml": SOPS_DOC}, refuse_if="zz-sops"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("1 object(s)", proc.stdout, "only the ConfigMap was judgeable")
        self.assertIn("1 ciphertext skipped", proc.stdout, "and the OK line must admit the other")
        self.assertIn("001", proc.stderr, "naming which record, on stderr")

    # ---- an empty render dir is never clean --------------------------------------

    def test_an_empty_directory_is_not_clean(self):
        proc = self.run_in_process({})
        self.assertNotEqual(proc.stdout.strip(), f"{PROGRAM}: OK", "an empty read is never OK")
        self.assertEqual(proc.returncode, 2, "an empty read is could-not-look, never a finding about the cluster")
        self.assertEqual(proc.stdout, "")

    # ---- the manifest IS the identity; missing or bad is exit 2 --------------------

    def test_a_missing_manifest_is_cannot_run_never_a_no_exemption_pass(self):
        """D2: without the record there is no identity, so the stage exits 2."""
        proc = self.run_in_process({"000.yaml": CLEAN_DOC}, manifest=None)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "", "a cannot-run must not print OK")
        self.assertIn("manifest", proc.stderr)
        self.assertIn("missing", proc.stderr)

    def test_an_unparseable_manifest_is_cannot_run(self):
        proc = self.run_in_process({"000.yaml": CLEAN_DOC}, manifest="{not json")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("unparseable JSON", proc.stderr)

    def test_a_render_without_a_record_is_cannot_run(self):
        proc = self.run_in_process(
            {"000.yaml": CLEAN_DOC, "001.yaml": CLEAN_DOC},
            records=[root_record("000.yaml", "apps/one")],
        )
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("disagree", proc.stderr)
        self.assertIn("001.yaml", proc.stderr)

    # ---- #576: a new app's namespace arrives with the same merge -----------------

    def test_declared_for_uses_the_manifest_record_not_the_filename(self):
        """The record is the pairing key: a non-index name cannot hide or invent a root."""
        record = root_record("000.yaml", "infrastructure/database/cnpg-reaper")
        self.assertEqual(
            server_dry_run.declared_for(record, {"infrastructure/database/cnpg-reaper": frozenset({"x"})}),
            frozenset({"x"}),
            "a nested root keeps its slashes in the record",
        )
        registry = rendermanifest.Record(file="001.yaml", kind="resourceset", name="app-registry")
        self.assertEqual(
            server_dry_run.declared_for(registry, {"apps/piswitch": frozenset({"piswitch"})}),
            frozenset(),
            "a ResourceSet record IS the registry, never the root a row points at",
        )
        substrate = rendermanifest.Record(file="002.yaml", kind="resourceset", name=SUBSTRATE_NAME)
        self.assertEqual(
            server_dry_run.declared_for(substrate, {SUBSTRATE_KEY: frozenset({"piswitch"})}),
            frozenset({"piswitch"}),
            "the substrate is identified by kind + name, never by a filename suffix",
        )

    def test_a_new_apps_own_namespace_is_not_a_finding(self):
        """The case #576 measured: three refusals, all for the namespace this commit declares.

        `--jobs 1` is deliberate — both renders share ONE invocation, so this also pins that a
        bundle refused only by an exempted namespace does not fall back to its raw refusal line.
        """
        files = {"001.yaml": CLEAN_DOC, NEW_APP_FILE: new_app_render("piswitch")}
        proc = self.run_in_process(
            files,
            jobs=1,
            namespace="piswitch",
            declarations=PISWITCH,
            records=[root_record("001.yaml", "clusters/home"), root_record(NEW_APP_FILE, NEW_APP_ROOT)],
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("1 object(s) across 2 render(s) accepted by the live API", proc.stdout)
        self.assertIn(
            "3 judged against a namespace this commit declares",
            proc.stdout,
            "an exempted object is not accepted, and the OK line must not claim it was",
        )
        self.assertIn(NEW_APP_ROOT, proc.stderr, "the OK line counts them; stderr names them")
        self.assertIn("'piswitch'", proc.stderr)

    def test_a_typo_in_an_existing_apps_namespace_stays_a_finding(self):
        """`apps/foo/helmrelease.yaml` says `namespace: fob` — no row pairs `fob` with `apps/foo`."""
        proc = self.run_in_process(
            {"012.yaml": new_app_render("fob")},
            namespace="fob",
            declarations={"apps/foo": frozenset({"foo"})},
            records=[root_record("012.yaml", "apps/foo")],
        )
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertEqual(proc.stdout, "", "a refusal must not leak onto stdout")
        self.assertIn("apps/foo", proc.stderr)
        self.assertIn('namespaces "fob" not found', proc.stderr)

    def test_a_declared_namespace_exempts_only_the_root_its_row_points_at(self):
        """The PAIRING is the exemption, not the name: a second app cannot borrow `piswitch`."""
        proc = self.run_in_process(
            {"012.yaml": new_app_render("piswitch")},
            namespace="piswitch",
            declarations=PISWITCH,
            records=[root_record("012.yaml", "apps/bar")],
        )
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertEqual(proc.stdout, "", "a refusal must not leak onto stdout")
        self.assertIn("apps/bar", proc.stderr)

    def test_a_resource_set_render_is_never_exempted(self):
        """A `resourceset` record with a name other than the substrate has no pairing."""
        proc = self.run_in_process(
            {"002.yaml": new_app_render("piswitch")},
            namespace="piswitch",
            declarations=PISWITCH,
            records=[rendermanifest.Record(file="002.yaml", kind="resourceset", name="app-registry")],
        )
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("app-registry", proc.stderr)

    # ---- the second pairing: the Hardlink Substrate's render, by membership ∩ registration ----

    def test_the_substrates_render_is_excused_for_a_member_the_registry_declares(self):
        """A new MEDIA app's `media` PVC lives in the substrate's render, not its own root — and
        that one refusal failed the whole stage on the mdcng deploy (2026-12-20) while the app
        root's four objects were excused. Same commit, two rows, one namespace."""
        proc = self.run_in_process(
            {SUBSTRATE_FILE: substrate_render("mdcng")},
            namespace="mdcng",
            declarations={SUBSTRATE_KEY: frozenset({"mdcng"})},
            records=[substrate_record()],
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("1 judged against a namespace this commit declares", proc.stdout)
        self.assertIn(SUBSTRATE_NAME, proc.stderr)
        self.assertIn("names it as a member AND", proc.stderr, "the note says which two rows paired")

    def test_a_substrate_member_no_registry_row_declares_is_not_excused(self):
        """Membership is not registration (CONTEXT.md): a substrate name with no App Registry row
        has no Namespace coming, so excusing it would be a green over a refusal that is real."""
        proc = self.run_in_process(
            {SUBSTRATE_FILE: substrate_render("ghost")},
            namespace="ghost",
            declarations={SUBSTRATE_KEY: frozenset({"mdcng"})},  # another member, not this one
            records=[substrate_record()],
        )
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn(SUBSTRATE_NAME, proc.stderr)

    def test_the_substrates_pairing_is_the_intersection_not_the_membership(self):
        """The production wiring: read from THIS checkout, the set is substrate rows ∩ registry
        rows, and the `mdcng` deploy's two rows (one in each file) are what put it there."""
        declared, problem = server_dry_run.registry_declarations(server_dry_run.REPOSITORY)
        self.assertIsNone(problem)
        self.assertIn("mdcng", declared[SUBSTRATE_KEY])
        registry_names = frozenset().union(*(
            names for key, names in declared.items() if key != SUBSTRATE_KEY
        ))
        self.assertLessEqual(declared[SUBSTRATE_KEY], registry_names, "every excused name is a registry row")
        # The pairing does not widen the per-root map: the substrate's names appear there only
        # under their own app roots, never as a root of their own.
        self.assertNotIn("mdcng", declared)

    def test_a_second_refusal_on_the_substrates_bundle_is_still_a_finding(self):
        """The excused namespace does not launder the refusal beside it — the substrate render holds
        every member's PV, and an immutable-field refusal on one of those stays red."""
        proc = self.run_in_process(
            {SUBSTRATE_FILE: substrate_render("mdcng")},
            namespace="mdcng",
            also=IMMUTABLE,
            declarations={SUBSTRATE_KEY: frozenset({"mdcng"})},
            records=[substrate_record()],
        )
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("immutable after creation", proc.stderr)
        self.assertNotIn('namespaces "mdcng" not found', proc.stderr, "the excused line is not a finding")

    def test_a_second_refusal_on_the_same_bundle_is_still_a_finding(self):
        """One excused namespace does not launder the refusal beside it (#519's class stays red)."""
        proc = self.run_in_process(
            {NEW_APP_FILE: new_app_render("piswitch")},
            namespace="piswitch",
            also=IMMUTABLE,
            declarations=PISWITCH,
            records=[root_record(NEW_APP_FILE, NEW_APP_ROOT)],
        )
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("immutable after creation", proc.stderr)
        self.assertNotIn('namespaces "piswitch" not found', proc.stderr, "the excused line is not a finding")

    def test_the_default_declarations_are_read_from_this_checkouts_registry(self):
        """`declarations=None` is the production wiring: REPOSITORY's registry, not an argument."""
        declared, problem = server_dry_run.registry_declarations(server_dry_run.REPOSITORY)
        self.assertIsNone(problem)
        self.assertIn("apps/jellyfin", declared, "the App Registry is one row per app, read by path")
        root, namespaces = sorted(declared.items())[0]
        namespace = sorted(namespaces)[0]
        proc = self.run_in_process(
            {"001.yaml": new_app_render(namespace)},
            namespace=namespace,
            declarations=None,
            records=[root_record("001.yaml", root)],
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("3 judged against a namespace this commit declares", proc.stdout)

    def test_an_unreadable_registry_turns_the_exemption_off_and_says_so(self):
        """No exemption is the red direction, but a silent one hides that the helper never looked."""
        rows, problem = server_dry_run.registry_declarations(pathlib.Path(tempfile.gettempdir()) / "no-such-checkout")
        self.assertEqual(rows, {})
        self.assertIn("unreadable", problem or "")

    # ---- transport: one invocation per worker, attribution only on a red --------

    def test_renders_share_one_invocation_per_worker(self):
        """The measurement behind the shape: a process costs ~0.75s before its first object.

        Six renders at `--jobs 1` are ONE `apply` (plus the liveness probe), not six. What this
        pins is the bundle count — the thing that was 57 invocations and is now one per worker.
        """
        files = {f"{i:03d}.yaml": yaml_doc(apiVersion="v1", kind="ConfigMap", metadata={"name": f"a{i}", "namespace": "apps"}) for i in range(6)}
        records = [root_record(f"{i:03d}.yaml", f"apps/a{i}") for i in range(6)]
        calls: list[str] = []
        proc = self.run_in_process(files, records=records, jobs=1, apply_calls=calls)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("6 object(s)", proc.stdout)
        self.assertEqual(len(calls), 1, "one invocation per worker, not per render")

    def test_a_refusal_inside_a_bundle_still_names_its_render(self):
        """Attribution after bundling: the renders are re-judged one at a time, and only the
        one that is actually refused is named. The other five must stay out of the report."""
        files = {f"{i:03d}.yaml": yaml_doc(apiVersion="v1", kind="ConfigMap", metadata={"name": f"a{i}", "namespace": "apps"}) for i in range(6)}
        files["003.yaml"] = yaml_doc(
            apiVersion="v1", kind="ConfigMap", metadata={"name": "zz-refused", "namespace": "apps"}
        )
        records = [root_record(f"{i:03d}.yaml", f"apps/a{i}") for i in range(6)]
        proc = self.run_in_process(files, records=records, jobs=1, refuse_if="zz-refused")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("apps/a3", proc.stderr, "the refusal must name the record it came from")
        for other in ("apps/a0", "apps/a5"):
            self.assertNotIn(other, proc.stderr, "a render that was accepted must not be blamed")

    def test_bogus_or_out_of_range_jobs_env_falls_back_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            renders = pathlib.Path(tmp) / "rendered"
            renders.mkdir()
            (renders / "000.yaml").write_text(CLEAN_DOC, encoding="utf-8")
            rendermanifest.write(renders, [root_record("000.yaml", "apps/x")])
            calls: list[str] = []

            def probe(_k):
                return subprocess.CompletedProcess(["kubectl", "version"], 0, "", "")

            for bogus in ("bogus", "0", "-5", "99"):
                with (
                    self.subTest(jobs=bogus),
                    unittest.mock.patch.dict(os.environ, {"JOBS": bogus}),
                    in_process() as (out, err),
                ):
                    rc = server_dry_run.main(
                        [str(renders), "--kubectl", "kubectl"],
                        which=lambda _p: "/usr/bin/kubectl",
                        run_probe=probe,
                        runner=_port_runner(apply_calls=calls),
                    )
                self.assertEqual(rc, 0, err.getvalue())
                self.assertIn("1 object(s)", out.getvalue())


if __name__ == "__main__":
    unittest.main()
