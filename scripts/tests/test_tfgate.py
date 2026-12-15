"""Contract tests for `scripts/tfgate.py` and its one shell adapter (offline, #474).

THE SEAM IS `Deps`. Every decision this module makes ends at something it does not own, so a
case injects those things and reads what happened: a `ScriptedRunner` (a rule table answered
in memory, every call recorded) and a `MemoryStore` (a dict of object URL to bytes, plus the
four ways an S3 owes a caller an apology — a failed read, a 404, a refused upload, a lost
response). What is asserted is the GATE: which credential reached which process, which answer
stopped the run, and what the run said.

WHY THAT REPLACED A SERVER. Until #474 this suite stood up a threaded HTTP server speaking a
slice of S3, two real bare/worktree git repositories, a `mise` written for the occasion and
five symlinked `SYSTEM_TOOLS` on a private PATH — to assert one sentence at a time, and every
one of those fixtures could fail for reasons that had nothing to do with the sentence. The
frictions were all in the fixture, not in the contract, which is what "isolate it behind
adapters" was asking for. Nothing in the old suite is dropped: each of its cases reappears
below against the port, and the three that had no case at all (curl's `--aws-sigv4` floor, the
`mise`-independent version pin, the shim path) now have one.

WHAT IS STILL A REAL FILE ON PURPOSE. The repository the gate guards — `.sops.yaml`,
`backend.tf`, `.mise/config.toml`, the encrypted credential files — stays on disk. Those are
the module's SUBJECT, not a dependency being faked: `read_backend`, `read_age_recipient` and
`_pinned_terraform_version` are parsers of exactly that text, and a case that faked the
filesystem would stop asserting them.

THE SHELL FILES. `scripts/bin/terraform` is the one adapter left — a `tfgate.py shim` call, and
its five answers live in `test_shim.py`, at the PATH boundary where they actually happen (#546
retired the two `exec uv run … tfgate.py <cmd>` pass-throughs; `mise run tf-apply` and
`tf-snapshot` now name this module directly, which the CLI cases at the bottom pin).

Usage: uv run --quiet --locked scripts/tests/test_tfgate.py   (stage `validate:test-tfgate`)
"""

from __future__ import annotations

import datetime
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import tomllib
import unittest
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import redirect_stderr
from contextlib import redirect_stdout
from dataclasses import replace
from typing import NamedTuple

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
TFGATE = SCRIPTS / "tfgate.py"
# The retired pass-throughs (#546): the gate is an entry point, not something a wrapper forwards to.
RETIRED_ADAPTERS = (SCRIPTS / "tf-apply.sh", SCRIPTS / "tf-snapshot.sh")
MISE_CONFIG = SCRIPTS.parent / ".mise" / "config.toml"

sys.path.insert(0, str(SCRIPTS))
import tfgate  # noqa: E402

Command = tfgate.Command


# ---------------------------------------------------------------------------
# The two fakes: what a run reaches outside itself
# ---------------------------------------------------------------------------


def answers(program: str, *words: str) -> Callable[[list[str]], bool]:
    """Matches an argv whose binary is `program` (by basename) and carries every `words`.

    By basename rather than by string so a case can point `find_terraform` at an absolute
    path — which is what the real lookup returns — without every rule having to learn it.
    """

    def matches(argv: list[str]) -> bool:
        return bool(argv) and pathlib.Path(argv[0]).name == program and all(w in argv for w in words)

    return matches


class Call(NamedTuple):
    """One recorded invocation — the whole visible surface of a `Runner` call."""

    argv: tuple[str, ...]
    cwd: pathlib.Path | None
    env: dict[str, str]
    output: str


class ScriptedRunner:
    """An in-memory `Runner`: a rule table in, every call recorded out.

    Deliberately NOT forgiving — an argv no rule matches raises, naming it. A suite that
    silently succeeded on a command nobody wrote a rule for would be asserting a branch the
    test never took, which is the failure mode `sops-stub.py` states the same way and for the
    same reason. Rules are tried in order, so a case overrides the standard answer by
    PREPENDING a more specific rule (`rules.insert(0, ...)`).
    """

    def __init__(self, rules: Sequence[tuple[Callable[[list[str]], bool], object]]) -> None:
        self.rules = list(rules)
        self.calls: list[Call] = []

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: pathlib.Path | None = None,
        env: Mapping[str, str],
        output: str = "capture",
    ) -> Command:
        words = list(argv)
        self.calls.append(Call(tuple(words), cwd, dict(env), output))
        for matches, answer in self.rules:
            if matches(words):
                if callable(answer):
                    return answer(words, cwd, env)  # type: ignore[no-any-return]
                return answer  # type: ignore[return-value]
        raise AssertionError(f"no rule answers {words}")

    def calls_of(self, program: str, *words: str) -> list[Call]:
        """Every call to `program` (optionally narrowed by `words`), in order."""
        matches = answers(program, *words)
        return [call for call in self.calls if matches(list(call.argv))]


