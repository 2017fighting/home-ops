"""Checks 16, 19, 20, 21, 23: retired superpowers record, docs commands, structural YAML key order,
SOPS recipient, ADR numbering."""

from __future__ import annotations

import base64
import re

from lintrepo import CannotRun
from lintrepo import Finding
from lintrepo import Snapshot
import reporead

from ._common import _find

# --------------------------------------------------- 16. retired superpowers
# The tombstone (ADR-0028, #234): docs/superpowers/ is where the design docs a
# tool this repo no longer uses were written, and it must not grow. Kept IN
# PLACE rather than moved or deleted because six files outside it reference
# these paths by name — clusters/home/app-registry.yaml,
# clusters/home/hardlink-substrate.yaml, infrastructure/sources/cilium.yaml,
# renovate.json5, docs/research/dscp-egress/03-hath-and-platform.md and
# ADR-0026's body — and because the signal that matters is this check, not the
# directory's name.
#
# Both directions, deliberately. An ADDITION is the failure being prevented; a
# REMOVAL breaks those six references silently, which is the one mistake this
# frozen record can still make for you. A deliberate change edits the tuples
# below, in a commit that says why.
#
# The tombstone's marker line is asserted verbatim (its first prose line), so a
# deleted or gutted README fails here rather than leaving a frozen tree nobody
# explains — a tombstone that scans nothing asserts nothing. (The check numbered
# 15 was the retired-registry tombstone; it left with that subject's last
# artefact in #228, ADR-0026. The number is not reused: docs reference it.)
SUPERPOWERS_DIR = "docs/superpowers"
SUPERPOWERS_TOMBSTONE = f"{SUPERPOWERS_DIR}/README.md"
SUPERPOWERS_MARKER = (
    "**RETIRED** — frozen history. Nothing new is written here; see [ADR-0028](../adr/0028-superpowers-retired.md)."
)
SUPERPOWERS_PLANS = (
    "plans/2026-07-09-app-foundation.md",
    "plans/2026-07-09-storage-foundation.md",
    "plans/2026-07-10-cnpg-iscsi-migration.md",
    "plans/2026-07-16-gitea-secrets-sops.md",
    "plans/2026-07-16-grafana-cnpg-migration.md",
    "plans/2026-07-21-authelia-lldap-backend.md",
    "plans/2026-07-21-flux-notifier.md",
    "plans/2026-08-16-flux-notifier-v2.md",
    "plans/2026-08-22-workload-profile-patch-components.md",
    "plans/2026-08-27-app-registry-resourceset.md",
    "plans/2026-08-28-hardlink-substrate-resourceset.md",
    "plans/2026-08-29-cnpg-role-password-mirror.md",
    "plans/2026-08-29-edge-parentref-component.md",
    "plans/2026-09-08-cnpg-official-image-imagevolume.md",
    "plans/2026-09-09-k8s-1-35-talos-1-14-upgrade.md",
    "plans/2026-09-23-meilisearch-1-54-upgrade.md",
)
SUPERPOWERS_SPECS = (
    "specs/2026-06-26-new-api-deploy-design.md",
    "specs/2026-07-09-app-foundation-design.md",
    "specs/2026-07-09-storage-foundation-design.md",
    "specs/2026-07-10-cnpg-iscsi-migration-design.md",
    "specs/2026-07-11-wave4-media-pipeline-design.md",
    "specs/2026-07-13-glance-configmap-annotations-design.md",
    "specs/2026-07-16-gitea-secrets-sops-design.md",
    "specs/2026-07-16-grafana-cnpg-migration-design.md",
    "specs/2026-07-18-renovate-selfhost-design.md",
    "specs/2026-07-18-talos-disk-read-throttle-design.md",
    "specs/2026-07-21-authelia-lldap-backend-design.md",
    "specs/2026-07-21-flux-bark-notifier-design.md",
    "specs/2026-08-16-flux-notifier-v2-notification-controller-design.md",
    "specs/2026-08-22-workload-profile-patch-components-design.md",
    "specs/2026-08-27-app-registry-resourceset-design.md",
    "specs/2026-08-28-hardlink-substrate-resourceset-design.md",
    "specs/2026-08-29-cnpg-role-password-mirror-design.md",
    "specs/2026-08-29-edge-parentref-component-design.md",
)
SUPERPOWERS_FROZEN = (
    {f"{SUPERPOWERS_DIR}/{p}" for p in SUPERPOWERS_PLANS}
    | {f"{SUPERPOWERS_DIR}/{p}" for p in SUPERPOWERS_SPECS}
    | {SUPERPOWERS_TOMBSTONE}
)


