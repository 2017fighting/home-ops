#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["cryptography", "jsonschema", "pyyaml", "websockets"]
# ///
"""Contract tests for `scripts/tn-api.py audit` — the TrueNAS-side drift check (#180).

WHY THESE EXIST, and why the seam is where it is. The audit answers a question about an
appliance, so its own docstring says a live run is the only real verification — true, and it is
still what the check got before its first commit. But a live run proves the day it ran. What
it cannot stop is the next edit moving an exit code, leaking a line onto stdout, or turning
"the live config has no retention policy" into a traceback: every regression this family has had
is in that surface, which is why spec #183 pins exactly one automated seam — the CLI contract.

So the thing under test is `tn_api.main()`: real argv parsing, real exit codes, real streams, and
the real audit logic. Two things are replaced:

  * `session()` — the one function that opens an authenticated client. Replacing `Middleware`
    alone would not be enough: `api_key()` would stay in the path and shell out to `sops`, so the
    gate would need the operator's age key. A test that needs a secret is not offline, and this
    one has to ride scripts/validate.sh, whose whole point is that a laptop can run it.
  * the client inside it — a fake that answers from fixtures, NOT a fake websocket. The three
    JSON-RPC reads (`app.query`, `filesystem.stat`, `certificate.query`) go through the shipped
    `app()`, `exists()` and `cert_object()`, so the ENOENT-is-not-a-failure handling and the
    certificate file-name matching are the real code; only `call` (the transport) and `read_file`
    are replaced, the latter because the real one is a download job plus an HTTP GET, i.e. the
    fake network this harness exists to avoid.

The fake also REFUSES every method outside those three reads (see ClientContract). `audit` never
writes to the appliance, and that promise is enforced here by construction rather than by
every test remembering to check.

DELIBERATELY OUT OF SCOPE: whether the checks pick the right things to compare (the ticket and
the module header argue that), and whether the live appliance agrees — that is `mise run
tn-audit`. What is in scope is the contract: exit 0/1/2, stdout carrying one OK line and nothing
else, each of the three checks failing on its own and naming its field or object, and a missing
live file reading as drift rather than as "could not look".

The dependencies above mirror tn-api.py's own PEP 723 header, because this file imports that
script as a module and therefore needs its imports available. Keep the two lists in step — a
dependency added there and not here fails at import, which is at least loud.

Usage:   uv run --script scripts/tests/test_truenas_audit.py       (also run by validate.sh)
"""

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import sys
import unittest
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import cache
from pathlib import Path
from typing import Self
from unittest import mock

import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(SCRIPTS)
# The declaration directory was deleted with the registry (ADR-0026 C3, #226), but this
# contract test outlives that deletion until #228 — so the declaration survives here, as
# byte-identical frozen fixtures (git hash-object matches the deleted truenas/zot/ files).
# The audit under test is the same code it always was; only its "what git says" side is now
# a historical document rather than a live one, which is exactly what the window claims.
DECLARATION = os.path.join(SCRIPTS, "tests", "fixtures", "zot-declaration")

# tn-api.py imports `audit_common` from its own directory, which is why `scripts/` comes first.
sys.path.insert(0, SCRIPTS)