class MemoryStore:
    """An in-memory `ObjectStore`: a dict of URL to bytes, and the ways a network lies.

    Each knob is a state the R2 path must survive, and each was a branch of the obsolete
    HTTP double: `fetch_failures` (a 5xx/transport loss on a read), `store_status` (a decided
    refusal — 403 for a token that does not name the bucket), `drop_next_store_response` (the
    PUT lands and the answer never comes back), `size_failures` (a HEAD that never answers)
    and `size_override` (a read-back that disagrees with what was uploaded).
    """

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.requests: list[tuple[str, str]] = []
        self.fetch_failures = 0
        self.store_status: str | None = None
        self.drop_next_store_response = False
        self.size_failures = 0
        self.size_override: int | None = None
        self.received: list[tuple[str, str]] = []

    def fetch(self, url: str) -> tfgate.Fetched:
        self.requests.append(("GET", url))
        if self.fetch_failures > 0:
            self.fetch_failures -= 1
            return tfgate.Fetched(status="500")
        body = self.objects.get(url)
        if body is None:
            return tfgate.Fetched(status="404")
        return tfgate.Fetched(body=body or None, status="200")

    def store(self, url: str, data: bytes) -> tfgate.Stored:
        self.requests.append(("PUT", url))
        if self.store_status is not None:
            return tfgate.Stored(status=self.store_status)
        self.objects[url] = data
        if self.drop_next_store_response:
            self.drop_next_store_response = False
            return tfgate.Stored(status="")
        return tfgate.Stored(status="200")

    def size(self, url: str) -> int | None:
        self.requests.append(("HEAD", url))
        if self.size_failures > 0:
            self.size_failures -= 1
            return None
        body = self.objects.get(url)
        if body is None:
            return None
        return len(body) if self.size_override is None else self.size_override


# ---------------------------------------------------------------------------
# The checkout the gate guards — real files, because parsing them IS the subject
# ---------------------------------------------------------------------------

R2_DOCUMENT = "TF_BACKEND_ACCESS_KEY_ID: ak-test\nTF_BACKEND_SECRET_ACCESS_KEY: sk-test\n"
REGISTRY_DOCUMENT = "GHCR_USERNAME: ghcr-u\nGHCR_TOKEN: ghcr-t\n"
EDGE_DOCUMENT = "CLOUDFLARE_API_TOKEN: cf-tok\nTF_VAR_access_allowed_idp_ids: '[\"idp-one\"]'\n"
RECIPIENT = "age1testrecipient000000000000000000000000000"

# The URLs a run builds: `f"{endpoint}/{bucket}/{key}"`, exactly as `run_snapshot` derives them
# from `backend.tf`. Named once because the fakes key their dicts by URL and every assertion
# about what was read or written quotes one.
ENDPOINT = "http://127.0.0.1:9000"
S3 = f"{ENDPOINT}/home-ops-tfstate"
STATE = f"{S3}/terraform/terraform.tfstate"
EDGE_STATE = f"{S3}/terraform/cloudflare/terraform.tfstate"
STAMP = "20261202T120000Z"  # what the injected clock answers, so every key is predictable


def archive_key(slug: str = "terraform") -> str:
    """The key a run writes for this clock and root — `archive/<slug>-<stamp>.tfstate.age`."""
    return f"archive/{slug}-{STAMP}.tfstate.age"


ARCHIVE = f"{S3}/{archive_key()}"
EDGE_ARCHIVE = f"{S3}/{archive_key('terraform-cloudflare')}"


def backend_tf(key: str, endpoint: str) -> str:
    return (
        "terraform {\n"
        '  backend "s3" {\n'
        '    bucket = "home-ops-tfstate"\n'
        f'    key = "{key}"\n'
        f'    endpoints = {{ s3 = "{endpoint}" }}\n'
        "  }\n"
        "}\n"
    )


