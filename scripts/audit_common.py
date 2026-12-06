"""The audit family's exit-code, cluster-read, tracked-YAML and report contract, in one place.

Not a script — imported by the audits beside it (`ns-audit`, `pv-audit`, `pvc-audit`, `va-audit`,
`image-audit`, `spegel-verify`) and, for the exit-2 half only, by `lookups` and `verify-images`.
`render-namespace-check` was the eighth member until #477 folded it into the render pass, where
the evidence it judges is produced.

THE CONTRACT, which every member answers in:

    0   clean — nothing to report
    1   found something — a finding, printed on stderr
    2   could not look — missing tool, unreachable cluster, unreadable response

A FOURTH ANSWER, `Skipped`, shares CLEAN's exit code and nothing else: the check could not be
ASKED here — no age key on this machine, no `uklans/cache-domains` clone in a fresh checkout —
which is neither a pass nor a refusal. It prints one `<program>: SKIP (…)` line on STDERR, so it
can never be mistaken for the OK line by a caller reading stdout alone, and it exits 0 because a
gate that legitimately cannot look must not go red. That is the whole reason it is a constructor
of its own rather than `clean()` with a prefix: `ntfy-credentials-check` printed its skip to
stdout and `lancache-zones` exited 1 for an unreadable input — the code real drift uses — which
are the two states this answer removes. A distinct exit code 3 was the alternative and is rejected
here: lefthook, every `mise` row and `scripts/validate.sh` would each have to learn that 3 is
neither green nor red, and two non-fatal answers do not need two numbers.

Two success-free answers rather than one, because a caller has to be able to tell "nothing is
wrong" from "I could not see". Failed cluster reads, malformed JSON, missing binaries, and broken
git-index derivations raise `AuditError` rather than calling `sys.exit(2)` deep in library code;
the single CLI boundary `run_cli(program, fn)` translates `AuditError` into `<program>: <reason>`
on stderr and exit status 2. Callers needing a non-fatal per-detail read (like `ns-audit` counting
inside an already-flagged namespace) use `try_kubectl_json(...)`, which catches `AuditError` cleanly
without trapping `SystemExit` or hijacking `stderr`.

`program` is passed explicitly (`run_cli`, `ok_line`, `report`, `emit`) rather than read from
process-global `sys.argv[0]`, so in-process callers and tests do not mutate interpreter state to
assert prefixes.

THE REPORT IS A VALUE (#450, 2026-12-02). Until this cut the contract above was stated once and
then re-implemented seven times: every member's `main()` read, refused an empty read, judged,
printed diagnostics to stderr, and then either one OK line on stdout and `0` or a summary, detail
block and remediation prose and `1`. The empty-read guard existed in six phrasings (twice in one
file), and the judges returned six different tuple shapes. The report is now an `Outcome` — a
frozen record plus three constructors — and `emit` prints it and answers the exit code. A member
keeps its own reads and its own sentences; what it no longer owns is the sequence:

    main()   derive + read (the IMPURE step: only main touches the environment)
    judge()  -> Assessment | Refusal   (pure, total: never raises, never prints)
    render() -> Outcome                (pure: the member's sentences)
    emit()   -> 0 | 1 | 2              (the family's exit code and streams)

WHY THE JUDGE RETURNS A `Refusal` INSTEAD OF RAISING. "Could not look" has two sources, and they
are not the same question: the environment (kubectl, talosctl, git, sops) is not reachable, which
stays an `AuditError` raised at the read and translated once by `run_cli`; and the input was
reached but cannot support a clean answer (an empty read, a blank derivation), which is a fact
about the data and is therefore a VALUE the judge returns. The judge is total so it can be a pure
function of what was read, and `refuse_empty`/`refuse_blank_derivation` are the two sentences the
family says about the second kind — the member supplies only its subject. A member whose empty
read means something else (`va`: attachments with no volumes are every attachment dangling) simply
returns an Assessment with findings, which is the answer the family's contract explicitly leaves to
the member.

THE GRAMMAR, and the order it is printed in. `Outcome` fields are slots in one fixed order; a
member uses the slots its presentation needs and leaves the rest empty:

    notes     raw stderr lines, printed first      (pv/pvc “kept by decision”, “unclaimed but declared”)
    warnings  `<program>: ` lines                  (spegel's unreadable nodes, rns's no-kind objects)
    findings  `<program>: ` lines                  (rns's per-object findings — its trailing summary
                                                    is the count sentence, so findings precede it)
    summary   one `<program>: ` line               (the “N …:” header above a detail block)
    details   raw stderr lines                     (the indented per-object blocks)
    epilogue  raw stderr lines, printed last       (the remediation prose)

`notes`, `details` and `epilogue` are RAW because that is what they are: continuation lines of a
block, indented by the member. `warnings`, `findings` and `summary` are the family's own lines, so
the family spells the `<program>: ` prefix. `clean` is the ONE stdout line; nothing else may reach
stdout, which is what makes `mise run <audit> > /dev/null` show the report.

An `Outcome` cannot hold an illegal combination: `Outcome.clean` accepts only its line and notes, a
non-clean outcome must say something, and `__post_init__` refuses the rest even if a caller builds
the dataclass by hand. A clean outcome is the only one with a stdout line, so "a finding must not
leak onto stdout" and "an empty read is never OK" are properties of the type rather than
conventions the suite has to police.

Note on dependencies: PyYAML is imported lazily inside the YAML helpers (`load_yaml_docs`,
`tracked_yaml_docs`) rather than at module import time. Until #537 that was a necessity — four
members (`pvc-audit`, `va-audit`, `image-audit`, `spegel-verify`) declared an EMPTY PEP 723
dependency list and could not pay for the parser — and now it is the family's import floor by
convention: `scripts/tests/test_audit_common.py` pins that this module's own imports are stdlib
only, so importing it never drags a parser in. `reporead` —
the git reader `tracked_yaml_docs` walks the index with — is stdlib-only, so IT is imported at
the top: until 2026-12-05 the reader lived in `scripts/lintrepo.py`, whose own `import yaml`
would have broken those members, which is why this module reached into it from INSIDE a function
and translated the lint's `CannotRun` into `AuditError` there. The reader now has no yaml to
leak and `RepoReadError` is nobody's dialect, so the translation below is a sentence rather than
a workaround.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
import json
import os
import subprocess
import sys
from typing import Any

import reporead


class AuditError(Exception):
    """Raised when an audit cannot complete a trusted read — translated to exit 2 at the CLI."""


def ok_line(text: str, *, program: str) -> None:
    """The one line an audit puts on stdout, prefixed with its explicit `program` name."""
    print(f"{program}: {text}")


def report(text: str, *, program: str) -> None:
    """A finding or diagnostic line on stderr, prefixed with its explicit `program` name."""
    print(f"{program}: {text}", file=sys.stderr)


def run_cli(program: str, fn: Callable[[], int]) -> int:
    """Run an audit CLI function, translating `AuditError` into an exit-2 report on stderr."""
    try:
        return fn()
    except AuditError as err:
        report(str(err), program=program)
        return 2


# ---------------------------------------------------------------- the report
class Status(Enum):
    """Which of the four contract answers an `Outcome` is — and therefore its exit code."""

    CLEAN = "clean"  # 0
    FOUND = "found"  # 1
    COULD_NOT_LOOK = "could-not-look"  # 2
    SKIPPED = "skipped"  # 0 — not asked here; stderr, so it cannot read as a pass


@dataclass(frozen=True)
class Outcome:
    """One audit's answer, in the grammar the family prints.

    Built through the three constructors rather than by hand: each accepts only the slots its
    status can carry, so "a clean outcome with detail lines" and "a finding with a stdout line"
    are not constructible. `__post_init__` re-checks, because a frozen dataclass still accepts an
    explicit field list and a rule that only lives in the constructors is a rule a caller can
    bypass.

    The print order is fixed, stated once here: notes, warnings, findings, summary, details,
    epilogue, then (for a CLEAN outcome only) the stdout line.
    """

    status: Status
    ok_line: str | None = None
    notes: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    findings: tuple[str, ...] = ()
    summary: str | None = None
    details: tuple[str, ...] = ()
    epilogue: str | None = None

    def __post_init__(self) -> None:
        if self.status is Status.CLEAN:
            if self.ok_line is None:
                raise ValueError("a clean outcome needs its OK line")
            if self.findings or self.summary is not None or self.details or self.epilogue is not None:
                raise ValueError("a clean outcome carries only its stdout line and diagnostic lines")
            return
        if self.status is Status.SKIPPED:
            # A skip says one thing — why it could not be asked — and has no finding to show. The
            # slots that make a non-clean answer are refused for the same reason CLEAN refuses
            # them: a shape that says two things at once reads as the wrong one of them.
            if self.summary is None:
                raise ValueError("a skipped outcome needs its reason")
            if self.ok_line is not None:
                raise ValueError("only a clean outcome has a stdout line")
            if self.warnings or self.findings or self.details or self.epilogue is not None:
                raise ValueError("a skipped outcome carries only its reason and diagnostic lines")
            return
        if self.ok_line is not None:
            raise ValueError("only a clean outcome has a stdout line")
        if not (self.warnings or self.findings or self.summary or self.details or self.epilogue):
            raise ValueError(f"a {self.status.value} outcome has to say something")

    @classmethod
    def clean(cls, line: str, *, notes: Sequence[str] = (), warnings: Sequence[str] = ()) -> Outcome:
        """The one-line answer: `line` on stdout, diagnostics (if any) on stderr, exit 0.

        `warnings` is a family line and therefore prefixed; `notes` is a raw continuation line.
        A clean run may carry either — what it may not carry is a finding, a summary, details or
        an epilogue, because those are the shapes that make a non-clean answer.
        """
        return cls(Status.CLEAN, ok_line=line, notes=tuple(notes), warnings=tuple(warnings))

    @classmethod
    def skip(cls, why: str, *, notes: Sequence[str] = ()) -> "Outcome":
        """The check could not be asked here: one stderr line, exit 0, and not a pass.

        `why` is the member's own reason (no age key, no upstream clone); the family supplies the
        `SKIP (…)` word and the stream, because those are what make a skip unreadable as an OK
        line. `notes` is for the diagnostic lines a skip may still carry, in the same raw form
        `clean()` takes.
        """
        return cls(Status.SKIPPED, summary=f"SKIP ({why})", notes=tuple(notes))

    @classmethod
    def found(
        cls,
        *,
        notes: Sequence[str] = (),
        warnings: Sequence[str] = (),
        findings: Sequence[str] = (),
        summary: str | None = None,
        details: Sequence[str] = (),
        epilogue: str | None = None,
    ) -> Outcome:
        """A violation: stderr only, exit 1."""
        return cls(
            Status.FOUND,
            notes=tuple(notes),
            warnings=tuple(warnings),
            findings=tuple(findings),
            summary=summary,
            details=tuple(details),
            epilogue=epilogue,
        )

    @classmethod
    def could_not_look(
        cls,
        reason: str | None = None,
        *,
        notes: Sequence[str] = (),
        warnings: Sequence[str] = (),
        findings: Sequence[str] = (),
        details: Sequence[str] = (),
        epilogue: str | None = None,
    ) -> Outcome:
        """Could not see enough to answer: stderr only, exit 2. `reason` is the summary line."""
        return cls(
            Status.COULD_NOT_LOOK,
            notes=tuple(notes),
            warnings=tuple(warnings),
            findings=tuple(findings),
            summary=reason,
            details=tuple(details),
            epilogue=epilogue,
        )

    @classmethod
    def from_refusal(cls, refusal: "Refusal") -> Outcome:
        """Project a judge's `Refusal` into the report — the family's half of the seam."""
        return cls.could_not_look(
            refusal.reason,
            warnings=refusal.warnings,
            findings=refusal.findings,
            details=refusal.details,
            epilogue=refusal.epilogue,
        )


@dataclass(frozen=True)
class Refusal:
    """A judge's "I reached the input and cannot report clean" — data, not an exception.

    `reason` is the one summary line; `warnings`, `findings`, `details` and `epilogue` are the
    same slots `Outcome` has, for the one member whose refusal still has findings to show
    (`spegel-verify`: an unreadable node is a hole in the answer, and the nodes that WERE read
    still get reported). At least one slot must say something, or the refusal would print nothing.
    """

    reason: str | None = None
    warnings: tuple[str, ...] = ()
    findings: tuple[str, ...] = ()
    details: tuple[str, ...] = ()
    epilogue: str | None = None

    def __post_init__(self) -> None:
        if not (self.reason or self.warnings or self.findings or self.details or self.epilogue):
            raise ValueError("a refusal has to say what it could not see")


def refuse_empty(subject: str) -> Refusal:
    """An empty read is never clean — the family's sentence, with the member's subject.

    Not the only legal answer to an empty read (`va-audit` reads it as findings), so this is a
    constructor a judge MAY return, never an invariant the family enforces.
    """
    return Refusal(reason=f"the cluster returned no {subject} — refusing to report a clean audit")


def refuse_blank_derivation(subject: str) -> Refusal:
    """A derivation that produced nothing is a bug in the audit, not a fact about the cluster."""
    return Refusal(reason=f"no {subject} were derived — this script is broken, not the cluster")


_CODES = {Status.CLEAN: 0, Status.FOUND: 1, Status.COULD_NOT_LOOK: 2, Status.SKIPPED: 0}


def emit(program: str, outcome: Outcome) -> int:
    """Print one `Outcome` in the family's order and return its exit code.

    The only writer of a member's report: a member that prints its own lines is a member that can
    disagree with the contract, which is what #450 removed. Streams are split by slot, never by
    caller: stdout holds exactly the one clean line, stderr everything else.
    """
    for line in outcome.notes:
        print(line, file=sys.stderr)
    for line in outcome.warnings:
        report(line, program=program)
    for line in outcome.findings:
        report(line, program=program)
    if outcome.summary is not None:
        report(outcome.summary, program=program)
    for line in outcome.details:
        print(line, file=sys.stderr)
    if outcome.epilogue is not None:
        print(outcome.epilogue, file=sys.stderr)
    if outcome.ok_line is not None:
        ok_line(outcome.ok_line, program=program)
    return _CODES[outcome.status]


def kubectl_json(*args: str) -> dict[str, Any]:
    """`kubectl ... -o json`, or raise `AuditError`. Never returns a partial parse."""
    try:
        out = subprocess.run(
            ["kubectl", *args, "-o", "json"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as err:
        raise AuditError("kubectl not found in PATH") from err
    if out.returncode != 0:
        first = out.stderr.strip().splitlines()[0] if out.stderr.strip() else "no stderr"
        raise AuditError(f"kubectl {' '.join(args)} failed: {first}")
    try:
        return json.loads(out.stdout)
    except json.JSONDecodeError as err:
        raise AuditError(f"kubectl {' '.join(args)} returned unparseable JSON: {err}") from err


def try_kubectl_json(*args: str) -> tuple[dict[str, Any] | None, str | None]:
    """`(document, None)` on success, or `(None, reason)` on a non-fatal read failure."""
    try:
        return kubectl_json(*args), None
    except AuditError as err:
        return None, str(err)


def _require_yaml(program_hint: str = "audit"):
    """Import PyYAML lazily — the family's import floor, see this module's header."""
    try:
        import yaml
    except ImportError as err:  # pragma: no cover - depends on interpreter environment
        raise AuditError(
            f"pyyaml is not available — run this the way its row does, 'mise run {program_hint}', "
            f"so the project environment (pyproject.toml + uv.lock) is what answers"
        ) from err
    return yaml


def load_yaml_docs(path: str, *, skip_unreadable: bool = False, program_hint: str = "audit") -> list[Any]:
    """Load non-empty YAML documents from `path`.

    When `skip_unreadable` is True, OSError or YAML syntax errors return `[]` (used when scanning
    general repo manifests whose syntax belongs to lint rather than the audit). Otherwise raises
    `AuditError`. A multi-document load, so manifests never drop silently, and empty documents
    are filtered here (unlike `lintrepo._loads`, where a `None` first document IS a finding).
    """
    yaml = _require_yaml(program_hint)
    # Imported HERE, after `_require_yaml` has answered "is PyYAML there?" in this module's own
    # words: `yamlio` imports PyYAML the moment it is imported, so a top-level import would put
    # the parser in every member's import path. `scripts/tests/test_audit_common.py` asserts the
    # top-level import set (this module's own imports are stdlib only).
    import yamlio

    try:
        with open(path, encoding="utf-8") as fh:
            return [doc for doc in yamlio.load_all(fh) if doc is not None]
    except (OSError, yaml.YAMLError) as err:
        if skip_unreadable:
            return []
        raise AuditError(err) from err


def tracked_yaml_docs(
    root: str,
    roots: Sequence[str],
    *,
    program_hint: str = "audit",
) -> list[tuple[str, list[Any]]]:
    """Read `(repo_rel_path, docs)` for every tracked `*.y*ml` file under `roots`.

    Walks `reporead.tracked_yaml`, the same git index `scripts/lint.py` reads, so the audits and
    the lint cannot disagree about which files exist. Raises `AuditError` if `root` is not a git
    checkout (or PyYAML is missing); skips individual unparseable manifests because broken YAML
    is the lint's gate failure, not an audit verdict.
    """
    try:
        rels = reporead.tracked_yaml(root, tuple(roots))
    except reporead.RepoReadError as err:
        raise AuditError(f"not a git checkout, or git could not list it: {err.err}") from err
    return [
        (rel, load_yaml_docs(os.path.join(root, rel), skip_unreadable=True, program_hint=program_hint))
        for rel in rels
    ]


def pv_backing(pv: dict[str, Any] | None) -> str:
    """Where a PersistentVolume's data lives, for a reader who has to inspect or delete it."""
    if not pv:
        return "-"
    spec = pv.get("spec") or {}
    attrs = (spec.get("csi") or {}).get("volumeAttributes") or {}
    if attrs.get("nfsPath"):
        return f"{attrs.get('nfsServer')}:{attrs.get('nfsPath')}"
    nfs = spec.get("nfs") or {}
    if nfs:
        return f"{nfs.get('server')}:{nfs.get('path')}"
    return (spec.get("csi") or {}).get("volumeHandle") or "-"