def load_script():
    """`scripts/tn-api.py` as a module. Imported by path: a hyphen is not importable syntax."""
    spec = importlib.util.spec_from_file_location("tn_api", os.path.join(SCRIPTS, "tn-api.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tn_api = load_script()

# The JSON-RPC methods a read-only audit is allowed to call. Anything else raises from the fake,
# so a future edit that reaches for `app.update` (or `filesystem.put`) fails HERE rather than
# against a live appliance.
READS = ("app.query", "filesystem.stat", "certificate.query")


# --------------------------------------------------------------------------------------
# The declaration, as fixtures
# --------------------------------------------------------------------------------------


def declared_compose() -> dict:
    """The declared compose, parsed — the live side of a clean appliance is derived from it.

    Derived rather than captured on purpose: "the declaration compared with itself is clean" has
    to stay true however the declaration changes, and a captured copy would turn every edit into
    a test failure about the fixture rather than about the audit. (Since #226 the declaration
    cannot change — it is the frozen fixture above — so the derivation now pins the fixture
    against silent edits instead.)
    """
    with open(os.path.join(DECLARATION, "compose.yaml"), encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def declared_config_bytes() -> bytes:
    """The declared config.json exactly as it sits on disk — what a clean appliance holds."""
    with open(os.path.join(DECLARATION, "config.json"), "rb") as fh:
        return fh.read()


def declared_config() -> dict:
    return json.loads(declared_config_bytes())


def config_path() -> str:
    """The path the declaration says the live config lives at."""
    return f"{tn_api.CONFIG_DIR}/config.json"


def cert_paths() -> tuple[str, str]:
    tls = declared_config()["http"]["tls"]
    return tls["cert"], tls["key"]


def certificate_object() -> dict:
    """A `certificate.query` record: the store's own view of the cert file, by object name.

    Its `until` is realistic but no longer decides anything: the audit reads the expiry of the
    FILE, because the file is what zot serves and the two can disagree.
    """
    until = datetime.now(tz=timezone.utc) + timedelta(days=88)
    return {"name": Path(cert_paths()[0]).stem, "until": until.strftime("%a %b %d %H:%M:%S %Y")}


# --------------------------------------------------------------------------------------
# Certificate and key material
# --------------------------------------------------------------------------------------


def certificate_pem(key, not_after_days: int = 90) -> bytes:
    """A self-signed certificate carrying `key`'s public half — the shape ACME leaves behind."""
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "zot test")])
    now = datetime.now(tz=timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=not_after_days))
        .sign(key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM)


def key_pem(key, traditional: bool = False) -> bytes:
    """A private key PEM. `traditional` selects PKCS#1, which is what some clients still write."""
    fmt = serialization.PrivateFormat.TraditionalOpenSSL if traditional else serialization.PrivateFormat.PKCS8
    return key.private_bytes(serialization.Encoding.PEM, fmt, serialization.NoEncryption())


@cache
def matching_pair() -> tuple[bytes, bytes]:
    """A certificate file and the key file beside it, as one pair."""
    key = ec.generate_private_key(ec.SECP256R1())
    return certificate_pem(key), key_pem(key)


@cache
def rsa_pair() -> tuple[bytes, bytes]:
    """The same, RSA and in the traditional (PKCS#1) envelope — a real TrueNAS file's shape."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return certificate_pem(key), key_pem(key, traditional=True)


@cache
def pair_expiring_in(days: int) -> tuple[bytes, bytes]:
    """A matching certificate/key pair whose certificate expires in `days` — the horizon fixture."""
    key = ec.generate_private_key(ec.SECP256R1())
    return certificate_pem(key, not_after_days=days), key_pem(key)


@cache
def stranger_key_pem() -> bytes:
    """A private key that belongs to someone else's certificate. Never imported anywhere."""
    return key_pem(ec.generate_private_key(ec.SECP256R1()))


# --------------------------------------------------------------------------------------
# The fake client
# --------------------------------------------------------------------------------------


@dataclass
class Appliance:
    """What the middleware would answer, as fixtures: the three things `audit` reads.

    `files` is the appliance's filesystem by absolute path — a path that is not in it is a path
    that does not exist, which is how the certificate and config "absent" cases are expressed.
    `certs` is the certificate store keyed by OBJECT name, so the client's own file-name-to-object
    matching is the code under it.
    """

    app: dict | None = None
    files: dict[str, bytes] = field(default_factory=dict)
    certs: dict[str, dict] = field(default_factory=dict)
    unreachable: str = ""
    calls: list[str] = field(default_factory=list)


