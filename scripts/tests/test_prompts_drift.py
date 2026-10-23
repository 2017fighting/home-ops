#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Contract tests for scripts/prompts-drift.py (#132): the prompts drift check.

WHY THESE EXIST, and why they are offline. The check's whole job is to compare the deployed
prompts ConfigMap against `prompts/` in another repository at a pinned tag, so a live run is
the only thing that proves today's pin is honest — and it needs the network and a private
repo's token, which is exactly why the check itself is NOT in scripts/validate.sh.

What these tests pin is the part that needs neither: the check's public interface — its exit
codes, which stream carries what, and the fact that a mismatch names the key and BOTH md5s and
byte counts. That contract is what makes the check useful rather than merely red: a reader who
sees one line must be able to copy the right file without opening anything else. Every way this
check can fail quietly lives in that contract:

  - reporting clean when it compared nothing (a key silently dropped from either side);
  - passing on text that matches only after stripping, because a YAML literal block's trailing
    newline is part of the value (the ticket's "watch for" — today's files end with `\\n`, and a
    check that stripped whitespace would still pass the day that stops being true);
  - passing when the pin is not a tag the source can be checked out at (a sha, or a tag that was
    deleted), which is the one case where "no drift found" would be a lie about having looked;
  - passing on a copy whose own HEADER is stale. The header is what a reader trusts without
    running anything, and #132 names it explicitly ("records the md5 of each source file and the
    source commit — but nothing compares them"), so both halves are compared: the md5/bytes
    table and the commit. A stale record is drift even when the five files happen to match.

The seam is the CLI: exit code, stdout, stderr. Nothing inside the script is touched, so these
tests survive a rewrite of how it reads, clones or compares.

`--source` is how a fixture checkout is injected, and it is also what a human uses to compare
against an existing clone; the clone-at-pin path is exercised against a LOCAL bare git repo
(created here), so it needs no network either.

