"""Contract tests for `scripts/rendereddocs.py` — which documents an offline judge may see.

The module exists because TWO judges read the same renders and must agree on one rule
(`server-dry-run`, which skips and counts, and `buildroots`, which withholds them from the
kubeconform pass). So the cases here name SHAPES of a document, not the members' CLIs: what
counts as ciphertext, what counts as "not an object at all", and what survives — plus the one
property both callers depend on, that the split keeps EVERY judgeable document and re-emits it
as text a schema pass can read.

The shapes are the ones the repository actually carries, not invented ones: a fully encrypted
document (every value is `ENC[…]`, `kind` included), a partially encrypted one produced by
`--encrypted-regex` (`kind` readable, `sops:` block present), and the same `sops` key in some
OTHER shape — which must NOT be skipped, because a mapping is the only thing that is the
metadata block this rule knows.

The fixtures are READ with `yamlio.load`, like every other read in this repo (check 22 in
`scripts/checks/loader.py` forbids `yaml.safe_load*` outside `yamlio.py` itself) — the shapes are
strings here, not files, and `yamlio` answers strings.

Usage: uv run scripts/tests/test_rendereddocs.py   (also a stage of validate:checks)
"""

from __future__ import annotations

import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
sys.path.insert(0, str(SCRIPTS))

import rendereddocs  # noqa: E402
import yamlio  # noqa: E402

# A fully encrypted document: SOPS rewrote the keys, so even `kind` is ciphertext. Quoted
# because a bare `ENC[AES256_GCM,...]` is a YAML flow sequence, not the string SOPS writes.
FULLY_ENCRYPTED = """\
{"kind": "ENC[AES256_GCM,data:pt1Zw2LVpM2hROoI,iv:Iv0Y,type:str]",
 "data": {"k": "ENC[AES256_GCM,data:+kVBQMi4,iv:osf4,type:str]"},
 "sops": {"version": "3.10.2", "age": []}}
"""

# The `--encrypted-regex` shape: `kind` and `metadata` stay readable, `data` does not, and a
# `sops:` block sits where no schema allows one.
PARTIALLY_ENCRYPTED = """\
apiVersion: v1
kind: Secret
metadata:
  name: headlamp-oidc
  namespace: headlamp
data:
  client-secret: ENC[AES256_GCM,data:9U0OmyYe,iv:LLEc,type:str]
sops:
  version: 3.10.2
  mac: ENC[AES256_GCM,data:2KGbyM6,type:str]
"""

PLAIN = """\
apiVersion: v1
kind: Namespace
metadata:
  name: authelia
"""


class IsCiphertextTest(unittest.TestCase):
    """The one rule both judges import."""

    def test_a_fully_encrypted_document_is_ciphertext(self) -> None:
        doc = yamlio.load(FULLY_ENCRYPTED)
        self.assertTrue(rendereddocs.is_ciphertext(doc))
        self.assertEqual(doc["kind"][:4], "ENC[", "the fixture must carry the shape it claims")

    def test_a_partially_encrypted_document_is_ciphertext(self) -> None:
        """The shape that slipped the fully-encrypted rule on 2026-12-05."""
        doc = yamlio.load(PARTIALLY_ENCRYPTED)
        self.assertEqual(doc["kind"], "Secret", "this shape HAS a readable kind, which is the point")
        self.assertTrue(rendereddocs.is_ciphertext(doc))

    def test_a_sops_key_in_another_shape_is_not_a_finding_of_this_rule(self) -> None:
        """A mapping is the metadata block; a string or a list is not, and must not be skipped.

        Skipping it would hide a real manifest from every judge on the strength of one word.
        """
        for shape in ("sops: a string\nkind: Namespace\n", "sops: [1, 2]\nkind: Namespace\n"):
            with self.subTest(shape=shape):
                self.assertFalse(rendereddocs.is_ciphertext(yamlio.load(shape)))

    def test_a_plain_document_is_not_ciphertext(self) -> None:
        self.assertFalse(rendereddocs.is_ciphertext(yamlio.load(PLAIN)))

    def test_something_that_is_not_a_mapping_is_not_ciphertext(self) -> None:
        """It is `not_objects` — a different bucket, counted separately (see `judgeable`)."""
        for doc in (None, "ENC[AES256_GCM,data:x]", ["a", 1], 7):
            with self.subTest(doc=doc):
                self.assertFalse(rendereddocs.is_ciphertext(doc))

    def test_a_kind_that_only_starts_like_ciphertext_is_ciphertext(self) -> None:
        """SOPS writes `ENC[`, and the regexp is anchored: an `ENC[` PREFIX is the whole shape."""
        self.assertTrue(rendereddocs.is_ciphertext({"kind": "ENC[AES256_GCM,data:x]"}))
        self.assertFalse(rendereddocs.is_ciphertext({"kind": "xENC[AES256_GCM,data:x]"}))