class FakeClient(tn_api.Middleware):
    """The real client with its TRANSPORT replaced: `call` answers from fixtures.

    Subclassing rather than duck-typing the three methods `audit` uses is deliberate — `app()`,
    `exists()` and `cert_object()` are then the shipped ones, so the ENOENT-vs-cannot-look split in
    `exists()` and the certificate file-name matching in `cert_object()` are exercised rather than
    re-implemented here. Only `read_file` is overridden: the real one is a download job plus an
    HTTP GET, i.e. the fake network this harness exists to avoid, and what `audit` does with a
    `None` is the part that belongs to the contract.
    """

    def __init__(self, appliance: Appliance) -> None:
        super().__init__(key="fake-client")  # a SSLContext and nothing else; never a network call
        self.appliance = appliance

    async def __aenter__(self) -> Self:
        if self.appliance.unreachable:
            raise tn_api.CannotRun(self.appliance.unreachable)
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def call(self, method: str, *params):
        self.appliance.calls.append(method)
        if method not in READS:
            raise AssertionError(
                f"audit called {method} — this check is read-only; the fake answers {', '.join(READS)}"
            )
        if method == "app.query":
            return [self.appliance.app] if self.appliance.app else []
        if method == "filesystem.stat":
            path = params[0]
            if path not in self.appliance.files:
                # The client's `exists()` keys off exactly this wording, and the real server's
                # failure message is a framework one carrying the errno — mirrored deliberately,
                # because "absent" being told apart from "could not look" is the point.
                raise tn_api.CannotRun(f"filesystem.stat: [ENOENT] {path}")
            return {"type": "FILE", "mode": 0o644}
        if method == "certificate.query":
            filters = params[0]
            field_name, operator, value = filters[0]
            assert (field_name, operator) == ("name", "="), filters
            found = self.appliance.certs.get(value)
            return [found] if found else []
        raise AssertionError(f"the fake answers no {method}")  # pragma: no cover - READS guards it

    async def read_file(self, path: str) -> bytes | None:
        return self.appliance.files.get(path)


def clean() -> Appliance:
    """An appliance that agrees with the declaration on all three checks.

    The live compose and config ARE the declaration, so "clean" cannot decay into a stale
    snapshot: whatever the repo says, a matching appliance is exit 0.
    """
    cert_path, key_path = cert_paths()
    cert, key = matching_pair()
    return Appliance(
        app={
            "id": tn_api.APP,
            "state": "RUNNING",
            "custom_app": True,
            "active_workloads": {"images": [declared_compose()["services"]["zot"]["image"]]},
            "config": declared_compose(),
        },
        files={cert_path: cert, key_path: key, config_path(): declared_config_bytes()},
        certs={Path(cert_path).stem: certificate_object()},
    )


def with_config(appliance: Appliance, config: dict) -> Appliance:
    """The same appliance holding a different live config.json (drift, or settings we do not own)."""
    appliance.files[config_path()] = json.dumps(config, indent=2).encode()
    return appliance


def with_storage(appliance: Appliance, storage: dict) -> Appliance:
    """The same appliance holding the declared config with a different `storage` block.

    A whole document, not just the block: `audit` reads this file for check B as well (the
    certificate pair zot would actually load), so a fixture with only `storage` in it would
    fail B for a reason the test never meant to exercise.
    """
    config = declared_config()
    config["storage"] = storage
    return with_config(appliance, config)


def catalog_install() -> Appliance:
    """Today's live shape: a catalog app — no compose, no self-declared image (#168, #181)."""
    return Appliance(
        app={
            "id": tn_api.APP,
            "state": "RUNNING",
            "custom_app": False,
            "version": "1.4.7",
            "active_workloads": {"images": ["ghcr.io/project-zot/zot:latest"]},
            "config": {},
        },
        certs={Path(cert_paths()[0]).stem: certificate_object()},
    )