Usage:   uv run --script scripts/tests/test_prompts_drift.py      (also run by validate.sh)
"""

import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(TESTS_DIR))
SCRIPT = os.path.join(REPO, "scripts", "prompts-drift.py")

# The five ADR-0004 keys, with plausible bodies. Content is deliberately short: what matters is
# that each file is a distinct byte string, not what it says.
PROMPTS = {
    "_common": "# Who you are\n\nYou are an **unattended (AFK) agent**.\n",
    "implement-spec": "# Implement a spec\n\nFollow the tickets.\n",
    "implement-ticket": "# Implement a ticket\n\nOne slice at a time.\n",
    "review-spec": "# Review a spec\n\nCheck it against the spec.\n",
    "review-standards": "# Review standards\n\nCite the standard.\n",
}

# A commit the fixture header can record when the source is not a git checkout, so the commit
# comparison is skipped rather than passed by accident (see the check's `--source` note).
UNKNOWN_COMMIT = "86216b983c5753985c92c3bccfdeeba3c9babbef"


def md5(data: bytes) -> str:
    """The digest the ConfigMap header records, computed from the bytes under test.

    Independent of the script: this is the definition of the value it is meant to print, not a
    reimplementation of how it computes it.
    """
    return hashlib.md5(data).hexdigest()


def header(data: dict[str, str], commit: str, table: dict[str, tuple[str, int]] | None = None) -> str:
    """The provenance header, in the shape apps/remote-agent/prompts-configmap.yaml carries.

    `table` overrides rows so a test can record a STALE digest/byte count — the case where the
    copy's prose is right but the record a reader trusts is not.
    """
    rows = table or {key: (md5(text.encode()), len(text.encode())) for key, text in data.items()}
    lines = [
        "# yaml-language-server: $schema=https://example.invalid/configmap-v1.json",
        "# The five agent prompts, as a READ-ONLY volume mounted into the runner container.",
        "#",
        "# PROVENANCE — the text below is COPIED VERBATIM from `prompts/` in",
        "# github.com/2017fighting/remote-agent at tag v0.1.0",
        f"# (commit {commit}). Do not edit the prose here: this repo is not its home.",
        "# To re-sync, copy the files again and update this table:",
        "#",
        "#   key                 md5 (of the source file)          bytes",
    ]
    lines += [f"#   {key:<18} {digest:<34} {size}" for key, (digest, size) in rows.items()]
    return "\n".join(lines) + "\n"


def literal(key: str, text: str, chomp: str = "|") -> str:
    """One `data:` entry as a YAML literal block, the way the real ConfigMap carries it.

    `chomp` is the scalar's chomping indicator: `|` (clip) keeps exactly one trailing newline,
    `|-` (strip) keeps none. The difference is the point of the trailing-newline test — it is the
    one edit that changes nothing a reader can see in a diff and everything about the value.
    """
    body = "".join("    " + line + "\n" if line else "\n" for line in text.splitlines())
    return f"  {key}: {chomp}\n{body}"


class CheckCase(unittest.TestCase):
    """A ConfigMap, a HelmRelease, and one run of the check — shared by both source modes."""

    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="prompts-drift-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.configmap = os.path.join(self.tmp, "prompts-configmap.yaml")
        self.helmrelease = os.path.join(self.tmp, "helmrelease.yaml")
        self.defaults: list[str] = []

    def write_pin(self, tag: str):
        with open(self.helmrelease, "w", encoding="utf-8") as fh:
            fh.write(
                "apiVersion: helm.toolkit.fluxcd.io/v2\n"
                "kind: HelmRelease\n"
                "spec:\n"
                "  values:\n"
                "    controllers:\n"
                "      main:\n"
                "        containers:\n"
                "          app:\n"
                "            image:\n"
                "              repository: ghcr.io/2017fighting/remote-agent\n"
                f"              tag: {tag!r}\n"
            )

    def write_configmap(
        self,
        data: dict[str, str] | None = None,
        chomp: str = "|",
        commit: str = UNKNOWN_COMMIT,
        table: dict[str, tuple[str, int]] | None = None,
        with_header: bool = True,
    ):
        data = PROMPTS if data is None else data
        text = "---\n"
        if with_header:
            text += header(data, commit, table)
        text += (
            "apiVersion: v1\n"
            "kind: ConfigMap\n"
            "metadata:\n"
            "  name: remote-agent-prompts\n"
            "  namespace: remote-agent\n"
            "data:\n"
        )
        text += "".join(literal(key, value, chomp) for key, value in data.items())
        with open(self.configmap, "w", encoding="utf-8") as fh:
            fh.write(text)

    def run_check(self, *args: str):
        """Run the check against this case's fixtures. No network, no token."""
        base = dict(os.environ)
        base.pop("REMOTE_AGENT_READ_TOKEN", None)
        return subprocess.run(
            [
                "uv", "run", "--quiet", "--script", SCRIPT,
                "--configmap", self.configmap,
                "--helmrelease", self.helmrelease,
                *self.defaults,
                *args,
            ],
            capture_output=True,
            text=True,
            env=base,
            cwd=REPO,
            check=False,
        )

    def ok_line(self, proc) -> str:
        return next(row for row in proc.stdout.splitlines() if row.startswith("prompts-drift: OK"))


class DriftCase(CheckCase):
    """A fixture checkout pointed at with `--source` (the offline, token-free path)."""

    def setUp(self):
        super().setUp()
        self.source = os.path.join(self.tmp, "source")
        self.defaults = ["--source", self.source]
        self.write_source()
        self.write_configmap()
        self.write_pin("0.1.0")

    def write_source(self, files: dict[str, bytes] | None = None):
        """Write a checkout's `prompts/` directory. Defaults to the five files, unchanged."""
        prompts = os.path.join(self.source, "prompts")
        os.makedirs(prompts, exist_ok=True)
        for key, text in PROMPTS.items():
            with open(os.path.join(prompts, key), "wb") as fh:
                fh.write(text.encode())
        for key, raw in (files or {}).items():
            with open(os.path.join(prompts, key), "wb") as fh:
                fh.write(raw)


class MatchingCheckout(DriftCase):
    def test_a_matching_checkout_exits_zero_and_prints_the_five_md5s(self):
        proc = self.run_check()

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        # A passing run must be evidence rather than silence: one line per key, each carrying
        # the digest and the byte count the header table records.
        for key, text in PROMPTS.items():
            raw = text.encode()
            self.assertIn(f"{key}", proc.stdout)
            self.assertIn(md5(raw), proc.stdout)
            self.assertIn(f"{len(raw)} bytes", proc.stdout)
        # And a line a caller can grep for, like every other check in this repo.
        self.assertTrue(self.ok_line(proc), proc.stdout)

    def test_an_existing_checkout_does_not_claim_the_pin_was_verified(self):
        """`--source` compares whatever is there, so it must not borrow the pin's authority.

        The pin is honoured by cloning it; a checkout a human points at may be any commit. The
        OK line says which commit it actually compared and that the pin was not resolved — a
        passing local run must not read as "the deployed tag is honest".
        """
        proc = self.run_check()

        self.assertEqual(proc.returncode, 0, proc.stderr)
        ok = self.ok_line(proc)
        self.assertIn(self.source, ok)
        self.assertIn("pin 0.1.0 not verified", ok)