class JudgeableTest(unittest.TestCase):
    """The split both callers make."""

    def test_every_shape_is_bucketed_once(self) -> None:
        judged = rendereddocs.judgeable(
            [yamlio.load(PLAIN), yamlio.load(FULLY_ENCRYPTED), None, yamlio.load(PARTIALLY_ENCRYPTED)]
        )
        self.assertEqual([d["kind"] for d in judged.kept], ["Namespace"])
        self.assertEqual(judged.ciphertext, 2)
        self.assertEqual(judged.not_objects, 1)
        self.assertEqual(judged.dropped, 3, "nothing may fall between the buckets")

    def test_nothing_judgeable_is_a_valid_answer(self) -> None:
        """The render where every document is secret: the caller decides whether that is a
        skip (the dry-run) or a file not worth writing (the conform directory)."""
        judged = rendereddocs.judgeable(yamlio.load_all(FULLY_ENCRYPTED))
        self.assertEqual(judged.kept, ())
        self.assertEqual(judged.ciphertext, 1)

    def test_the_kept_documents_are_the_dicts_that_were_passed_in(self) -> None:
        """No copy, no rewrite: the dry-run sends these exact objects to kubectl."""
        doc = yamlio.load(PLAIN)
        self.assertIs(rendereddocs.judgeable([doc]).kept[0], doc)


class ConformTextTest(unittest.TestCase):
    """The `conform` half the manifest records: empty text is `conform: null`."""

    def test_a_clean_render_is_reused_verbatim(self) -> None:
        conform = rendereddocs.conform_text(yamlio.load_all(PLAIN), PLAIN)
        self.assertEqual(conform.text, PLAIN)
        self.assertEqual(conform.withheld, 0)

    def test_a_mixed_render_keeps_only_the_judgeable_documents(self) -> None:
        text = "\n---\n".join([PLAIN, FULLY_ENCRYPTED, PARTIALLY_ENCRYPTED])
        conform = rendereddocs.conform_text(yamlio.load_all(text), text)
        self.assertEqual(conform.withheld, 2)
        self.assertEqual([d["kind"] for d in yamlio.load_all(conform.text)], ["Namespace"])

    def test_an_all_ciphertext_render_answers_empty_text(self) -> None:
        conform = rendereddocs.conform_text(yamlio.load_all(FULLY_ENCRYPTED), FULLY_ENCRYPTED)
        self.assertEqual(conform.text, "")
        self.assertEqual(conform.withheld, 1)

    def test_conform_text_uses_the_parsed_documents_not_the_text(self) -> None:
        """`buildroots` already parsed once; a malformed `stdout` is never re-read."""
        conform = rendereddocs.conform_text(yamlio.load_all(FULLY_ENCRYPTED), "not: [valid")
        self.assertEqual(conform.text, "")
        self.assertEqual(conform.withheld, 1)


class JudgeableTextTest(unittest.TestCase):
    """The text half, which is what the kubeconform pass reads."""

    def test_the_text_carries_the_kept_documents_and_only_those(self) -> None:
        text = "\n---\n".join([FULLY_ENCRYPTED, PLAIN, PARTIALLY_ENCRYPTED])
        body, judged = rendereddocs.judgeable_text(text)
        self.assertEqual(judged.ciphertext, 2)
        self.assertEqual([d["kind"] for d in yamlio.load_all(body)], ["Namespace"])

    def test_every_kept_document_is_its_own_yaml_document(self) -> None:
        """kubeconform reads this as a file of documents: two mappings with no `---` between
        them are one malformed document, which is the failure a schema pass reports as a
        parse error instead of a verdict."""
        body, _ = rendereddocs.judgeable_text(PLAIN + "---\n" + PLAIN.replace("authelia", "openlist"))
        self.assertEqual(body.count("---"), 2)
        self.assertEqual(len(list(yamlio.load_all(body))), 2)

    def test_a_render_of_nothing_but_ciphertext_answers_empty_text(self) -> None:
        body, judged = rendereddocs.judgeable_text(FULLY_ENCRYPTED)
        self.assertEqual(body, "")
        self.assertEqual(judged.kept, ())

    def test_the_split_is_lossless_for_a_real_render(self) -> None:
        """Kept + dropped is exactly what was read — the arithmetic an OK line reports."""
        text = "\n---\n".join([PLAIN, FULLY_ENCRYPTED])
        body, judged = rendereddocs.judgeable_text(text)
        self.assertEqual(len(list(yamlio.load_all(body))) + judged.dropped, len(list(yamlio.load_all(text))))

    def test_dump_stream_separates_every_document_with_explicit_markers(self) -> None:
        body = rendereddocs.dump_stream([yamlio.load(PLAIN), yamlio.load(PLAIN.replace("authelia", "openlist"))])
        self.assertEqual(body.count("---"), 2)
        self.assertEqual([d["metadata"]["name"] for d in yamlio.load_all(body)], ["authelia", "openlist"])
        self.assertEqual(rendereddocs.dump_stream([]), "")


if __name__ == "__main__":
    unittest.main()