# --------------------------------------------------------------------------------------
# The harness
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Run:
    """One audit run's observable surface — an exit code and two streams."""

    code: int
    out: str
    err: str


class Audit(unittest.TestCase):
    """`tn_api.main()` with argv and the client replaced: the interface is what is under test."""

    maxDiff = None

    def audit(self, appliance: Appliance) -> Run:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(tn_api, "session", lambda: FakeClient(appliance)),
            # The client's own declaration paths point at the deleted truenas/zot/ (until #228);
            # the fixture copy stands in for them, so the guard and every read stay exercised.
            mock.patch.object(tn_api, "DECLARATION", Path(DECLARATION)),
            mock.patch.object(tn_api, "COMPOSE_FILE", Path(DECLARATION, "compose.yaml")),
            mock.patch.object(tn_api, "CONFIG_FILE", Path(DECLARATION, "config.json")),
            mock.patch.object(sys, "argv", [os.path.join(SCRIPTS, "tn-api.py"), "audit"]),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            try:
                code = tn_api.main()
            except SystemExit as exc:  # audit_common.die() is the family's only exit 2
                code = exc.code
        return Run(code=code, out=out.getvalue(), err=err.getvalue())

    def assertFinding(self, run: Run, *expected: str) -> None:
        """Exit 1, nothing on stdout, and each expected string on stderr."""
        self.assertEqual(run.code, 1, run.err)
        self.assertEqual(run.out, "", "a finding must not leak onto stdout")
        for text in expected:
            self.assertIn(text, run.err)


class Clean(Audit):
    """The three checks finding nothing — and what must stay silent beside them."""

    def test_a_clean_appliance_is_exit_zero_with_one_ok_line(self):
        run = self.audit(clean())

        self.assertEqual(run.code, 0, run.err)
        # Exactly one line, and it is the machine-readable one: `mise run tn-audit > /dev/null`
        # is how a reader asks for the report alone, and a caller reads stdout as one line.
        self.assertEqual(len(run.out.splitlines()), 1, run.out)
        self.assertTrue(run.out.startswith("tn-api: OK"), run.out)
        self.assertEqual(run.err, "", "a clean run says nothing but its OK line")

    def test_the_ok_line_names_what_was_checked(self):
        run = self.audit(clean())

        self.assertIn("compose", run.out)
        self.assertIn("certificate", run.out)
        self.assertIn("config document", run.out)

    def test_a_setting_outside_the_gc_block_is_drift_too(self):
        """The whole document, not a list of interesting fields.

        `sync_files` writes this file as a unit, so a log level raised by hand is exactly as much
        drift as `gc: false` — and an audit that watched only the GC keys would say "clean" about
        a file the repo no longer describes.
        """
        config = declared_config()
        config["log"]["level"] = "debug"
        config["http"]["address"] = "127.0.0.1"

        run = self.audit(with_config(clean(), config))

        self.assertFinding(run, "log.level", "http.address", "debug", "127.0.0.1")

    def test_a_compose_that_came_back_reformatted_is_not_drift(self):
        """Structural, not textual — the property the ticket asks for by name.

        A live custom app hands its compose back as TEXT, and that text is the appliance's: a
        document marker, its own indentation, keys in its own order, no comments. Compared as text
        this is a finding on every run, forever; compared as parsed documents it is the same app.
        """
        appliance = clean()
        appliance.app["config"] = "---\n" + yaml.safe_dump(declared_compose(), sort_keys=True, default_flow_style=False)

        self.assertEqual(self.audit(appliance).code, 0)


