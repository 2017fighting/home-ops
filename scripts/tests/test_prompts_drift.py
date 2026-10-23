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
    deleted), which is the one case where "no drift found" would be a lie about having looked.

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


def md5(data: bytes) -> str:
    """The digest the ConfigMap header records, computed from the bytes under test.

    Independent of the script: this is the definition of the value it is meant to print, not a
    reimplementation of how it computes it.
    """
    return hashlib.md5(data).hexdigest()


def literal(key: str, text: str, chomp: str = "|") -> str:
    """One `data:` entry as a YAML literal block, the way the real ConfigMap carries it.

    `chomp` is the scalar's chomping indicator: `|` (clip) keeps exactly one trailing newline,
    `|-` (strip) keeps none. The difference is the point of the trailing-newline test — it is the
    one edit that changes nothing a reader can see in a diff and everything about the value.
    """
    body = "".join("    " + line + "\n" if line else "\n" for line in text.splitlines())
    return f"  {key}: {chomp}\n{body}"


def configmap_text(data: dict[str, str], chomp: str = "|") -> str:
    """A ConfigMap shaped like apps/remote-agent/prompts-configmap.yaml, without its header."""
    head = (
        "---\n"
        "apiVersion: v1\n"
        "kind: ConfigMap\n"
        "metadata:\n"
        "  name: remote-agent-prompts\n"
        "  namespace: remote-agent\n"
        "data:\n"
    )
    return head + "".join(literal(k, v, chomp) for k, v in data.items())


class DriftCase(unittest.TestCase):
    """A fixture checkout, a fixture ConfigMap, and one run of the check."""

    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="prompts-drift-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.source = os.path.join(self.tmp, "source")
        self.write_source()
        self.configmap = os.path.join(self.tmp, "prompts-configmap.yaml")
        self.write_configmap()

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

    def write_configmap(self, data: dict[str, str] | None = None, chomp: str = "|"):
        with open(self.configmap, "w", encoding="utf-8") as fh:
            fh.write(configmap_text(data if data is not None else PROMPTS, chomp))

    def run_check(self, *args: str, env: dict | None = None):
        """Run the check against the fixture checkout. No network, no token."""
        base = dict(os.environ)
        base.pop("REMOTE_AGENT_READ_TOKEN", None)
        base.update(env or {})
        return subprocess.run(
            ["uv", "run", "--quiet", "--script", SCRIPT, "--source", self.source, *args],
            capture_output=True,
            text=True,
            env=base,
            cwd=REPO,
            check=False,
        )


class MatchingCheckout(DriftCase):
    def test_a_matching_checkout_exits_zero_and_prints_the_five_md5s(self):
        proc = self.run_check("--configmap", self.configmap)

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
        self.assertTrue(
            any(line.startswith("prompts-drift: OK") for line in proc.stdout.splitlines()),
            proc.stdout,
        )

    def test_an_existing_checkout_does_not_claim_the_pin_was_verified(self):
        """`--source` compares whatever is there, so it must not borrow the pin's authority.

        The pin is honoured by cloning it; a checkout a human points at may be any commit. The
        OK line says which commit it actually compared and that the pin was not resolved — a
        passing local run must not read as "the deployed tag is honest".
        """
        proc = self.run_check("--configmap", self.configmap)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        ok = next(row for row in proc.stdout.splitlines() if row.startswith("prompts-drift: OK"))
        self.assertIn(self.source, ok)
        self.assertIn("pin 0.1.0 not verified", ok)