class GateCase(unittest.TestCase):
    """A checkpoint-shaped repo plus the two fakes, wired the way `tfgate` asks for them.

    The knobs below are attributes rather than constructor arguments so a case can flip one
    on `self` and have `rules()` answer differently — and a case that needs a single unusual
    answer prepends a rule instead, which is one line at the point of the assertion.
    """

    # -- knobs the standard rules read ------------------------------------
    pin = "1.17.3"  # what .mise/config.toml declares
    tf_version = "1.17.3"  # what the terraform binary answers
    dirty = False
    upstream = True
    fetch_failures = 0
    init_rc = 0
    plan_rc = 0
    plan_json = '{"resource_changes": []}'
    show_rc = 0
    apply_rc = 0
    spegel_rc = 0
    answer = "y"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.write_repo()
        self.store = MemoryStore()
        self.env = self.build_env()
        self.asked: list[str] = []
        self.runner = ScriptedRunner(self.rules())
        self.deps = tfgate.Deps(
            runner=self.runner,
            store_for=self.store_for,
            find_terraform=lambda _root, _env: "terraform",
            sleep=lambda _seconds: None,
            now=lambda: datetime.datetime(2026, 12, 2, 12, 0, 0, tzinfo=datetime.timezone.utc),
            ask=self.ask,
        )

    # -- the tree ---------------------------------------------------------

    def write_repo(self) -> None:
        (self.repo / ".mise").mkdir(parents=True)
        (self.repo / ".mise" / "config.toml").write_text(
            f'[tools]\nterraform = "{self.pin}"\n', encoding="utf-8"
        )
        (self.repo / ".sops.yaml").write_text(
            f"creation_rules:\n  - path_regex: '\\.sops\\.yaml$'\n    age: {RECIPIENT}\n",
            encoding="utf-8",
        )
        (self.repo / "terraform" / "cloudflare").mkdir(parents=True)
        # The Cluster Domain (ADR-0082): the gate reads it for BOTH roots now, so a fixture
        # without it would fail before reaching the case each test is about. Flat on purpose —
        # `read_cluster_domain` reads `data.` (the real ConfigMap) or the top level (this).
        (self.repo / "clusters" / "home" / "flux-system").mkdir(parents=True)
        (self.repo / "clusters" / "home" / "flux-system" / "cluster-settings.sops.yaml").write_text(
            "cluster_domain: example.test\n", encoding="utf-8"
        )
        (self.repo / "terraform" / "r2-credentials.sops.yaml").write_text(R2_DOCUMENT, encoding="utf-8")
        (self.repo / "terraform" / "registry-credentials.sops.yaml").write_text(
            REGISTRY_DOCUMENT, encoding="utf-8"
        )
        (self.repo / "terraform" / "cloudflare" / "secrets.sops.yaml").write_text(
            EDGE_DOCUMENT, encoding="utf-8"
        )
        (self.repo / "terraform" / "backend.tf").write_text(
            backend_tf("terraform/terraform.tfstate", ENDPOINT), encoding="utf-8"
        )
        (self.repo / "terraform" / "cloudflare" / "backend.tf").write_text(
            backend_tf("terraform/cloudflare/terraform.tfstate", ENDPOINT),
            encoding="utf-8",
        )

    def build_env(self) -> dict[str, str]:
        """A controlled caller environment: no ambient credential can make a case pass."""
        return {
            "PATH": "/usr/bin:/bin",
            "PROXMOX_VE_ENDPOINT": "https://pve.local:8006",
            "PROXMOX_VE_API_TOKEN": "tok",
            "PROXMOX_VE_INSECURE": "true",
        }

    # -- the answers ------------------------------------------------------

    def rules(self) -> list[tuple[Callable[[list[str]], bool], object]]:
        """The standard answers for a clean checkout, a clean plan and a clean upload."""

        def fetch(_argv, _cwd, _env):
            if self.fetch_failures > 0:
                self.fetch_failures -= 1
                return Command(1)
            return Command(0)

        return [
            (answers("git", "fetch"), fetch),
            # `diff --cached` FIRST: `answers("git", "diff")` matches it too.
            (answers("git", "diff", "--cached"), lambda *_: Command(1 if self.dirty else 0)),
            (answers("git", "diff"), lambda *_: Command(1 if self.dirty else 0)),
            (
                answers("git", "rev-parse"),
                lambda *_: Command(0, b"origin/main\n") if self.upstream else Command(128),
            ),
            (answers("git", "merge"), lambda *_: Command(0)),
            (answers("sops", "-d"), lambda argv, _cwd, _env: decrypt(argv[-1])),
            (answers("sops", "-e"), lambda _argv, cwd, _env: encrypt(cwd)),
            (
                answers("terraform", "version"),
                lambda *_: Command(0, f"Terraform v{self.tf_version}\n".encode()),
            ),
            (answers("terraform", "init"), lambda *_: Command(self.init_rc)),
            (answers("terraform", "providers"), lambda *_: Command(0)),
            (answers("terraform", "plan"), lambda *_: Command(self.plan_rc)),
            (
                answers("terraform", "show"),
                lambda *_: Command(self.show_rc, self.plan_json.encode()),
            ),
            (answers("terraform", "apply"), lambda *_: Command(self.apply_rc)),
            (answers("mise", "run"), lambda *_: Command(self.spegel_rc)),
        ]

    def store_for(self, access_key: str, secret_key: str, env: Mapping[str, str]) -> MemoryStore:
        """The `store_for` factory, recording the pair it was handed (and the env)."""
        self.store.received.append((access_key, secret_key))
        return self.store

    def ask(self, prompt: str) -> str:
        self.asked.append(prompt)
        return self.answer

    # -- the two runs -----------------------------------------------------

    def apply(self, root: str = "terraform") -> int:
        return tfgate.run_apply(self.repo, root, environ=self.env, deps=self.deps)

    def snapshot(self, root: str = "terraform") -> int:
        return tfgate.run_snapshot(self.repo, root, environ=self.env, deps=self.deps)

    def tf_env(self, *words: str) -> list[dict[str, str]]:
        return [call.env for call in self.runner.calls_of("terraform", *words)]

    def archived(self, slug: str = "terraform") -> list[str]:
        """The archive objects a run wrote, by full URL."""
        return sorted(url for url in self.store.objects if f"/archive/{slug}-" in url)

    def decryptions(self, name: str = "r2-credentials.sops.yaml") -> list[Call]:
        """The `sops -d` calls about ONE file — a run decrypts several, one key each."""
        return [call for call in self.runner.calls_of("sops", "-d") if call.argv[-1].endswith(name)]