class DriftingCheckout(DriftCase):
    def test_one_changed_byte_is_reported_with_both_md5s_and_byte_counts(self):
        # One byte longer, and different: "tickets." -> "tickets!".
        changed = PROMPTS["implement-spec"].replace("tickets.", "tickets!")
        self.write_source({"implement-spec": changed.encode()})

        proc = self.run_check()

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a finding must not leak onto stdout")
        line = next(row for row in proc.stderr.splitlines() if "implement-spec" in row)
        self.assertIn(md5(changed.encode()), line)
        self.assertIn(md5(PROMPTS["implement-spec"].encode()), line)
        self.assertIn(f"{len(changed.encode())} bytes", line)
        self.assertIn(f"{len(PROMPTS['implement-spec'].encode())} bytes", line)
        # The keys that did NOT drift are not reported — a reader should see the one fix.
        self.assertNotIn("review-spec", proc.stderr)

    def test_a_missing_trailing_newline_is_drift_not_a_pass(self):
        """The ticket's "watch for": the last byte of a literal block is part of the value.

        Today's files all end with `\\n` and the blocks keep it, so the two sides match. If that
        ever changes, a check that stripped or rstripped would keep passing while the deployed
        prompt silently lost a byte — so the byte counts must show a difference of exactly one.
        """
        self.write_configmap(chomp="|-")  # strip: the value loses its trailing newline

        proc = self.run_check()

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        line = next(row for row in proc.stderr.splitlines() if "_common" in row)
        expected = len(PROMPTS["_common"].encode())
        self.assertIn(f"{expected} bytes", line)
        self.assertIn(f"{expected - 1} bytes", line)

    def test_a_key_missing_from_the_configmap_is_drift(self):
        self.write_configmap({k: v for k, v in PROMPTS.items() if k != "review-standards"})

        proc = self.run_check()

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("review-standards", proc.stderr)
        self.assertIn("missing", proc.stderr)

    def test_a_key_the_source_does_not_define_is_drift(self):
        """The key face is ADR-0004's five; a sixth key is a change the app does not expect."""
        self.write_configmap({**PROMPTS, "review-security": "# Review security\n"})

        proc = self.run_check()

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("review-security", proc.stderr)
        self.assertIn("not in", proc.stderr)


class StaleHeader(DriftCase):
    """The copy's own record of its provenance, which a reader trusts without running anything.

    #132 names this explicitly: the header "records the md5 of each source file and the source
    commit — but nothing compares them". So a stale record is drift even when the five data
    values are byte-identical to the source: the reader who believes the header is being misled
    about which upstream tree these prompts came from.
    """

    def test_a_stale_md5_in_the_header_table_is_drift(self):
        table = {key: (md5(text.encode()), len(text.encode())) for key, text in PROMPTS.items()}
        table["review-spec"] = ("0" * 32, table["review-spec"][1])
        self.write_configmap(table=table)

        proc = self.run_check()

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a finding must not leak onto stdout")
        line = next(row for row in proc.stderr.splitlines() if "review-spec" in row)
        self.assertIn("0" * 32, line)
        self.assertIn(md5(PROMPTS["review-spec"].encode()), line)
        self.assertIn("header", proc.stderr)

    def test_a_stale_byte_count_in_the_header_table_is_drift(self):
        """A digest and a count are two records of one fact; either being wrong misleads."""
        table = {key: (md5(text.encode()), len(text.encode())) for key, text in PROMPTS.items()}
        table["_common"] = (table["_common"][0], table["_common"][1] + 1)
        self.write_configmap(table=table)

        proc = self.run_check()

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        line = next(row for row in proc.stderr.splitlines() if "_common" in row)
        self.assertIn(f"{len(PROMPTS['_common'].encode()) + 1} bytes", line)

    def test_a_missing_header_table_is_exit_2_not_a_pass(self):
        """No table means nothing to compare the record against — "could not look", not clean."""
        self.write_configmap(with_header=False)

        proc = self.run_check()

        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("header", proc.stderr)


class UncheckableSource(DriftCase):
    def test_a_missing_source_file_is_exit_2_not_drift(self):
        """Nothing was compared, so this is "could not look" — never a verdict about the copy."""
        os.remove(os.path.join(self.source, "prompts", "review-spec"))

        proc = self.run_check()

        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("review-spec", proc.stderr)
        self.assertIn("prompts-drift:", proc.stderr)


