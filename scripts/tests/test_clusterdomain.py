"""Contract tests for `scripts/clusterdomain.py` — the ONE value, and the four ways it is read.

The module is small and load-bearing: every rendered manifest passes through `substitute`, and
the whole ADR-0082 design collapses into "the token was replaced with something" or "it was not".
So the cases here name the CONTRACT rather than the implementation:

  * `substitute` replaces ONLY a key the mapping declares. That is not a detail — it is what lets
    dynacat's `${AUTH_SECRET_KEY}` and openlist's `${JWT_SECRET}` survive a pass that rewrites
    every hostname in the repository, and it is the same rule Flux implements in the cluster.
  * A missing token is left standing, not blanked or errored: an unknown `${...}` is somebody
    else's, and a pass that raised on it would fail every app that interpolates for itself.
  * `values` reads the REAL ConfigMap shape (`data.<key>`) — check 26 and the domain scan would
    both be judging a shape the cluster never sees if that drifted — and it FALLS BACK, with a
    reason, when the file or the key is absent. A fallback that reads as a pass is the one answer
    `scripts/server-dry-run.py`'s contract forbids (#488), which is why the note is asserted here
    rather than trusted.
  * `--real` exits 1 on the fallback: that is the flag the domain scan uses to decide whether it
    may judge anything at all.

Usage: uv run scripts/tests/test_clusterdomain.py   (also a stage of validate:checks)
"""

from __future__ import annotations

import contextlib
import io
import pathlib
import sys
import tempfile
import unittest
import unittest.mock

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import clusterdomain  # noqa: E402

SETTINGS = clusterdomain.SETTINGS


class SubstituteTest(unittest.TestCase):
    def test_declared_keys_are_replaced(self):
        out = clusterdomain.substitute("host: a.${cluster_domain}", {"cluster_domain": "example.test"})
        self.assertEqual(out, "host: a.example.test")

    def test_unknown_tokens_survive(self):
        """An app's own interpolation is not this module's to touch (dynacat, openlist)."""
        text = "secret-key: ${AUTH_SECRET_KEY}\nh: a.${cluster_domain}\n"
        out = clusterdomain.substitute(text, {"cluster_domain": "example.test"})
        self.assertEqual(out, "secret-key: ${AUTH_SECRET_KEY}\nh: a.example.test\n")

    def test_every_occurrence_is_replaced_on_one_pass(self):
        text = "${cluster_domain} and ${cluster_domain}"
        self.assertEqual(
            clusterdomain.substitute(text, {"cluster_domain": "x.test"}), "x.test and x.test"
        )

    def test_a_bare_dollar_and_an_empty_name_are_left_alone(self):
        text = "cost: $5 and ${} and ${ cluster_domain }"
        self.assertEqual(clusterdomain.substitute(text, {"cluster_domain": "x.test"}), text)


class ValuesTest(unittest.TestCase):
    """The fallback logic. `sops` itself is stubbed at `document`, which is the seam that exists:
    whether the REAL file decrypts is `test_shim.py`'s and `test_tfgate.py`'s subject, and they
    run the binary (or a stub of it) rather than asserting it three times."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.path = self.root / SETTINGS
        self.path.parent.mkdir(parents=True)
        self.path.write_text("sops: {}\n", encoding="utf-8")

    def values(self, document: dict, note: list[str] | None = None) -> dict[str, str]:
        with unittest.mock.patch.object(clusterdomain, "document", return_value=document):
            return clusterdomain.values(self.root, note=note)

    def test_the_real_configmap_shape_is_read(self):
        """`data.<key>`, exactly what kustomize-controller substitutes from."""
        note: list[str] = []
        mapping = self.values(
            {"apiVersion": "v1", "kind": "ConfigMap", "data": {"cluster_domain": "real.test"}},
            note=note,
        )
        self.assertEqual(mapping, {"cluster_domain": "real.test"})
        self.assertEqual(note, [])

    def test_a_flat_document_is_read_too(self):
        """What `sops -d` hands the contract suites: the shape is the object's business."""
        self.assertEqual(self.values({"cluster_domain": "flat.test"}), {"cluster_domain": "flat.test"})

    def test_a_missing_file_falls_back_without_asking_sops(self):
        self.path.unlink()
        with unittest.mock.patch.object(clusterdomain, "document") as reader:
            note: list[str] = []
            mapping = clusterdomain.values(self.root, note=note)
        self.assertEqual(mapping, {"cluster_domain": "example.com"})
        reader.assert_not_called()
        self.assertEqual(len(note), 1)
        self.assertIn("cluster-settings.sops.yaml is missing", note[0])
        self.assertIn("example.com", note[0])

    def test_a_missing_key_falls_back_and_says_so(self):
        note: list[str] = []
        self.assertEqual(self.values({"data": {"other": "x"}}, note=note), {"cluster_domain": "example.com"})
        self.assertEqual(len(note), 1, note)

    def test_the_real_document_reader_refuses_a_plaintext_file(self):
        """`document` is the ONLY sops caller: an unencrypted file is an error, never a value."""
        with self.assertRaises(clusterdomain.SettingsError):
            clusterdomain.document(self.path)


class MainTest(unittest.TestCase):
    """The shell callers' surface: `--value`, `--placeholder`, `--fallback`, `--real`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)

    def run_main(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = clusterdomain.main([*args, "--repo", str(self.root)])
        return code, out.getvalue().strip(), err.getvalue()

    def test_placeholder_needs_no_file(self):
        code, out, _err = self.run_main("--placeholder")
        self.assertEqual((code, out), (0, "${cluster_domain}"))

    def test_fallback_prints_the_documented_value(self):
        code, out, _err = self.run_main("--fallback")
        self.assertEqual((code, out), (0, "example.com"))

    def test_a_keyless_run_prints_the_fallback_on_stdout_and_the_reason_on_stderr(self):
        code, out, err = self.run_main("--value")
        self.assertEqual((code, out), (0, "example.com"))
        self.assertIn("is missing", err)

    def test_real_refuses_the_fallback(self):
        """`--real` is how `domain-scan.py` decides it may judge anything at all — and a caller
        that asked for the real value must not be handed the placeholder to use by mistake."""
        code, out, err = self.run_main("--value", "--real")
        self.assertEqual(code, 1)
        self.assertEqual(out, "", "nothing printed: the caller reads the exit code")
        self.assertIn("is missing", err)


if __name__ == "__main__":
    unittest.main()