def decrypt(path: str) -> Command:
    """The `sops -d --output-type json` answer: a fixture is a flat `KEY: value` document."""
    doc: dict[str, str] = {}
    for line in pathlib.Path(path).read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition(":")
        if sep:
            doc[key.strip()] = value.strip().strip("'\"")
    return Command(0, json.dumps(doc).encode())


def encrypt(cwd: pathlib.Path | None) -> Command:
    """The `sops -e --output-type binary` answer: `state.json` in the cwd, marked as encrypted."""
    assert cwd is not None, "sops must be run inside the run's temporary directory"
    return Command(0, b"SOPS-AGE:" + RECIPIENT.encode() + (cwd / "state.json").read_bytes())


# ---------------------------------------------------------------------------
# The readers: `tfread` over the checkout's own text
# ---------------------------------------------------------------------------


class BackendReaderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = pathlib.Path(self.tmp.name) / "backend.tf"

    def test_reads_backend_ignoring_comments(self) -> None:
        self.path.write_text(
            '# terraform { backend "s3" { bucket = "wrong" } }\n'
            "terraform {\n"
            '  backend "s3" {\n'
            '    bucket = "home-ops-tfstate"\n'
            '    key    = "terraform/terraform.tfstate"\n'
            "    endpoints = {\n"
            '      s3 = "https://acct.r2.cloudflarestorage.com/"\n'
            "    }\n"
            "  }\n"
            "}\n",
            encoding="utf-8",
        )
        cfg = tfgate.read_backend(self.path)
        self.assertEqual(cfg.bucket, "home-ops-tfstate")
        self.assertEqual(cfg.key, "terraform/terraform.tfstate")
        self.assertEqual(cfg.endpoint, "https://acct.r2.cloudflarestorage.com")

    def test_missing_or_malformed_backend_raises_gate_error(self) -> None:
        with self.assertRaises(tfgate.GateError):
            tfgate.read_backend(self.path)

        self.path.write_text('terraform { backend "s3" { bucket = "b" } }\n', encoding="utf-8")
        with self.assertRaises(tfgate.GateError):
            tfgate.read_backend(self.path)

        self.path.write_text(
            'terraform {\n  backend "s3" {\n    bucket = "b"\n    key = "k"\n'
            '    endpoints = { s3 = "http://insecure.example.com" }\n  }\n}\n',
            encoding="utf-8",
        )
        with self.assertRaises(tfgate.GateError):
            tfgate.read_backend(self.path)