class PinnedCheckout(CheckCase):
    """The clone-at-pin path, against a LOCAL repository: no network, no token.

    This is the half of the check that runs in CI, and the half the ticket is most explicit
    about: the pin in helmrelease.yaml is the single tag truth, so the check must honour it —
    and must say so loudly when it cannot be checked out at all, rather than comparing nothing
    and reporting success.
    """

    def setUp(self):
        super().setUp()
        self.seed = os.path.join(self.tmp, "seed")
        os.makedirs(os.path.join(self.seed, "prompts"))
        for key, text in PROMPTS.items():
            with open(os.path.join(self.seed, "prompts", key), "w", encoding="utf-8") as fh:
                fh.write(text)
        self.git(self.seed, "init", "-q", "-b", "main")
        self.git(self.seed, "add", "-A")
        self.git(self.seed, *self.identity(), "commit", "-qm", "prompts")
        self.commit = self.git(self.seed, "rev-parse", "HEAD").strip()
        # The identity flags are load-bearing, not tidiness: an annotated tag is a commit-like
        # object and git refuses to create one without a name/email. CI runners have no global
        # git identity, so without these this fixture fails and takes validate.sh red with it.
        self.git(self.seed, *self.identity(), "tag", "-a", "v0.1.0", "-m", "v0.1.0")
        self.origin = os.path.join(self.tmp, "origin")
        self.git(self.tmp, "clone", "-q", "--bare", self.seed, self.origin)

        self.defaults = ["--url", self.origin]
        self.write_configmap(commit=self.commit)
        self.write_pin("v0.1.0")

    @staticmethod
    def identity() -> tuple[str, ...]:
        return ("-c", "user.name=test", "-c", "user.email=test@example.invalid")

    def git(self, cwd: str, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
        ).stdout

    def test_the_pinned_tag_is_cloned_and_compared(self):
        proc = self.run_check()

        self.assertEqual(proc.returncode, 0, proc.stderr)
        ok = self.ok_line(proc)
        for key, text in PROMPTS.items():
            self.assertIn(md5(text.encode()), proc.stdout)
        # Evidence, not just a verdict: the commit the pin resolves to, which is what the
        # ConfigMap header's PROVENANCE line records by hand.
        self.assertIn(self.commit, ok)

    def test_a_stale_recorded_commit_is_drift(self):
        """The header's other record. A copy whose commit is wrong came from somewhere else."""
        self.write_configmap(commit="0" * 40)

        proc = self.run_check()

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("0" * 40, proc.stderr)
        self.assertIn(self.commit, proc.stderr)

    def test_a_sha_pin_is_exit_2_and_says_why(self):
        """A digest pins an image honestly but cannot be compared — so it must not pass."""
        self.write_pin(self.commit)

        proc = self.run_check()

        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn(self.commit, proc.stderr)
        self.assertIn("tag", proc.stderr)

    def test_a_tag_that_no_longer_exists_is_exit_2_and_names_the_pin(self):
        self.write_pin("v9.9.9")

        proc = self.run_check()

        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("v9.9.9", proc.stderr)

    def test_an_image_tag_resolves_the_sources_v_prefixed_git_tag(self):
        """The pin is a DOCKER tag; the source publishes `v*` tags (its CI: `tags: ["v*"]` with
        `type=semver,pattern={{version}}`). So `0.1.0` must find git tag `v0.1.0` — otherwise the
        check would exit 2 on the pin that is actually deployed, and be turned off in a week.
        """
        self.write_pin("0.1.0")

        proc = self.run_check()

        self.assertEqual(proc.returncode, 0, proc.stderr)
        ok = self.ok_line(proc)
        self.assertIn("v0.1.0", ok)
        self.assertIn(self.commit, ok)

    def test_a_pin_matching_neither_form_is_exit_2_and_lists_what_was_tried(self):
        self.write_pin("9.9.9")

        proc = self.run_check()

        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(proc.stdout, "")
        # Both candidate refs, so a reader can see the pin was resolved by convention, not luck.
        self.assertIn("9.9.9", proc.stderr)
        self.assertIn("v9.9.9", proc.stderr)

    def test_a_remote_url_without_a_token_is_exit_2_and_names_the_variable(self):
        """The source repo is private: without a token this must say so, not fail obscurely."""
        proc = self.run_check("--url", "https://github.com/2017fighting/remote-agent.git")

        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("REMOTE_AGENT_READ_TOKEN", proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