class DriftingCheckout(DriftCase):
    def test_one_changed_byte_is_reported_with_both_md5s_and_byte_counts(self):
        # One byte longer, and different: "tickets." -> "tickets!".
        changed = PROMPTS["implement-spec"].replace("tickets.", "tickets!")
        self.write_source({"implement-spec": changed.encode()})

        proc = self.run_check("--configmap", self.configmap)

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

        proc = self.run_check("--configmap", self.configmap)

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        line = next(row for row in proc.stderr.splitlines() if "_common" in row)
        expected = len(PROMPTS["_common"].encode())
        self.assertIn(f"{expected} bytes", line)
        self.assertIn(f"{expected - 1} bytes", line)

    def test_a_key_missing_from_the_configmap_is_drift(self):
        data = {k: v for k, v in PROMPTS.items() if k != "review-standards"}
        self.write_configmap(data)

        proc = self.run_check("--configmap", self.configmap)

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("review-standards", proc.stderr)
        self.assertIn("missing", proc.stderr)

    def test_a_key_the_source_does_not_define_is_drift(self):
        """The key face is ADR-0004's five; a sixth key is a change the app does not expect."""
        self.write_configmap({**PROMPTS, "review-security": "# Review security\n"})

        proc = self.run_check("--configmap", self.configmap)

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("review-security", proc.stderr)
        self.assertIn("not in", proc.stderr)


class UncheckableSource(DriftCase):
    def test_a_missing_source_file_is_exit_2_not_drift(self):
        """Nothing was compared, so this is "could not look" — never a verdict about the copy."""
        os.remove(os.path.join(self.source, "prompts", "review-spec"))

        proc = self.run_check("--configmap", self.configmap)

        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("review-spec", proc.stderr)
        self.assertIn("prompts-drift:", proc.stderr)


class PinnedCheckout(unittest.TestCase):
    """The clone-at-pin path, against a LOCAL repository: no network, no token.

    This is the half of the check that runs in CI, and the half the ticket is most explicit
    about: the pin in helmrelease.yaml is the single tag truth, so the check must honour it —
    and must say so loudly when it cannot be checked out at all, rather than comparing nothing
    and reporting success.
    """

    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="prompts-drift-pin-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.origin = os.path.join(self.tmp, "origin")
        self.seed = os.path.join(self.tmp, "seed")
        os.makedirs(os.path.join(self.seed, "prompts"))
        for key, text in PROMPTS.items():
            with open(os.path.join(self.seed, "prompts", key), "w", encoding="utf-8") as fh:
                fh.write(text)
        self.git(self.seed, "init", "-q", "-b", "main")
        self.git(self.seed, "add", "-A")
        self.git(
            self.seed,
            "-c", "user.name=test", "-c", "user.email=test@example.invalid",
            "commit", "-qm", "prompts",
        )
        self.commit = self.git(self.seed, "rev-parse", "HEAD").strip()
        self.git(self.seed, "tag", "-a", "v0.1.0", "-m", "v0.1.0")
        self.git(self.tmp, "clone", "-q", "--bare", self.seed, self.origin)

        self.configmap = os.path.join(self.tmp, "prompts-configmap.yaml")
        with open(self.configmap, "w", encoding="utf-8") as fh:
            fh.write(configmap_text(PROMPTS))
        self.helmrelease = os.path.join(self.tmp, "helmrelease.yaml")
        self.write_pin("v0.1.0")

    def git(self, cwd: str, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
        ).stdout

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

    def run_check(self, *args: str, env: dict | None = None):
        base = dict(os.environ)
        base.pop("REMOTE_AGENT_READ_TOKEN", None)
        base.update(env or {})
        return subprocess.run(
            [
                "uv", "run", "--quiet", "--script", SCRIPT,
                "--configmap", self.configmap,
                "--helmrelease", self.helmrelease,
                "--url", self.origin,
                *args,
            ],
            capture_output=True,
            text=True,
            env=base,
            cwd=REPO,
            check=False,
        )

    def test_the_pinned_tag_is_cloned_and_compared(self):
        proc = self.run_check()

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(
            any(row.startswith("prompts-drift: OK") for row in proc.stdout.splitlines()), proc.stdout
        )
        for key, text in PROMPTS.items():
            self.assertIn(md5(text.encode()), proc.stdout)
        # Evidence, not just a verdict: the commit the pin resolves to, which is what the
        # ConfigMap header's PROVENANCE line records by hand.
        self.assertIn(self.commit, proc.stdout)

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
        ok = next(row for row in proc.stdout.splitlines() if row.startswith("prompts-drift: OK"))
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