class ComposeDrift(Audit):
    """Check A on its own: the appliance runs something the declaration does not describe."""

    def test_a_different_image_names_the_path(self):
        appliance = clean()
        appliance.app["config"]["services"]["zot"]["image"] = "ghcr.io/project-zot/zot:latest"

        # The declared side is asserted by its tag, not by the whole `tag@digest` line: a finding
        # is one greppable line, so `one_line` truncates long values and asserting the full string
        # would make this test about the truncation width rather than about the drift.
        declared = declared_compose()["services"]["zot"]["image"]
        self.assertFinding(
            self.audit(appliance),
            "services.zot.image",
            "ghcr.io/project-zot/zot:latest",  # live
            declared.split("@")[0],  # declared, up to the digest
        )

    def test_a_key_only_the_appliance_has_is_named(self):
        appliance = clean()
        appliance.app["config"]["networks"] = {"default": {}}

        self.assertFinding(self.audit(appliance), "networks", "absent")

    def test_a_missing_mount_is_named_by_its_path(self):
        appliance = clean()
        appliance.app["config"]["services"]["zot"]["volumes"] = ["/mnt/nova/data/cache/zot:/var/lib/registry"]

        self.assertFinding(self.audit(appliance), "services.zot.volumes")

    def test_a_catalog_install_is_a_finding_not_a_cannot_run(self):
        """Today's live state, and the reason 1 is not 2 here.

        A catalog app has no compose to compare — but the appliance is still running something
        this repo does not describe, and the image it actually runs is the one fact worth naming
        (`ghcr.io/project-zot/zot:latest`, from the #168 finding that the catalog's "1.4.7" was
        not what was resident). Silence, or exit 2, would both read as "nothing to report".
        """
        run = self.audit(catalog_install())

        self.assertFinding(run, tn_api.APP, "catalog install", "ghcr.io/project-zot/zot:latest")

    def test_an_app_that_is_absent_is_a_finding(self):
        appliance = clean()
        appliance.app = None

        self.assertFinding(self.audit(appliance), tn_api.APP, "absent")


class CertificateDrift(Audit):
    """Check B on its own: the file, its certificate object, its expiry, and its key."""

    def test_a_certificate_file_that_is_not_on_the_appliance(self):
        appliance = clean()
        del appliance.files[cert_paths()[0]]

        self.assertFinding(self.audit(appliance), cert_paths()[0], "not on the appliance")

    def test_a_key_file_that_is_not_on_the_appliance(self):
        appliance = clean()
        del appliance.files[cert_paths()[1]]

        self.assertFinding(self.audit(appliance), cert_paths()[1], "not on the appliance")

    def test_no_certificate_object_owns_the_file(self):
        """The #178 residual risk: a re-created cert object renames the file it writes.

        zot keeps serving the old file either way, so nothing looks wrong until it expires — the
        day it does, every node loses its image source at once. Named by file, because the file is
        what the config points at and what an operator has to reconcile.
        """
        appliance = clean()
        appliance.certs.clear()

        self.assertFinding(self.audit(appliance), Path(cert_paths()[0]).stem, "certificate object")

    def expiring_in(self, days: int) -> "Appliance":
        """The clean appliance, but whose certificate FILE expires in `days`.

        The file, not the certificate object: the object is TrueNAS' record of the file, and the
        file is what zot serves. When they disagree the file is the one that decides whether
        every node can pull.
        """
        appliance = clean()
        cert_path, key_path = cert_paths()
        appliance.files[cert_path], appliance.files[key_path] = pair_expiring_in(days)
        return appliance

    def test_a_certificate_inside_the_seven_day_horizon(self):
        self.assertFinding(self.audit(self.expiring_in(6)), "days left", "7-day horizon")

    def test_seven_days_is_not_more_than_seven_days(self):
        """The horizon is `> 7`, so exactly seven is already too late — deterministic, because the
        fixture is generated before the run's own clock reads it."""
        self.assertEqual(self.audit(self.expiring_in(7)).code, 1)

    def test_eight_days_is_clean(self):
        self.assertEqual(self.audit(self.expiring_in(8)).code, 0)

    def test_check_b_follows_the_config_the_appliance_would_load(self):
        """The live config, not the declaration, decides which pair is checked.

        The declared pair is perfectly good here; the appliance's file points somewhere else. An
        audit that read the declaration would report clean about a zot whose certificate is not
        the one it was checked against — the #168 failure (a re-created object moving the path)
        would be invisible.
        """
        config = declared_config()
        config["http"]["tls"] = {"cert": "/etc/certificates/other.crt", "key": "/etc/certificates/other.key"}

        self.assertFinding(self.audit(with_config(clean(), config)), "/etc/certificates/other.crt")

    def test_the_key_beside_the_certificate_belongs_to_another_certificate(self):
        appliance = clean()
        appliance.files[cert_paths()[1]] = stranger_key_pem()

        self.assertFinding(self.audit(appliance), cert_paths()[1], "not the private key of")

    def test_a_pkcs1_key_still_matches_its_certificate(self):
        """RSA in the traditional envelope — what a real TrueNAS cert directory holds.

        Pinned because the fingerprint comparison must be about the KEY, not about the PEM
        envelope it arrived in; a check that only understood PKCS#8 would call a correct pair
        mismatched.
        """
        appliance = clean()
        cert, key = rsa_pair()
        appliance.files[cert_paths()[0]] = cert
        appliance.files[cert_paths()[1]] = key

        self.assertEqual(self.audit(appliance).code, 0)


