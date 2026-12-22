"""Which documents in a render an OFFLINE judge may look at — stated once.

A render is what Flux will send, and most of it a schema and a server-side dry-run can judge.
Two shapes cannot be, and they are the same two wherever a judge reads a render:

  * a FULLY encrypted document — SOPS rewrote every value, `kind` included, so the API sees a
    resource whose kind is `ENC[AES256_GCM,...]`. kubeconform asks both catalogs for a schema
    for that "kind", gets a 404 from each, and — because a 404 is never cached, only a 200 is —
    pays the network round trip again on EVERY run. Measured 2026-12-06: 39 of these documents
    were 5.3s of validate.sh's 9.0s kubeconform pass, and not one of them could ever have been
    judged.
  * a PARTIALLY encrypted one, produced by the repo's `--encrypted-regex` convention, which
    encrypts `data`/`stringData` and leaves a readable `kind` beside a `sops:` metadata block no
    API knows. The first rule missed it: on 2026-12-05 the server refused it with `strict
    decoding error: unknown field "sops"` and `server-dry-run` reported the object as accepted.

So the rule is a fact about the DOCUMENT, not about the reader: `is_ciphertext`. Flux decrypts
in-cluster first, so both shapes are outside every offline judge's reach — and a judge that
looked anyway would be inventing a verdict.

WHAT THIS MODULE DOES NOT DO: it does not decide what an offline judge then does with the
kept documents, and it does not read files. `server-dry-run` skips and COUNTS them, naming them
in its OK line; `buildroots` withholds them from the kubeconform pass. Both need one authority
for the rule, which is this file.

Usage: imported by `buildroots.py` and `server-dry-run.py`; contract suite
`scripts/tests/test_rendereddocs.py`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import re
from typing import Any

import yaml
import yamlio

# A SOPS-encrypted value: `ENC[AES256_GCM,data:...]`. Matched on the VALUE, not on the presence
# of a `sops:` block, because the `kind` line is what a schema lookup chokes on and the only
# thing a reader needs to decide this.
CIPHERTEXT = re.compile(r"^ENC\[")

# The metadata key `sops -e --encrypted-regex` leaves in plaintext around the encrypted values.
SOPS = "sops"


def is_ciphertext(doc: Any) -> bool:
    """True when the cluster — and so Flux, and so no offline judge — cannot see this document.

    A mapping is required in both branches: a `sops:` in some other shape (a string, a list) is
    not the metadata block this rule knows about, so it is not silently skipped.
    """
    if not isinstance(doc, dict):
        return False
    kind = doc.get("kind")
    if isinstance(kind, str) and CIPHERTEXT.match(kind):
        return True
    return isinstance(doc.get(SOPS), dict)


@dataclass(frozen=True)
class Judgeable:
    """One render, split by what an offline judge may see.

    `kept` is the documents a schema or an API call can be asked about; `ciphertext` counts the
    ones withheld (both shapes above); `not_objects` counts documents that are not mappings at
    all — a stray scalar or list between documents, which no judge can be asked about either,
    and which the renderer's own findings cover.
    """

    kept: tuple[dict, ...]
    ciphertext: int = 0
    not_objects: int = 0

    @property
    def dropped(self) -> int:
        return self.ciphertext + self.not_objects


def judgeable(documents: Iterable[Any]) -> Judgeable:
    """Split already-parsed documents. The one implementation of the rule."""
    kept: list[dict] = []
    ciphertext = 0
    not_objects = 0
    for doc in documents:
        if not isinstance(doc, dict):
            not_objects += 1
            continue
        if is_ciphertext(doc):
            ciphertext += 1
            continue
        kept.append(doc)
    return Judgeable(kept=tuple(kept), ciphertext=ciphertext, not_objects=not_objects)


def dump_stream(documents: Iterable[Any]) -> str:
    """Serialize documents as an explicit-`---` multi-document YAML stream.

    Both offline render consumers (`judgeable_text` for kubeconform, `server-dry-run` for
    `kubectl apply -f -`) feed document streams that require explicit `---` separators
    between mappings.
    """
    return "".join(yaml.safe_dump(doc, sort_keys=False, explicit_start=True) for doc in documents)


@dataclass(frozen=True)
class Conform:
    """What the schema pass may read for one render, from already-parsed documents.

    `text` is empty when nothing was judgeable, which the manifest states as `conform: null`.
    `withheld` counts ciphertext documents only; a stray non-mapping is counted separately by
    `judgeable` and is the renderer's own finding.
    """

    text: str
    withheld: int = 0


def conform_text(documents: Iterable[Any], stdout: str) -> Conform:
    """The conform half of one render, without re-parsing `stdout`.

    `buildroots` has the parsed documents already (for the namespace guardrail), so this takes
    them alongside the raw text: when nothing was dropped, `stdout` is reused verbatim rather
    than re-serializing every clean manifest through pure-Python `yaml.safe_dump`.
    """
    judged = judgeable(documents)
    if judged.dropped == 0:
        return Conform(text=stdout, withheld=judged.ciphertext)
    return Conform(text=dump_stream(judged.kept), withheld=judged.ciphertext)


def judgeable_text(text: str) -> tuple[str, Judgeable]:
    """The same split for a render's TEXT, answering the judgeable half as YAML again.

    The returned text carries only the kept documents, each with an explicit `---`, so it can be
    written straight to the directory a schema pass reads. Empty when nothing was judgeable —
    the caller decides whether to write a file at all.
    """
    judged = judgeable(yamlio.load_all(text))
    return dump_stream(judged.kept), judged