class SopsJsonReaderTest(unittest.TestCase):
    """`read_sops_json`: one decryption, then every key it needs — non-empty and as pairs."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.env = {"PATH": "/usr/bin:/bin"}

    def reader(self, path: pathlib.Path, **kwargs: object) -> tuple[dict[str, str], ScriptedRunner]:
        runner = ScriptedRunner([(answers("sops", "-d"), lambda argv, _cwd, _env: decrypt(argv[-1]))])
        data = tfgate.read_sops_json(path, kwargs.pop("required"), runner=runner, env=self.env, **kwargs)  # type: ignore[arg-type]
        return data, runner

    def test_single_pass_json_and_empty_value_rejected(self) -> None:
        creds = self.root / "r2-credentials.sops.yaml"
        creds.write_text(R2_DOCUMENT, encoding="utf-8")
        data, runner = self.reader(
            creds, required=("TF_BACKEND_ACCESS_KEY_ID", "TF_BACKEND_SECRET_ACCESS_KEY")
        )
        self.assertEqual(data["TF_BACKEND_ACCESS_KEY_ID"], "ak-test")
        self.assertEqual(len(runner.calls_of("sops")), 1, "one decryption answers every key")

        creds.write_text("TF_BACKEND_ACCESS_KEY_ID: \nTF_BACKEND_SECRET_ACCESS_KEY: sk\n", encoding="utf-8")
        with self.assertRaises(tfgate.GateError) as err:
            self.reader(creds, required=("TF_BACKEND_ACCESS_KEY_ID", "TF_BACKEND_SECRET_ACCESS_KEY"))
        self.assertIn("TF_BACKEND_ACCESS_KEY_ID", str(err.exception))

    def test_optional_dockerhub_pair_must_be_both_or_neither(self) -> None:
        reg = self.root / "registry.sops.yaml"
        reg.write_text("GHCR_USERNAME: u\nGHCR_TOKEN: t\nDOCKERHUB_TOKEN: dt\n", encoding="utf-8")
        with self.assertRaises(tfgate.GateError) as err:
            self.reader(
                reg,
                required=("GHCR_USERNAME", "GHCR_TOKEN"),
                optional_pairs=(("DOCKERHUB_USERNAME", "DOCKERHUB_TOKEN"),),
            )
        self.assertIn("ADR-0029", str(err.exception))

    def test_a_missing_file_is_refused_before_sops_is_asked(self) -> None:
        with self.assertRaises(tfgate.GateError):
            self.reader(self.root / "absent.sops.yaml", required=("X",))


class DestroyGuardTest(unittest.TestCase):
    def test_exempt_vs_non_exempt_and_invalid_json(self) -> None:
        exempt = frozenset({"proxmox_download_file"})
        self.assertFalse(tfgate.plan_has_non_exempt_delete('{"resource_changes": []}', exempt))
        self.assertFalse(
            tfgate.plan_has_non_exempt_delete(
                json.dumps(
                    {
                        "resource_changes": [
                            {"type": "proxmox_download_file", "change": {"actions": ["delete", "create"]}}
                        ]
                    }
                ),
                exempt,
            )
        )
        self.assertTrue(
            tfgate.plan_has_non_exempt_delete(
                json.dumps(
                    {
                        "resource_changes": [
                            {"type": "proxmox_virtual_environment_vm", "change": {"actions": ["delete"]}}
                        ]
                    }
                ),
                exempt,
            )
        )
        with self.assertRaises(tfgate.GateError):
            tfgate.plan_has_non_exempt_delete("{not-json", exempt)


class VersionPinTest(GateCase):
    """The pin is a fact about the checkout, read from the checkout — not from `mise` (#474)."""

    def test_the_pin_is_read_from_the_checkouts_own_config(self) -> None:
        self.assertEqual(tfgate._pinned_terraform_version(self.repo), "1.17.3")

    def test_a_mismatched_binary_refuses_and_mise_is_never_run(self) -> None:
        self.tf_version = "1.16.0"
        with self.assertRaises(tfgate.GateError) as err:
            self.apply()
        self.assertIn("mise pins 1.17.3", str(err.exception))
        self.assertEqual(self.runner.calls_of("mise"), [], "the pin never comes from a subprocess")

    def test_a_checkout_with_no_pin_refuses_rather_than_skipping_the_check(self) -> None:
        (self.repo / ".mise" / "config.toml").write_text("[tools]\nsops = '3.13.3'\n", encoding="utf-8")
        with self.assertRaises(tfgate.GateError) as err:
            self.apply()
        self.assertIn("no terraform version", str(err.exception))

    def test_an_absent_config_refuses(self) -> None:
        (self.repo / ".mise" / "config.toml").unlink()
        with self.assertRaises(tfgate.GateError) as err:
            self.apply()
        self.assertIn("cannot read the terraform pin", str(err.exception))


# ---------------------------------------------------------------------------
# The snapshot: read, encrypt, upload, read back
# ---------------------------------------------------------------------------


class SnapshotTest(GateCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.objects[STATE] = b'{"version":4,"serial":7}'
        self.store.objects[EDGE_STATE] = b'{"version":4,"serial":3}'

    def test_happy_path_pushes_an_encrypted_object_and_uses_the_decrypted_pair(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(self.snapshot(), 0)
        self.assertIn(f"tf-snapshot: pushed {archive_key()}", out.getvalue())
        (key,) = self.archived()
        self.assertEqual(key, ARCHIVE)
        self.assertTrue(self.store.objects[key].startswith(b"SOPS-AGE:" + RECIPIENT.encode()))
        self.assertEqual(self.store.received, [("ak-test", "sk-test")], "the store gets the pair SOPS gave")
        self.assertEqual(len(self.decryptions()), 1, "single-pass decryption")

    def test_the_cloudflare_root_gets_its_own_slug_and_key(self) -> None:
        self.assertEqual(self.snapshot("terraform/cloudflare"), 0)
        self.assertEqual(self.archived("terraform-cloudflare"), [EDGE_ARCHIVE])
        self.assertEqual(self.store.requests[0], ("GET", EDGE_STATE))

    def test_bucket_override_and_404_fails_fast(self) -> None:
        env = {**self.env, "TF_SNAPSHOT_BUCKET": "other-bucket"}
        with self.assertRaises(tfgate.GateError) as err:
            tfgate.run_snapshot(self.repo, "terraform", environ=env, deps=self.deps)
        self.assertIn("no state object at other-bucket/terraform/terraform.tfstate", str(err.exception))
        self.assertEqual(self.store.requests, [("GET", f"{ENDPOINT}/other-bucket/terraform/terraform.tfstate")])

    def test_transient_get_error_and_lost_put_response_recover_via_head(self) -> None:
        self.store.fetch_failures = 1
        self.store.drop_next_store_response = True
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(self.snapshot(), 0)
        self.assertIn("WARNING the upload response was lost", err.getvalue())
        self.assertIn(f"tf-snapshot: pushed {archive_key()}", out.getvalue())
        puts = [request for request in self.store.requests if request[0] == "PUT"]
        self.assertEqual(len(puts), 1, "a lost response recovered via HEAD must not re-PUT")

    def test_403_on_put_refuses_at_once_and_size_mismatch_refuses(self) -> None:
        self.store.store_status = "403"
        with self.assertRaises(tfgate.GateError) as err:
            self.snapshot()
        self.assertIn("HTTP 403", str(err.exception))
        self.assertEqual(len([r for r in self.store.requests if r[0] == "PUT"]), 1, "a decided refusal is not retried")

        self.store.store_status = None
        self.store.size_override = 1
        with self.assertRaises(tfgate.GateError) as err2:
            self.snapshot()
        self.assertIn("reads back as 1 bytes", str(err2.exception))

    def test_an_unreachable_upload_says_the_snapshot_was_not_archived(self) -> None:
        self.store.store_status = ""  # every PUT dies at the transport, and no HEAD finds it
        with self.assertRaises(tfgate.GateError) as err:
            self.snapshot()
        self.assertIn("NOT archived", str(err.exception))
        self.assertEqual(len([r for r in self.store.requests if r[0] == "PUT"]), tfgate.ATTEMPTS)

    def test_a_read_back_that_never_answers_refuses_to_claim_success(self) -> None:
        # The PUT is accepted, then every HEAD dies: the run cannot say the object is there.
        original = self.store.store

        def store_then_blind(url: str, data: bytes) -> tfgate.Stored:
            self.store.size_failures = 999
            return original(url, data)

        self.store.store = store_then_blind  # type: ignore[method-assign]
        with self.assertRaises(tfgate.GateError) as err:
            self.snapshot()
        self.assertIn("could NOT VERIFY the upload", str(err.exception))

    def test_a_state_read_that_never_answers_says_which_key_and_why(self) -> None:
        self.store.fetch_failures = 999
        with self.assertRaises(tfgate.GateError) as err:
            self.snapshot()
        self.assertIn("could not read home-ops-tfstate/terraform/terraform.tfstate", str(err.exception))
        self.assertEqual(len([r for r in self.store.requests if r[0] == "GET"]), tfgate.ATTEMPTS)

    def test_an_empty_state_object_is_not_a_snapshot(self) -> None:
        self.store.objects[STATE] = b""
        with self.assertRaises(tfgate.GateError) as err:
            self.snapshot()
        self.assertIn("last: 200", str(err.exception), "the object was there and held nothing")


class CurlStoreTest(unittest.TestCase):
    """The production adapter's own answers — including the one that had no case before."""

    def store(self, *rules: tuple[Callable[[list[str]], bool], object]) -> tuple[tfgate.CurlObjectStore, ScriptedRunner]:
        runner = ScriptedRunner(rules)
        return tfgate.CurlObjectStore(runner, access_key="ak", secret_key="sk", env={"PATH": "/usr/bin"}), runner

    def test_a_curl_without_aws_sigv4_refuses_before_signing_anything(self) -> None:
        store, runner = self.store((answers("curl", "--help"), Command(0, b"Usage: curl ...")))
        with self.assertRaises(tfgate.GateError) as err:
            store.fetch("https://r2.example/bucket/key")
        self.assertIn("7.75", str(err.exception))
        self.assertEqual(len(runner.calls_of("curl")), 1, "refused before any request was signed")

    def test_the_check_is_asked_once_per_store(self) -> None:
        store, runner = self.store(
            (answers("curl", "--help"), Command(0, b"--aws-sigv4")),
            (answers("curl", "-w"), Command(0, b"404")),
        )
        self.assertFalse(store.fetch("https://r2.example/bucket/key").arrived)
        self.assertEqual(store.fetch("https://r2.example/bucket/other").status, "404")
        self.assertEqual(len(runner.calls_of("curl", "--help")), 1)

    def test_a_transport_failure_and_a_missing_object_are_different_answers(self) -> None:
        store, _ = self.store(
            (answers("curl", "--help"), Command(0, b"--aws-sigv4")),
            (answers("curl", "-o"), Command(7)),
        )
        fetched = store.fetch("https://r2.example/bucket/key")
        self.assertFalse(fetched.arrived)
        self.assertFalse(fetched.not_found, "a transport failure is not a 404")
        self.assertEqual(fetched.status, "")

    def test_the_token_goes_in_argv_not_the_environment(self) -> None:
        store, runner = self.store(
            (answers("curl", "--help"), Command(0, b"--aws-sigv4")),
            (answers("curl", "-I"), Command(0, b"HTTP/1.1 200\r\nContent-Length: 42\r\n")),
        )
        self.assertEqual(store.size("https://r2.example/bucket/key"), 42)
        (call,) = runner.calls_of("curl", "-I")
        self.assertIn("ak:sk", call.argv)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", call.env)


# ---------------------------------------------------------------------------
# The apply gate
# ---------------------------------------------------------------------------


class ApplyGateTest(GateCase):
    def test_dirty_worktree_refuses_before_terraform(self) -> None:
        self.dirty = True
        with self.assertRaises(tfgate.GateError) as err:
            self.apply()
        self.assertIn("dirty worktree", str(err.exception))
        self.assertEqual(self.runner.calls_of("terraform"), [])

    def test_empty_r2_key_refuses_at_preflight(self) -> None:
        (self.repo / "terraform" / "r2-credentials.sops.yaml").write_text(
            "TF_BACKEND_ACCESS_KEY_ID: \nTF_BACKEND_SECRET_ACCESS_KEY: sk\n", encoding="utf-8"
        )
        with self.assertRaises(tfgate.GateError) as err:
            self.apply()
        self.assertIn("TF_BACKEND_ACCESS_KEY_ID", str(err.exception))
        self.assertEqual(self.runner.calls_of("terraform"), [])

    def test_a_branch_with_no_upstream_is_refused(self) -> None:
        self.upstream = False
        with self.assertRaises(tfgate.GateError) as err:
            self.apply()
        self.assertIn("no upstream", str(err.exception))

    def test_an_unreachable_remote_is_refused_rather_than_read_as_divergence(self) -> None:
        self.fetch_failures = tfgate.ATTEMPTS
        with self.assertRaises(tfgate.GateError) as err:
            self.apply()
        self.assertIn("cannot reach the remote", str(err.exception))
        self.assertEqual(self.runner.calls_of("terraform"), [])

    def test_plan_no_changes_exits_0_without_apply(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(self.apply(), 0)
        self.assertIn("tf-apply: no changes.", out.getvalue())
        self.assertEqual(self.runner.calls_of("terraform", "apply"), [])
        self.assertEqual(len(self.decryptions()), 1, "one decryption of the R2 pair")

        (version,) = self.tf_env("version")
        self.assertNotIn("AWS_ACCESS_KEY_ID", version, "the version check sees no state credential")
        (init,) = self.tf_env("init")
        self.assertEqual(init["AWS_ACCESS_KEY_ID"], "ak-test")
        self.assertEqual(init["AWS_SECRET_ACCESS_KEY"], "sk-test")

    def test_the_real_terraform_is_used_even_when_the_shim_is_on_caller_path(self) -> None:
        """`find_terraform` decides; the shim is never re-entered per call (it decrypts once)."""
        calls: list[Mapping[str, str]] = []

        def finder(_root: pathlib.Path, env: Mapping[str, str]) -> str:
            calls.append(env)
            return "/opt/terraform/bin/terraform"

        deps = replace(self.deps, find_terraform=finder)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(tfgate.run_apply(self.repo, "terraform", environ=self.env, deps=deps), 0)
        self.assertEqual(len(calls), 1, "the binary is resolved once per run")
        self.assertEqual(
            self.runner.calls_of("terraform", "plan")[0].argv[0], "/opt/terraform/bin/terraform"
        )

    def test_destroy_guard_blocks_non_exempt_and_allows_exempt_then_aborts_on_n(self) -> None:
        self.plan_rc = 2
        self.plan_json = json.dumps(
            {"resource_changes": [{"type": "talos_machine_configuration", "change": {"actions": ["delete"]}}]}
        )
        err = io.StringIO()
        with redirect_stderr(err):
            rc = self.apply()
        self.assertEqual(rc, 1)
        self.assertIn("destroys or replaces", err.getvalue())
        self.assertFalse((self.repo / "terraform" / "tfplan").exists())

        self.plan_json = json.dumps(
            {"resource_changes": [{"type": "proxmox_download_file", "change": {"actions": ["delete", "create"]}}]}
        )
        self.answer = "n"
        out = io.StringIO()
        with redirect_stdout(out):
            rc2 = self.apply()
        self.assertEqual(rc2, 1)
        self.assertIn("tf-apply: aborted.", out.getvalue())
        self.assertEqual(self.asked, ["Apply the plan above? [y/N] "])

    def test_happy_apply_injects_provider_env_and_warns_if_snapshot_fails(self) -> None:
        self.plan_rc = 2
        self.store.objects[STATE] = b'{"version":4}'
        self.store.store_status = "403"  # the snapshot fails, the apply must still be a success
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = self.apply()
        self.assertEqual(rc, 0)
        self.assertIn("WARNING snapshot failed", err.getvalue())
        (apply_call,) = self.runner.calls_of("terraform", "apply")
        self.assertEqual(apply_call.argv[1:], ("apply", "tfplan"))
        self.assertEqual(apply_call.cwd, self.repo / "terraform")
        self.assertEqual(apply_call.env["AWS_ACCESS_KEY_ID"], "ak-test")
        self.assertEqual(apply_call.env["TF_VAR_ghcr_token"], "ghcr-t")
        self.assertEqual(apply_call.output, "inherit", "the plan and apply output is the operator's")
        self.assertFalse((self.repo / "terraform" / "tfplan").exists())

    def test_cloudflare_root_injects_edge_creds_and_archives_its_own_snapshot(self) -> None:
        self.plan_rc = 2
        self.store.objects[EDGE_STATE] = b'{"version":4}'
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self.apply("terraform/cloudflare"), 0)
        (apply_call,) = self.runner.calls_of("terraform", "apply")
        self.assertEqual(apply_call.env["CLOUDFLARE_API_TOKEN"], "cf-tok")
        self.assertEqual(apply_call.env["TF_VAR_access_allowed_idp_ids"], '["idp-one"]')
        self.assertNotIn("TF_VAR_ghcr_token", apply_call.env, "the edge root has no node registry")
        self.assertEqual(self.archived("terraform-cloudflare"), [EDGE_ARCHIVE])
        self.assertEqual(self.runner.calls_of("mise"), [], "the edge root has no spegel post-check")

    def test_a_failed_apply_raises_rather_than_reporting_success(self) -> None:
        self.plan_rc = 2
        self.apply_rc = 1
        with self.assertRaises(tfgate.GateError) as err:
            self.apply()
        self.assertIn("terraform apply failed (1)", str(err.exception))

    def test_a_failed_spegel_post_check_names_what_is_done_and_what_to_do(self) -> None:
        self.plan_rc = 2
        self.spegel_rc = 1
        self.store.objects[STATE] = b'{"version":4}'
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(tfgate.GateError) as err:
                self.apply()
        self.assertIn("APPLIED, post-check failed", str(err.exception))

    def test_an_unknown_root_is_a_usage_error_not_an_apply(self) -> None:
        with self.assertRaises(tfgate.GateError) as err:
            self.apply("terraform/nowhere")
        self.assertIn("usage:", str(err.exception))
        self.assertEqual(self.runner.calls, [])


class ShimTest(GateCase):
    """`run_shim` maps the pair into the exec'd environment — the same port, one call."""

    def test_the_pair_is_mapped_and_the_real_binary_is_exec_d(self) -> None:
        executed: list[tuple[str, list[str], Mapping[str, str]]] = []
        rc = tfgate.run_shim(
            self.repo,
            ["version"],
            environ=self.env,
            deps=self.deps,
            exec_fn=lambda binary, argv, env: executed.append((binary, argv, env)),
        )
        self.assertEqual(rc, 0)
        (binary, argv, env) = executed[0]
        self.assertEqual((binary, argv), ("terraform", ["terraform", "version"]))
        self.assertEqual(env["AWS_ACCESS_KEY_ID"], "ak-test")
        self.assertEqual(env["AWS_SECRET_ACCESS_KEY"], "sk-test")
        self.assertEqual(len(self.decryptions()), 1, "the shim decrypts once, not per call")


# ---------------------------------------------------------------------------
# The gate's CLI: it refuses an unknown root itself, and no adapter stands in front of it
# ---------------------------------------------------------------------------


class CliTest(unittest.TestCase):
    """The gate is reached directly (`mise run tf-apply` → `tfgate.py apply`), so its own argv
    contract is the contract: an unknown subcommand or root is refused with a usage line naming
    the command a person would type (#546).
    """

    def run_cli(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            cwd=str(SCRIPTS.parent),
            env={**os.environ, "PATH": f"{os.environ.get('PATH', '')}"},
            **kwargs,  # type: ignore[arg-type]
        )

    def test_no_subcommand_prints_usage(self) -> None:
        proc = self.run_cli([sys.executable, str(TFGATE)])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("usage: tfgate.py <apply|snapshot|shim>", proc.stderr)

    def test_an_unknown_subcommand_is_named(self) -> None:
        proc = self.run_cli([sys.executable, str(TFGATE), "reconcile"])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("unknown subcommand 'reconcile'", proc.stderr)

    def test_apply_refuses_an_unknown_root(self) -> None:
        proc = self.run_cli([sys.executable, str(TFGATE), "apply", "terraform/nowhere"])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("tf-apply: unknown root 'terraform/nowhere'", proc.stderr)
        self.assertIn("mise run tf-apply", proc.stderr)

    def test_snapshot_refuses_an_unknown_root(self) -> None:
        proc = self.run_cli([sys.executable, str(TFGATE), "snapshot", "nowhere"])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("tf-snapshot: no such root: nowhere", proc.stderr)
        self.assertIn("mise run tf-snapshot", proc.stderr)

    def test_no_adapter_stands_between_a_task_and_the_gate(self) -> None:
        """The property #546 bought: one name per entry point, and nothing forwarding to it."""
        for retired in RETIRED_ADAPTERS:
            self.assertFalse(retired.exists(), f"{retired.name} is back")
        tasks = tomllib.loads(MISE_CONFIG.read_text(encoding="utf-8"))["tasks"]
        for task, root in (("tf-apply", "terraform"), ("tf-cloudflare-apply", "terraform/cloudflare")):
            body = tasks[task]["run"]
            body = " ".join(body) if isinstance(body, list) else body
            self.assertIn(f"scripts/tfgate.py apply {root}", body)
            for retired in RETIRED_ADAPTERS:
                self.assertNotIn(retired.name, body)


if __name__ == "__main__":
    unittest.main()