class GcDrift(Audit):
    """Check C on its own: the settings #175 and #179 are about, reported field by field."""

    def live_storage(self) -> dict:
        return json.loads(json.dumps(declared_config()["storage"]))

    def test_gc_switched_off_names_the_field(self):
        """The drift that started this ticket: a toggle flipped by hand during an outage."""
        storage = self.live_storage()
        storage["gc"] = False

        self.assertFinding(self.audit(with_storage(clean(), storage)), "storage.gc", "false", "true")

    def test_the_time_window_names_itself(self):
        storage = self.live_storage()
        storage["gcTimeWindow"] = "00:00-23:59"

        self.assertFinding(self.audit(with_storage(clean(), storage)), "storage.gcTimeWindow")

    def test_a_missing_gc_window_says_absent(self):
        storage = self.live_storage()
        del storage["gcTimeWindow"]

        self.assertFinding(self.audit(with_storage(clean(), storage)), "storage.gcTimeWindow", "absent")

    def test_a_field_inside_retention_is_named_not_the_object(self):
        """A flip in EITHER direction is drift, and "storage.retention differs" would not say which.

        The fixture flips dryRun to the OPPOSITE of whatever the declaration says, so this test
        survives the flag itself changing (it has: true at #179, false at the #179 follow-up) —
        pinning the fixture to one value made the test fail the day the declaration flipped.
        """
        storage = self.live_storage()
        storage["retention"]["dryRun"] = not declared_config()["storage"]["retention"]["dryRun"]

        self.assertFinding(self.audit(with_storage(clean(), storage)), "storage.retention.dryRun")

    def test_retention_removed_entirely_names_the_object(self):
        storage = self.live_storage()
        del storage["retention"]

        self.assertFinding(self.audit(with_storage(clean(), storage)), "storage.retention", "absent")

    def test_an_extra_retention_policy_field_is_a_finding(self):
        storage = self.live_storage()
        storage["retention"]["policies"][0]["deleteUntagged"] = False

        self.assertFinding(
            self.audit(with_storage(clean(), storage)), "storage.retention.policies"
        )

    def test_a_live_config_that_is_not_there_is_a_finding_not_a_cannot_run(self):
        """Exit 1, not 2 — the case the ticket singles out.

        The appliance really does not have the file the declaration names. That is drift the
        reader can act on (run tn-apply), not an inspection that failed: exit 2 would say "ask
        again later", which is the wrong instruction for a file that was never written.
        """
        appliance = clean()
        del appliance.files[config_path()]

        run = self.audit(appliance)

        self.assertFinding(run, config_path(), "absent")
        self.assertNotEqual(run.code, 2)

    def test_a_live_config_without_a_storage_object_names_every_field(self):
        """A parsed file with no `storage` block: every owned setting is absent, and each is
        reported. Not exit 2 — the file WAS read, it just does not say what the repo says."""
        run = self.audit(with_config(clean(), {"log": {"level": "info"}}))

        self.assertFinding(run, "storage", "http", "absent", "names no http.tls.cert/key")


