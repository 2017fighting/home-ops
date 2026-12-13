"""Check 25: Casdoor's two-layer init_data.json agrees with itself.

ADR-0077 split Casdoor's ``init_data.json`` into a plaintext skeleton
(``apps/casdoor/init-data-configmap.yaml`` — the OIDC clients, the imported signing
certificate, the gate's sites and permissions) and a SOPS overlay
(``apps/casdoor/init-data.sops.yaml`` — the three kinds of secret-bearing field), because
CI never decrypts SOPS in this repo and lint must READ the policy table. An initContainer
merges the two into the one file Casdoor reads.

The merge is a pure function with one failure that no runtime check catches in time: a
skeleton edited without its overlay. A ``clientSecret`` left as a placeholder — or the
overlay key spelled differently from the placeholder — is written into the database as a
blank or garbage secret, and every login of that client fails at the token endpoint while
Casdoor itself reports health. The initContainer refuses that (``merge.py`` exits non-zero),
which stops the POD; this check stops the COMMIT, so the pod never has to.

Both directions are findings, and both are decided WITHOUT the age key: SOPS encrypts the
VALUES of ``stringData`` and leaves its KEYS in plaintext, so the overlay's key set is
readable from the ciphertext and compared with the placeholders the skeleton names.

What is NOT here: whether a placeholder is in the right FIELD. ``clientSecret`` is the only
field a client needs secret and ``privateKey`` the only one a cert does, but that is the
merge script's and Casdoor's business; this check reads two sets of strings and nothing
about Casdoor's schema.
"""

from __future__ import annotations

import json
import re

import yaml
import yamlio
from lintrepo import Finding
from lintrepo import Snapshot

from ._common import _find

SKELETON = "apps/casdoor/init-data-configmap.yaml"
OVERLAY = "apps/casdoor/init-data.sops.yaml"
EMBEDDED_KEY = "init-data.json"

PLACEHOLDER = re.compile(r"^@@SECRET (.+)@@$")


def _strings(node) -> list[str]:
    if isinstance(node, dict):
        out: list[str] = []
        for value in node.values():
            out.extend(_strings(value))
        return out
    if isinstance(node, list):
        out = []
        for value in node:
            out.extend(_strings(value))
        return out
    if isinstance(node, str):
        return [node]
    return []


def _skeleton_placeholders(snap: Snapshot) -> tuple[set[str], list[Finding]]:
    path = snap.abs(SKELETON)
    text = snap.text.get(path)
    if text is None:
        return set(), [_find("initdata", f"{SKELETON}: not tracked — cannot read the skeleton")]
    try:
        doc = yamlio.load(text)
        embedded = doc["data"][EMBEDDED_KEY]
        skeleton = json.loads(embedded)
    except (yaml.YAMLError, KeyError, TypeError, ValueError) as exc:
        return set(), [_find("initdata", f"{SKELETON}: embedded {EMBEDDED_KEY} unreadable: {exc}")]
    named = set()
    for value in _strings(skeleton):
        m = PLACEHOLDER.match(value)
        if m:
            named.add(m.group(1))
    return named, []


def _overlay_keys(snap: Snapshot) -> tuple[set[str], list[Finding]]:
    path = snap.abs(OVERLAY)
    text = snap.text.get(path)
    if text is None:
        return set(), [_find("initdata", f"{OVERLAY}: not tracked — cannot read the overlay")]
    try:
        doc = yamlio.load(text)
    except yaml.YAMLError as exc:
        return set(), [_find("initdata", f"{OVERLAY}: unreadable: {exc}")]
    if not isinstance(doc, dict) or not isinstance(doc.get("sops"), dict):
        return set(), [_find("initdata", f"{OVERLAY}: has no `sops:` block — encrypt it with sops -e")]
    string_data = doc.get("stringData")
    if not isinstance(string_data, dict):
        return set(), [_find("initdata", f"{OVERLAY}: `stringData` missing or not a mapping")]
    plain = [k for k, v in string_data.items() if isinstance(v, str) and not v.startswith("ENC[")]
    if plain:
        return set(), [_find("initdata", f"{OVERLAY}: plaintext values under stringData: {plain}")]
    return set(string_data), []


def casdoor_init(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    if snap.abs(SKELETON) not in snap.text and snap.abs(OVERLAY) not in snap.text:
        return out  # neither layer exists: nothing to agree
    named, skeleton_problems = _skeleton_placeholders(snap)
    out.extend(skeleton_problems)
    keys, overlay_problems = _overlay_keys(snap)
    out.extend(overlay_problems)
    if skeleton_problems or overlay_problems:
        # a layer that could not be read already said so; a diff against the empty set it
        # returned would restate that as a second, misleading finding
        return out
    for key in sorted(named - keys):
        out.append(
            _find(
                "initdata",
                f"{SKELETON} names secret {key!r} but {OVERLAY} has no such stringData key — "
                f"merge-init-data would stop the pod at Init:Error",
            )
        )
    for key in sorted(keys - named):
        out.append(
            _find(
                "initdata",
                f"{OVERLAY} carries stringData key {key!r} that {SKELETON} never references — "
                f"a secret nobody reads; drop it or add the placeholder",
            )
        )
    return out
