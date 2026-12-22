"""The audit family's ANSWER, as a value: exit codes, the printed grammar, and the one raised refusal.

Not a script — imported by the audits beside it (CONTEXT.md "Outcome" names the nine members) and,
for the exit-2 half only, by `lookups` and `verify-images`. `render-namespace-check` was the eighth
member until #477 folded it into the render pass, where the evidence it judges is produced.

WHAT IS *NOT* HERE. The environment a member asks — the cluster, a node, the metrics store, the
appliance — is `sources.py`, and the repository's tracked manifests are `manifests.py`. This module
holds the answer and nothing about the question: it never spawns a process, never opens a file, and
imports nothing of ours, which is what lets it be the one thing every member, every suite and two
non-members can depend on without paying for anything.

THE CONTRACT, which every member answers in:

    0   clean — nothing to report
    1   found something — a finding, printed on stderr
    2   could not look — missing tool, unreachable cluster, unreadable response

A FOURTH ANSWER, `Skipped`, shares CLEAN's exit code and nothing else: the check could not be
ASKED here — no age key on this machine, no `uklans/cache-domains` clone in a fresh checkout —
which is neither a pass nor a refusal. It prints one `<program>: SKIP (…)` line on STDERR, so it
can never be mistaken for the OK line by a caller reading stdout alone, and it exits 0 because a
gate that legitimately cannot look must not go red. That is the whole reason it is a constructor
of its own rather than `clean()` with a prefix: one member printed its skip to stdout and
`lancache-zones` exited 1 for an unreadable input — the code real drift uses — which
are the two states this answer removes. A distinct exit code 3 was the alternative and is rejected
here: lefthook, every `mise` row and `scripts/validate.sh` would each have to learn that 3 is
neither green nor red, and two non-fatal answers do not need two numbers.

Two success-free answers rather than one, because a caller has to be able to tell "nothing is
wrong" from "I could not see". Failed cluster reads, malformed JSON, missing binaries, and broken
git-index derivations raise `CouldNotLook` rather than calling `sys.exit(2)` deep in library code;
the single CLI boundary `run_cli(program, fn)` translates `CouldNotLook` into `<program>: <reason>`
on stderr and exit status 2. A caller that needs a non-fatal per-detail answer (`ns-audit`
counting inside an already-flagged namespace) catches it AT ITS ONE CALL SITE and finishes the
judgement — the port offers no tolerant twin, because tolerance is a decision a judge makes about
its own subject rather than a shape the interface advertises.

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
stays an `CouldNotLook` raised at the read and translated once by `run_cli`; and the input was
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

Note on dependencies: stdlib only, and `tests/test_outcome.py` pins it — no YAML, no `yamlio`, no
`reporead`, no `subprocess`. Until #537 that floor was a necessity (four members declared an EMPTY
PEP 723 dependency list and could not pay for a parser) and it is kept deliberately now: a member
that only reads a cluster should not load a YAML parser to learn an exit code. The parser lives
where the reads do (`manifests.py`, lazily), and the processes live in `sources.py`.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
import sys


class CouldNotLook(Exception):
    """Raised when an audit cannot complete a trusted read — translated to exit 2 at the CLI."""


def ok_line(text: str, *, program: str) -> None:
    """The one line an audit puts on stdout, prefixed with its explicit `program` name."""
    print(f"{program}: {text}")


def report(text: str, *, program: str) -> None:
    """A finding or diagnostic line on stderr, prefixed with its explicit `program` name."""
    print(f"{program}: {text}", file=sys.stderr)


def run_cli(program: str, fn: Callable[[], int]) -> int:
    """Run an audit CLI function, translating `CouldNotLook` into an exit-2 report on stderr."""
    try:
        return fn()
    except CouldNotLook as err:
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