class CannotLook(Audit):
    """Exit 2: unreachable, or a response the audit cannot read."""

    def test_an_unreachable_appliance_is_exit_2_with_nothing_on_stdout(self):
        appliance = clean()
        appliance.unreachable = "cannot reach wss://truenas.example.invalid/api/current: timed out"

        run = self.audit(appliance)

        self.assertEqual(run.code, 2, run.err)
        self.assertEqual(run.out, "", "could not look is not a report")
        self.assertTrue(run.err.startswith("tn-api: "), run.err)

    def test_a_live_config_that_is_not_json_is_exit_2(self):
        appliance = clean()
        appliance.files[config_path()] = b"{ not json"

        run = self.audit(appliance)

        self.assertEqual(run.code, 2, run.err)
        self.assertIn("not JSON", run.err)

    def test_a_live_config_that_is_not_an_object_is_exit_2(self):
        appliance = clean()
        appliance.files[config_path()] = b'["not", "a", "config"]'

        run = self.audit(appliance)

        self.assertEqual(run.code, 2, run.err)
        self.assertEqual(run.out, "")
        self.assertIn("is not a JSON object", run.err)

    def test_a_custom_app_whose_config_carries_no_compose_is_exit_2(self):
        """Not drift: this audit failing to read the app.

        Reporting it as a finding would let a wrong key in `live_compose` (config vs user_config,
        unverified until #181) masquerade as appliance drift forever, and a reader would chase a
        cutover that had already happened.
        """
        appliance = clean()
        appliance.app["config"] = {}

        run = self.audit(appliance)

        self.assertEqual(run.code, 2, run.err)
        self.assertEqual(run.out, "")
        self.assertIn("carries no compose", run.err)

    def test_a_certificate_file_that_is_not_a_certificate_is_exit_2(self):
        appliance = clean()
        appliance.files[cert_paths()[0]] = b"-----BEGIN CERTIFICATE-----\nnot really\n"

        run = self.audit(appliance)

        self.assertEqual(run.code, 2, run.err)
        self.assertIn("not a PEM certificate", run.err)

class ClientContract(unittest.TestCase):
    """The double's own contract, because every test above rests on it.

    If the fake answered anything asked of it, a future `audit` that wrote to the appliance would
    pass these tests — which is exactly the property the audit's header promises. So the refusal
    is tested, not assumed.
    """

    def test_the_fake_refuses_every_write(self):
        client = FakeClient(clean())

        for method in ("app.update", "app.create", "app.start", "app.stop", "filesystem.put", "pool.dataset.create"):
            with self.subTest(method=method), self.assertRaises(AssertionError):
                asyncio.run(client.call(method))

    def test_a_clean_run_makes_no_call_outside_the_reads(self):
        appliance = clean()

        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(tn_api, "session", lambda: FakeClient(appliance)),
            mock.patch.object(tn_api, "DECLARATION", Path(DECLARATION)),
            mock.patch.object(tn_api, "COMPOSE_FILE", Path(DECLARATION, "compose.yaml")),
            mock.patch.object(tn_api, "CONFIG_FILE", Path(DECLARATION, "config.json")),
            mock.patch.object(sys, "argv", ["tn-api.py", "audit"]),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            tn_api.main()

        self.assertEqual(out.getvalue().count("\n"), 1, "exactly one OK line")
        self.assertTrue(set(appliance.calls) <= set(READS), appliance.calls)


if __name__ == "__main__":
    unittest.main(verbosity=2)