def superpowers(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    # git ls-files already answers repo-root-relative paths (the tuples above are
    # stored the same way, minus the leading directory) — verified, not assumed.
    live = {p for p in snap.tracked if p.startswith(f"{SUPERPOWERS_DIR}/")}
    if not live:
        out.append(
            _find(
                "superpowers",
                f"selector matched ZERO tracked files under {SUPERPOWERS_DIR}/ — the frozen "
                f"record vanished (checked out at the wrong ref?), and a tombstone that guards "
                f"nothing asserts nothing",
            )
        )
        return out
    for path in sorted(live - SUPERPOWERS_FROZEN):
        out.append(
            _find(
                "superpowers",
                f"{path}: the superpowers record is frozen (ADR-0028, #234) — nothing new goes "
                f"here. A design is a GitHub issue (docs/agents/issue-tracker.md), a decision is "
                f"docs/adr/, a domain term is CONTEXT.md",
            )
        )
    for path in sorted(SUPERPOWERS_FROZEN - live):
        out.append(
            _find(
                "superpowers",
                f"{path}: listed in the frozen record but no longer tracked — six files reference "
                f"this tree by path, so a removal is not silent maintenance; a deliberate change "
                f"edits SUPERPOWERS_PLANS/SUPERPOWERS_SPECS in scripts/checks/docs_order.py (ADR-0028)",
            )
        )
    if SUPERPOWERS_MARKER not in snap.read_text(snap.abs(SUPERPOWERS_TOMBSTONE)):
        out.append(
            _find(
                "superpowers",
                f"{SUPERPOWERS_TOMBSTONE}: the tombstone's marker line is missing — it must read "
                f"verbatim {SUPERPOWERS_MARKER!r} (ADR-0028); a frozen tree with no explanation "
                f"is read as an active one",
            )
        )
    return out



# ---------------------------------- 19. the commands the docs advertise (#365)
# CLAUDE.md is loaded into every agent's context and the README is the front door, and
# both tell a reader to type things: `mise run <task>`, `bash scripts/<file>`,
# `terraform -chdir=<dir>`. Nothing verified any of it, so a renamed task or a moved
# script silently invalidated every document that named it. Not hypothetical — #361 moved
# the gate, and CLAUDE.md's terraform block went on describing a direnv mapping that no
# longer existed; a document is the last place a reader looks for a stale name.
#
# WHAT IS JUDGED: the FENCED blocks only, and only whether a NAME resolves — the task
# exists or is declared as an alias, the script is a tracked file, the chdir target is a
# tracked directory. Prose carries illustrative commands on purpose ("a row naming
# `profile` now fails lint"), so judging prose would either fire on examples or need an
# escape syntax nothing else in this repository has.
#
# WHAT IS NOT JUDGED, said out loud so a green run is not read as more than it is:
# whether a documented recipe WORKS — its flags, its arguments, the environment it needs
# — and whether the sentence beside it is still true. This check catches a name that
# resolves nowhere; it cannot catch a sentence that lies.
DOC_COMMANDS = ("CLAUDE.md", "README.md")
MISE_CONFIG = reporead.MISE_CONFIG
# `mise run` is spelled task-first in these documents. A flag in that position would be
# read as the task name, so the finding would name the flag — which reads as "teach the
# check", the right first reaction, rather than as a mystery.
MISE_RUN = re.compile(r"\bmise\s+run\s+([A-Za-z0-9][A-Za-z0-9:_.-]*)")
SCRIPT_REF = re.compile(r"\bscripts/[A-Za-z0-9_.-]+")
CHDIR_REF = re.compile(r"-chdir=([A-Za-z0-9_./-]+)")


def fenced_blocks(text: str) -> list[str]:
    """The bodies of a markdown document's fenced code blocks, in order.

    An unterminated fence runs to the end of the document rather than raising: a broken
    fence is a broken document, and the reader should still be told about the names in it.
    """
    bodies: list[str] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        if lines[i].lstrip().startswith("```"):
            body: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].lstrip().startswith("```"):
                body.append(lines[i])
                i += 1
            bodies.append("\n".join(body))
        i += 1
    return bodies


