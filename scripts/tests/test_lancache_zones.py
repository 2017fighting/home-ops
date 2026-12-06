"""lancache-zones: the regenerated zone list, and the answers that must not be confused (#355).

ADR-0005's artifact is regenerated from `uklans/cache-domains`, so this member's job is drift:
compare the committed Corefile against the upstream clone, and say so. It joined the family because
its two answers were the two that read as their opposite — a SKIP printed on STDOUT (mistakable for
the OK line by anything reading stdout alone) and an unreadable Corefile exiting 1, which is the code
real drift uses. The suite below pins all four answers over temp files, and pins the interpreter
it runs under: `lancache-zones.py` is stdlib-only BY CONSTRUCTION (it imports nothing outside the
standard library), so a case that needed a third-party import could not prove that. Until #537 the
`mise` row also proved it by running `python3`; the row runs through the project environment now,
which is why the property is asserted by the interpreter this suite chooses rather than by which
command the row names.

The shared harness — the contract, the stubs, the fixtures — is `scripts/tests/auditharness.py`.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile
import unittest

from auditharness import (  # noqa: E402
    LANCACHE,
    load_lancache,
)
import audit_common  # noqa: E402


class LancacheAnswersTest(unittest.TestCase):
    """The member whose two conflations joined it to the family: all four answers, over temp files.

    Run as a subprocess with the SYSTEM interpreter, deliberately: `lancache-zones.py` is
    stdlib-only by construction, so this suite needs no project environment to judge it. (Its
    `mise` row runs through the project environment like every other entry point since #537; that
    is the row's business, not this contract's.)
    """

    ZONE = "lancache.steamcontent.com"

    def corefile(self, directory: pathlib.Path, zone_line: str | None) -> pathlib.Path:
        path = directory / "configmap-corefile.yaml"
        body = (
            "data:\n"
            "  Corefile: |\n"
            "    .:53 {\n"
            "        forward . 1.1.1.1\n"
            "    }\n"
        )
        if zone_line is not None:
            # The marker comment is what the reader anchors on; a Corefile without it is the
            # unreadable case, which used to read as drift.
            body += (
                "    # lancache: all queries under these zones are served by the cache\n"
                f"    {zone_line}:53 {{\n        hosts {{\n        }}\n    }}\n"
            )
        path.write_text(body, encoding="utf-8")
        return path

    def upstream(self, directory: pathlib.Path, zones: list[str]) -> pathlib.Path:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "cache_domains.json").write_text(
            '{"cache_domains": [{"name": "steam", "domain_files": ["steam.txt"]}]}',
            encoding="utf-8",
        )
        # Half the entries carry the upstream `*.` prefix, so the normalisation is exercised too.
        (directory / "steam.txt").write_text(
            "\n".join(f"*.{zone}" if i % 2 == 0 else zone for i, zone in enumerate(zones)) + "\n",
            encoding="utf-8",
        )
        return directory

    def run_lancache(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, LANCACHE, *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_a_matching_corefile_is_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            proc = self.run_lancache(
                "--corefile",
                str(self.corefile(root, self.ZONE)),
                "--upstream",
                str(self.upstream(root / "upstream", [self.ZONE])),
            )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(proc.stdout.splitlines()), 1, proc.stdout)
        self.assertIn("1 zones match upstream (services: steam;", proc.stdout)
        self.assertEqual(proc.stderr, "")

    def test_drift_is_exit_1_and_names_the_zone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            proc = self.run_lancache(
                "--corefile",
                str(self.corefile(root, self.ZONE)),
                "--upstream",
                str(self.upstream(root / "upstream", [self.ZONE, "extra.steamcontent.com"])),
            )

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "", "a finding is stderr's, and only stderr's")
        self.assertIn("DRIFT", proc.stderr)
        self.assertIn("upstream only: extra.steamcontent.com", proc.stderr)
        self.assertIn("re-run with --write to regenerate", proc.stderr)

    def test_an_unreadable_corefile_is_exit_2_not_drift(self):
        """The defect: this exited 1, the code real drift uses."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            proc = self.run_lancache(
                "--corefile",
                str(self.corefile(root, None)),
                "--upstream",
                str(self.upstream(root / "upstream", [self.ZONE])),
            )

        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("could not find the lancache zone line", proc.stderr)
        self.assertNotIn("DRIFT", proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_a_missing_upstream_clone_is_a_skip_on_stderr_not_a_line_on_stdout(self):
        """The other defect: `SKIP:` used to be printed on stdout, where the OK line lives."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            proc = self.run_lancache(
                "--corefile",
                str(self.corefile(root, self.ZONE)),
                "--upstream",
                str(root / "absent"),
            )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "", "a skip must not look like the OK line")
        self.assertIn("SKIP (no uklans/cache-domains clone", proc.stderr)

    def test_judge_and_render_cover_match_drift_skip_and_write(self):
        lz = load_lancache()

        skipped = lz.judge(None, upstream_label="/absent")
        skip_outcome = lz.render(skipped)
        self.assertIs(skip_outcome.status, audit_common.Status.SKIPPED)
        self.assertIn("SKIP (no uklans/cache-domains clone at /absent", skip_outcome.summary)

        clean = lz.judge([self.ZONE], [self.ZONE], upstream_label="/up")
        clean_outcome = lz.render(clean)
        self.assertIs(clean_outcome.status, audit_common.Status.CLEAN)
        self.assertEqual(clean_outcome.ok_line, "1 zones match upstream (services: steam; /up)")

        drift = lz.judge([self.ZONE, "extra.steamcontent.com"], [self.ZONE, "stale.example"], upstream_label="/up")
        drift_outcome = lz.render(drift)
        self.assertIs(drift_outcome.status, audit_common.Status.FOUND)
        self.assertEqual(
            drift_outcome.details,
            ("  upstream only: extra.steamcontent.com", "  corefile only: stale.example"),
        )
        wrote_outcome = lz.render(drift, wrote_path="/tmp/Corefile")
        self.assertIs(wrote_outcome.status, audit_common.Status.CLEAN)
        self.assertEqual(wrote_outcome.ok_line, "wrote 2 zones to /tmp/Corefile")

    def test_write_updates_corefile_single_line_and_succeeds_on_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            core = self.corefile(root, self.ZONE)
            up = self.upstream(root / "upstream", ["b.steamcontent.com", "a.steamcontent.com"])

            wrote = self.run_lancache("--write", "--corefile", str(core), "--upstream", str(up))
            self.assertEqual(wrote.returncode, 0, wrote.stderr)
            self.assertIn(f"wrote 2 zones to {core}", wrote.stdout)
            self.assertIn("    a.steamcontent.com b.steamcontent.com:53 {", core.read_text(encoding="utf-8"))

            check = self.run_lancache("--corefile", str(core), "--upstream", str(up))
            self.assertEqual(check.returncode, 0, check.stderr)
            self.assertIn("2 zones match upstream", check.stdout)


if __name__ == "__main__":
    unittest.main()