def mise_task_names(snap: Snapshot) -> set[str] | None:
    """Every task name and declared alias, or None when the table is not tracked.

    Aliases count: `mise run audit-test` is a legal command in this repository because a
    row declares that alias, and a check that only knew task names would report it.
    """
    path = snap.abs(MISE_CONFIG)
    if path not in snap.text:
        return None
    try:
        config = reporead.load_mise_config(snap.text[path], source=str(path))
    except reporead.RepoReadError as err:
        raise CannotRun(path, err.err) from None
    return reporead.mise_task_names(config)


def tracked(snap: Snapshot, rel: str) -> bool:
    """True for a tracked file, or a directory the index has something beneath."""
    return rel in snap.tracked or any(path.startswith(rel + "/") for path in snap.tracked)


def docs(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    names = mise_task_names(snap)
    for doc in DOC_COMMANDS:
        path = snap.abs(doc)
        if path not in snap.text:
            continue  # not tracked: there is no document here to judge
        tasks: list[str] = []
        refs: set[str] = set()
        chdirs: set[str] = set()
        for block in fenced_blocks(snap.text[path]):
            tasks.extend(MISE_RUN.findall(block))
            refs.update(SCRIPT_REF.findall(block))
            chdirs.update(CHDIR_REF.findall(block))
        if tasks and names is None:
            out.append(
                _find(
                    "docs",
                    f"{doc}: {len(tasks)} `mise run` citation(s) cannot be judged — "
                    f"{MISE_CONFIG} is not tracked, so there is no task table to resolve them "
                    f"against",
                )
            )
        elif names is not None:
            for task in sorted(set(tasks)):
                if task not in names:
                    out.append(
                        _find(
                            "docs",
                            f"{doc}: `mise run {task}` — no task or alias by that name in "
                            f"{MISE_CONFIG}; a renamed task leaves every document that cites it "
                            f"stale",
                        )
                    )
        for ref in sorted(refs):
            if not tracked(snap, ref):
                out.append(_find("docs", f"{doc}: `{ref}` — no tracked file or directory at that path"))
        for target in sorted(chdirs):
            if not tracked(snap, target):
                out.append(_find("docs", f"{doc}: `-chdir={target}` — no tracked directory at that path"))
    return out


# ---------------------------- 20. structural YAML key order, owned here (#366)
# The rules for KEY ORDER have lived in `.agents/instructions/sorting.instructions.md`, an
# always-loaded document whose own first line says that without it "the repo drifts" — a
# mechanical rule enforced by prose, which is the arrangement that lets it drift anyway.
# This check takes the STRUCTURAL half of that rule, so the document can stop repeating it:
#
#   top level:  apiVersion -> kind -> metadata -> spec -> status
#   metadata:   name -> namespace -> labels -> annotations -> finalizers
#
# Both tuples below are the ONE declaration; a rule change is an edit here, not a revision
# every agent must re-read. Per-kind field sequences (HelmRelease, HTTPRoute, …) stay in
# that document for now — a larger table, and a later ticket.
#
# WHAT IS JUDGED: the relative order of the keys the table NAMES. A key it does not name is
# ignored rather than placed — `data` on a ConfigMap, `rules` on a Role, `ownerReferences` —
# because the document's own instruction for those is "keep the order the surrounding files
# already use", and inventing an order here would be a second rule.
#
# THE NAMESPACE RULE IS NOT HERE, on purpose: "every namespaced object names its namespace"
# needs to know which kinds are namespaced, and the only place that question is answerable
# is the render, where the schemas are — `scripts/buildroots.py`'s namespace guardrail
# asserts it there (#477). Restating it here would mean a second hand-kept kind table.
#
# VENDORED FILES ARE EXEMPT, each entry saying where its protocol lives: those are copies
# of upstream documents whose re-vendor procedure is "diff the tag, re-apply these N
# deviations". Their key order is the generator's or upstream's, so reordering one would
# add an undocumented difference to a file whose trustworthiness IS that list (ADR-0017 and
# the snapshot-controller kustomization header). Measured when this check landed: they were
# the only files in the repository that failed the rule.
TOP_LEVEL_ORDER = ("apiVersion", "kind", "metadata", "spec", "status")
METADATA_ORDER = ("name", "namespace", "labels", "annotations", "finalizers")
VENDORED = {
    "infrastructure/snapshot-controller/00-crds.yaml": "vendored external-snapshotter CRDs — re-vendor procedure in that directory's kustomization header",
    "infrastructure/snapshot-controller/10-rbac.yaml": "vendored external-snapshotter RBAC — same header",
    "infrastructure/snapshot-controller/20-controller.yaml": "vendored external-snapshotter controller — same header",
    "infrastructure/storage/truenas-csi-driver.yaml": "vendored truenas-csi driver — ADR-0017; deviations listed in storage/kustomization.yaml",
}


def breaking_pair(document: dict, order: tuple[str, ...]) -> tuple[str, str] | None:
    """The first adjacent pair, among keys the table names, that breaks the declared order."""
    previous: str | None = None
    for key in document:
        if key not in order:
            continue
        if previous is not None and order.index(key) < order.index(previous):
            return previous, key
        previous = key
    return None


def key_order(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    for path in sorted(snap.docs):
        rel = snap.rel(path)
        if rel in VENDORED:
            continue
        documents = snap.docs[path]
        for number, document in enumerate(documents, start=1):
            if not isinstance(document, dict):
                continue  # the reader's shape finding, not this check's
            where = rel if len(documents) == 1 else f"{rel} (document {number})"
            pair = breaking_pair(document, TOP_LEVEL_ORDER)
            if pair is not None:
                out.append(
                    _find(
                        "order",
                        f"{where}: key order — `{pair[1]}` must come before `{pair[0]}` "
                        f"(top level: {' -> '.join(TOP_LEVEL_ORDER)}; check 20 owns this rule, "
                        f"and a vendored file's exemption is the VENDORED table beside it)",
                    )
                )
            metadata = document.get("metadata")
            if isinstance(metadata, dict):
                pair = breaking_pair(metadata, METADATA_ORDER)
                if pair is not None:
                    out.append(
                        _find(
                            "order",
                            f"{where}: key order — metadata.`{pair[1]}` must come before "
                            f"metadata.`{pair[0]}` (metadata: {' -> '.join(METADATA_ORDER)})",
                        )
                    )
    return out


# ---------------------------- 21. the SOPS recipient is post-quantum (ADR-0054)
# Every `*.sops.yaml` is encrypted to the one recipient `.sops.yaml` names, and that
# recipient must be an `age1pq1…` key (hybrid ML-KEM, ADR-0054 D1). age v1.4 only WARNS on
# a legacy `age1…` X25519 recipient and the warning goes to the stderr of whoever ran sops,
# which nobody reads in a commit — this check is what makes a regression a red validate.sh
# instead. The two halves it judges:
#
#   the creation rules   `.sops.yaml` names exactly one `age:` recipient and it is `age1pq1`
#   every ciphertext     the one `sops.age[].enc` stanza decodes to an age header whose
#                        recipient line is the ML-KEM stanza type, not `X25519`
#
# A `*.sops.yaml` with no `sops:` block is a file on its way to being encrypted (the add-app
# scaffold, a test fixture) and is not this check's subject — the producer's own `sops -e`
# and the Flux decrypt are what judge it. The stanza is read rather than trusted because the
# two can drift: `sops updatekeys` re-wraps a file to whatever `.sops.yaml` says, so a legacy
# recipient re-added to the rules and run over the repo would leave every file readable by
# the old key with the config looking innocent.

SOPS_RULES = reporead.SOPS_CONFIG
SOPS_SUFFIX = ".sops.yaml"
PQ_RECIPIENT = re.compile(r"^age1pq1[a-z0-9]+$")
# `sops.age[].enc` is an ASCII-ARMORED age file (the data key, wrapped to its recipient):
# a BEGIN/END line around base64 lines, each one an UNPADDED base64 of a piece of the age
# header. The recipient stanza is the header's `-> <TYPE> …` line: a legacy file says
# `-> X25519 …`, a post-quantum one `-> mlkem768x25519 …` (the c2sp age-plugin stanza name for the
# hybrid ML-KEM-768 + X25519 recipient age v1.3 introduced).
PQ_STANZA = "mlkem768x25519"
LEGACY_STANZA = "X25519"


def _sops_recipient_stanzas(enc: str) -> str:
    """The decoded age header of one `sops.age[].enc` stanza, as one string (armour stripped).

    The armour lines are concatenated BEFORE decoding is not possible (each is its own
    base64 of its own bytes), so the decoded pieces are joined afterwards: the first armour
    line decodes to `age-encryption.org/v1\n-> <TYPE> …`, the version line and the recipient
    stanza in ONE piece, and no per-line `startswith` can see the `->`. A caller searches the
    joined header for `\n-> ` lines.
    """
    pieces: list[str] = []
    for line in enc.splitlines():
        if not line or line.startswith("-----"):
            continue
        try:
            pieces.append(base64.b64decode(line + "=" * (-len(line) % 4)).decode("utf-8", errors="replace"))
        except (ValueError, TypeError):
            continue
    return "".join(pieces)


def _stanza_types(header: str) -> list[str]:
    """The recipient stanza types of a decoded age header (`X25519`, `mlkem768x25519`, …)."""
    return [m.group(1) for m in re.finditer(r"(?:^|\n)-> ([A-Za-z0-9]+) ", header)]


def sops_recipient(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    rules = snap.text.get(snap.abs(SOPS_RULES))
    if rules is not None:
        recipients = reporead.sops_age_recipients(rules)
        if len(recipients) != 1:
            out.append(
                _find(
                    "sops",
                    f"{SOPS_RULES}: names {len(recipients)} age recipient(s) — exactly one (ADR-0054 D1); "
                    "a second recipient is a second way for every file to become decryptable",
                )
            )
        for recipient in recipients:
            if not PQ_RECIPIENT.match(recipient):
                out.append(
                    _find(
                        "sops",
                        f"{SOPS_RULES}: age recipient `{recipient[:14]}…` is not post-quantum — "
                        "the recipient must start `age1pq1` (ADR-0054); `age-keygen` (age >= 1.3) "
                        "makes one, `sops updatekeys -y <file>` re-wraps to it",
                    )
                )
    for path in sorted(snap.docs):
        rel = snap.rel(path)
        if not rel.endswith(SOPS_SUFFIX):
            continue
        for number, document in enumerate(snap.docs[path], start=1):
            if not isinstance(document, dict) or not isinstance(document.get("sops"), dict):
                continue  # not an encrypted file: the producer's `sops -e` and Flux judge it
            where = rel if len(snap.docs[path]) == 1 else f"{rel} (document {number})"
            stanzas = document["sops"].get("age")
            if not isinstance(stanzas, list) or not stanzas:
                out.append(_find("sops", f"{where}: sops.age holds no recipient stanza"))
                continue
            if len(stanzas) != 1:
                out.append(
                    _find(
                        "sops",
                        f"{where}: encrypted to {len(stanzas)} age recipient(s) — exactly one (ADR-0054 D1); "
                        f"`sops updatekeys -y {rel}` syncs it with {SOPS_RULES}",
                    )
                )
            types = [
                kind
                for s in stanzas
                if isinstance(s, dict)
                for kind in _stanza_types(_sops_recipient_stanzas(s.get("enc", "")))
            ]
            legacy = any(kind == LEGACY_STANZA for kind in types)
            pq = any(kind == PQ_STANZA for kind in types)
            if legacy or not pq:
                out.append(
                    _find(
                        "sops",
                        f"{where}: encrypted to a legacy (non-post-quantum) age recipient (ADR-0054) — "
                        f"`sops updatekeys -y {rel}` re-wraps it to the one {SOPS_RULES} names",
                    )
                )
    return out




# ------------------------------- 23. one number, one decision (2026-12-10)
# THE FAILURE THIS EXISTS FOR, timed: #631 and #632 were written hours apart on 2026-12-10,
# each scanned `docs/adr/` for the highest number, and each took 0069 —
# `0069-casdoor-holds-the-directory.md` and `0069-pools-run-a-toolbox-image.md` then sat on
# `main` together with every run of this lint reporting the repository consistent. Nobody
# was careless; two branches that cannot see each other are the shape of the work, and the
# number is not a label — it is the CITATION. CONTEXT.md, ADR headers and manifest comments
# write "ADR-0054", "ADR-0062" far more often than they write a title, so two files under one
# number is one citation that answers two questions.
#
# WHAT IS JUDGED: every tracked `docs/adr/*.md` is named `NNNN-slug.md`, no two share NNNN,
# and every `](NNNN-slug.md)` link inside one of them resolves to a tracked file (a
# renumbering that leaves its inbound links behind is the same defect, one indirection
# later — it is how the 0069 fix had to be done by hand).
#
# WHAT IS NOT, said out loud so a green run is not read as more than it is: CONTIGUITY.
# ADR-FORMAT deletes the ADR a new one replaces and Git keeps it, so a missing number is the
# expected shape and a "numbers are dense" rule would flag the format's own instruction —
# the opposite of check 15's reasoning, where the hole IS the history. And PROSE: an ADR
# that names `ADR-0031` without linking it is not judged, for the reason check 19 gives about
# illustrative commands — prose carries examples, and a link is a claim about a path.
ADR_FILE = re.compile(r"\Adocs/adr/(?P<number>\d{4})-(?P<slug>[a-z0-9]+(?:-[a-z0-9]+)*)\.md\Z")
ADR_LINK = re.compile(r"\]\((?P<target>\d{4}-[a-z0-9]+(?:-[a-z0-9]+)*\.md)(?:#[^)]*)?\)")


def adr_numbers(snap: Snapshot) -> list[Finding]:
    out: list[Finding] = []
    claimed: dict[str, list[str]] = {}
    for rel in sorted(snap.tracked):
        if not rel.startswith("docs/adr/") or not rel.endswith(".md"):
            continue
        name = rel[len("docs/adr/") :]
        matched = ADR_FILE.match(rel)
        if matched is None:
            out.append(
                _find(
                    "docs",
                    f"{rel}: not `NNNN-slug.md` — an ADR's number is the key every document "
                    "cites it by, so the filename is the only place it is stated (ADR-FORMAT)",
                )
            )
            continue
        claimed.setdefault(matched["number"], []).append(name)
    for number, names in sorted(claimed.items()):
        if len(names) > 1:
            out.append(
                _find(
                    "docs",
                    f"docs/adr: {len(names)} decisions claim number {number} — "
                    f"{', '.join(sorted(names))}; the number is the citation, so one of them "
                    "must take the next free one and follow its own references (2026-12-10)",
                )
            )
    for path in sorted(snap.text):
        rel = snap.rel(path)
        if not rel.startswith("docs/adr/"):
            continue
        for target in sorted(set(ADR_LINK.findall(snap.text[path]))):
            if f"docs/adr/{target}" not in snap.tracked:
                out.append(
                    _find(
                        "docs",
                        f"{rel}: links `{target}`, which is not a tracked file in docs/adr — "
                        "a renumbered ADR keeps its number and loses its inbound links",
                    )
                )
    return out
