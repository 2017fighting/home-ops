"""The Gate Class Table's contract (scripts/gateclass.py) and Host Class index (scripts/hostclass.py).

TWO SEAMS, one file, because they are one claim. `gateclass.ROWS` / `NAMES` / `row()` /
`is_class()` is the vocabulary; `hostclass.HostClasses` (#441) is which class a HOSTNAME got,
from the row that owns its route. A case here names a ROW of the table, a HOSTNAME with its
rows and routes, or a REAL FILE — never a check's wording — so a failure lands in the module
that broke rather than in check 4c's sentences. The table is DATA (no import, no repository
read, no sentence), which is what lets its own correctness be a test instead of a finding, and
the derivation over it is plain data in / plain answers out for the same reason.

The Casdoor Site reader (`GateModel`, `read_init_data`) now lives inside
`scripts/gatemodel.py` alongside the Gate/Ext Auth judgements that consume it, and its contract
tests live in `scripts/tests/test_gatemodel.py`; `RealFilesTest` below still reads the real
`apps/casdoor/init-data-configmap.yaml` through `gatemodel.read_init_data_configmap` as the
anti-vacuous control against `gateclass.ROWS`.

Usage: uv run scripts/tests/test_gateclass.py   (a stage of validate:checks)
"""

from __future__ import annotations

import pathlib
import sys
import unittest

SCRIPTS = pathlib.Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

import gateclass  # noqa: E402
import gatemodel  # noqa: E402
from harness import module_imports, module_symbols, non_docstring_strings  # noqa: E402
import hostclass  # noqa: E402
import yamlio  # noqa: E402


class InterfaceTest(unittest.TestCase):
    """The table's own reach: what it may import, and what it must never do."""

    PATH = SCRIPTS / "gateclass.py"

    def test_imports_nothing_but_the_standard_library(self):
        """The vocabulary cannot read a file, a row or a model — that is the whole point."""
        self.assertEqual(module_imports(self.PATH) - {"__future__", "dataclasses", "enum"}, set())

    def test_holds_no_finding_and_no_repository_reader(self):
        names = module_symbols(self.PATH)
        for forbidden in (
            "Finding",
            "Snapshot",
            "CannotRun",
            "lintrepo",
            "checks",
            "cfmodel",
            "autheliamodel",
            "gatemodel",
        ):
            self.assertNotIn(forbidden, names)

    def test_no_code_string_names_a_repository_path(self):
        """A path in a docstring is history; a path in a VALUE would be a dependency."""
        for value in non_docstring_strings(self.PATH):
            self.assertNotIn("apps/", value)
            self.assertNotIn("terraform/", value)


class RowTest(unittest.TestCase):
    """The four rows, two verdicts each — the table itself, as literals."""

    def test_the_four_classes_are_the_four_names(self):
        self.assertEqual(gateclass.NAMES, ("gated", "sso", "native", "machine"))

    def test_one_row_per_class_and_no_others(self):
        self.assertEqual(tuple(row.name for row in gateclass.ROWS), gateclass.NAMES)
        self.assertEqual(len(gateclass.ROWS), len(gateclass.NAMES))

    def test_the_table(self):
        """Every cell, pinned: this is the relation nothing in the repo used to state."""
        want = {
            #           ext-auth             public
            "gated": (gateclass.ExtAuth.NONE, gateclass.Public.NONE),
            "sso": (gateclass.ExtAuth.BYPASS, gateclass.Public.NONE),
            "native": (gateclass.ExtAuth.BYPASS, gateclass.Public.OPT_IN),
            "machine": (gateclass.ExtAuth.BYPASS, gateclass.Public.OPT_IN),
        }
        got = {row.name: (row.ext_auth, row.public) for row in gateclass.ROWS}
        self.assertEqual(got, want)

    def test_the_public_column_is_the_public_field(self):
        """ADR-0051: `public: true` is legal on `native`/`machine` and on nothing else."""
        self.assertEqual({value.value for value in gateclass.Public}, {"none", "public?"})
        self.assertEqual(
            {row.name for row in gateclass.ROWS if row.public is gateclass.Public.OPT_IN},
            {"native", "machine"},
        )
        self.assertEqual(
            {row.name for row in gateclass.ROWS if row.public is gateclass.Public.NONE},
            {"gated", "sso"},
        )

    def test_gated_and_sso_differ_only_in_ext_auth(self):
        """The distinction neither file could express: one verdict apart, and nothing else."""
        gated = gateclass.row("gated")
        sso = gateclass.row("sso")
        assert gated is not None and sso is not None
        self.assertIsNot(gated.ext_auth, sso.ext_auth)
        self.assertIs(gated.public, sso.public)

    def test_native_and_machine_are_mechanically_identical(self):
        """They are separate rows because a human differs — CONTEXT.md says so, and the
        table must not quietly merge them into one value.
        """
        native = gateclass.row("native")
        machine = gateclass.row("machine")
        assert native is not None and machine is not None
        self.assertNotEqual(native.name, machine.name)
        self.assertEqual(
            (native.ext_auth, native.public),
            (machine.ext_auth, machine.public),
        )

    def test_the_ext_auth_column_is_the_one_bypass_rule(self):
        """One bypass rule in `access_control` covers three classes and not the fourth."""
        bypass = {row.name for row in gateclass.ROWS if row.ext_auth is gateclass.ExtAuth.BYPASS}
        self.assertEqual(bypass, {"sso", "native", "machine"})


class MembershipTest(unittest.TestCase):
    """`is_class()` is the membership test check 1b validates a row with."""

    def test_every_name_is_a_class(self):
        for name in gateclass.NAMES:
            self.assertTrue(gateclass.is_class(name))

    def test_anything_else_is_not(self):
        for value in ("", "Gated", "native ", "profile", None, 0, True, ["gated"], {"gated"}):
            self.assertFalse(gateclass.is_class(value), value)

    def test_a_row_is_looked_up_by_name_and_unknown_names_answer_none(self):
        self.assertIs(gateclass.row("native"), gateclass.ROWS[2])
        self.assertIsNone(gateclass.row("gated2"))


class HostClassTest(unittest.TestCase):
    """`scripts/hostclass.py`: hostname -> owner -> row -> Gate Class, as data (#441)."""

    APPS = {
        "app-gated": {"name": "app-gated", "edge": "gated"},
        "app-native": {"name": "app-native", "edge": "native", "public": True},
        "app-quiet": {"name": "app-quiet", "edge": "sso"},
        "edge": {"name": "edge"},
    }
    PIVOT = {"monitoring": {"name": "monitoring", "edge": "sso"}}
    ROUTES = {
        "app-gated": ["gated.example.com"],
        "app-native": ["native.example.com", "native-alt.example.com"],
        "app-quiet": ["quiet.example.com"],
        "monitoring": ["grafana.example.com"],
    }

    def gate(self, apps=None, pivot=None, routes=None) -> hostclass.HostClasses:
        return hostclass.HostClasses(
            self.APPS if apps is None else apps,
            self.PIVOT if pivot is None else pivot,
            self.ROUTES if routes is None else routes,
        )

    def test_a_routed_hostname_carries_its_owner_row_and_class(self):
        gate = self.gate()
        answer = gate.class_of("native.example.com")
        self.assertIsNotNone(answer)
        self.assertEqual(answer.host, "native.example.com")
        self.assertEqual(answer.owner, "app-native")
        self.assertIs(answer.origin, hostclass.Registry.APP)
        self.assertIs(answer.row, self.APPS["app-native"])
        self.assertIs(answer.klass, gateclass.row("native"))

        pivot_answer = gate.class_of("grafana.example.com")
        self.assertIsNotNone(pivot_answer)
        self.assertIs(pivot_answer.origin, hostclass.Registry.PIVOT)
        self.assertIs(gate.row_of("monitoring", origin=hostclass.Registry.PIVOT), self.PIVOT["monitoring"])
        self.assertIsNone(gate.row_of("monitoring", origin=hostclass.Registry.APP))

    def test_a_hostname_no_route_serves_has_no_answer(self):
        """None here is "nothing to classify", not "a row failed to classify"."""
        self.assertIsNone(self.gate().class_of("nowhere.example.com"))

    def test_a_row_with_no_edge_keeps_its_row_and_reports_no_class(self):
        routes = {**self.ROUTES, "edge": ["edge.example.com"]}
        pivot = {**self.PIVOT, "flux-webhook": {"name": "flux-webhook"}}
        routes_with_pivot = {**routes, "flux-webhook": ["flux.example.com"]}
        gate = self.gate(pivot=pivot, routes=routes_with_pivot)
        answer = gate.class_of("edge.example.com")
        self.assertIsNotNone(answer)
        self.assertEqual(answer.owner, "edge")
        self.assertIs(answer.origin, hostclass.Registry.APP)
        self.assertIs(answer.row, self.APPS["edge"])
        self.assertIsNone(answer.klass)
        self.assertEqual(gate.unclassed_routes(hostclass.Registry.APP), [("edge", frozenset({"edge.example.com"}))])
        self.assertEqual(gate.unclassed_routes(hostclass.Registry.PIVOT), [("flux-webhook", frozenset({"flux.example.com"}))])

    def test_an_owner_with_no_row_answers_a_classified_carrying_no_row(self):
        """A route file with no registration: check 1's subject, and this module says so."""
        routes = {**self.ROUTES, "ghost": ["ghost.example.com"]}
        answer = self.gate(routes=routes).class_of("ghost.example.com")
        self.assertIsNotNone(answer)
        self.assertEqual(answer.owner, "ghost")
        self.assertIsNone(answer.origin)
        self.assertIsNone(answer.row)
        self.assertIsNone(answer.klass)

    def test_a_name_both_registries_register_is_classified_by_the_app_row(self):
        """The precedence `all_rows` states, pinned where the derivation now lives."""
        pivot = {**self.PIVOT, "app-gated": {"name": "app-gated", "edge": "native"}}
        answer = self.gate(pivot=pivot).class_of("gated.example.com")
        self.assertEqual(answer.klass, gateclass.row("gated"), "the App Registry row must win")

    def test_hosts_is_every_routed_name_and_hosts_of_is_one_rows(self):
        gate = self.gate()
        self.assertEqual(
            gate.hosts(),
            frozenset(
                {
                    "gated.example.com",
                    "native.example.com",
                    "native-alt.example.com",
                    "quiet.example.com",
                    "grafana.example.com",
                }
            ),
        )
        self.assertEqual(gate.hosts_of("app-native"), frozenset({"native.example.com", "native-alt.example.com"}))
        self.assertEqual(gate.hosts_of("nothing-registers-this"), frozenset())
        self.assertEqual(gate.owner_of("grafana.example.com"), "monitoring")
        self.assertIsNone(gate.owner_of("nowhere.example.com"))

    def test_public_hosts_reads_only_published_route_owners(self):
        pivot = {
            **self.PIVOT,
            "flux-webhook": {"name": "flux-webhook", "edge": "machine", "public": True},
            "unrouted": {"name": "unrouted", "edge": "native", "public": True},
        }
        routes = {**self.ROUTES, "flux-webhook": ["flux.example.com"]}
        gate = self.gate(pivot=pivot, routes=routes)
        self.assertEqual(
            gate.public_hosts(),
            frozenset({"native.example.com", "native-alt.example.com", "flux.example.com"}),
        )


class RealFilesTest(unittest.TestCase):
    """Anti-vacuous controls pinning `gateclass.ROWS` against the real repository files."""

    def read_registry(self, rel: str) -> dict[str, dict]:
        """One ResourceSet's rows, keyed by name — what `hostclass` takes as plain data."""
        doc = yamlio.load((REPO / rel).read_text(encoding="utf-8"))
        return {
            row["name"]: row
            for row in (doc.get("spec") or {}).get("inputs") or ()
            if isinstance(row, dict) and isinstance(row.get("name"), str)
        }

    def registry_rows(self) -> dict[str, dict]:
        """Both ResourceSets' rows, keyed by name."""
        return {
            **self.read_registry("clusters/home/infra-pivot.yaml"),
            **self.read_registry("clusters/home/app-registry.yaml"),
        }

    def route_hosts(self) -> dict[str, set[str]]:
        """Route hostnames on disk, keyed by owner directory."""
        hosts: dict[str, set[str]] = {}
        for root in ("apps", "infrastructure"):
            for path in sorted((REPO / root).glob("*/httproute.yaml")):
                doc = yamlio.load(path.read_text(encoding="utf-8"))
                hosts.setdefault(path.parent.name, set()).update(
                    (doc.get("spec") or {}).get("hostnames") or []
                )
        return hosts

    def gate(self) -> hostclass.HostClasses:
        """Both registries' rows + every route hostname on disk, as `HostClasses`."""
        return hostclass.HostClasses(
            self.read_registry("clusters/home/app-registry.yaml"),
            self.read_registry("clusters/home/infra-pivot.yaml"),
            self.route_hosts(),
        )

    def hosts_by_class(self) -> dict[str, set[str]]:
        """Every route hostname on disk, grouped via `HostClasses` by Gate Class."""
        gate = self.gate()
        out: dict[str, set[str]] = {}
        for host in gate.hosts():
            classified = gate.class_of(host)
            if classified is not None and classified.klass is not None:
                out.setdefault(classified.klass.name, set()).add(host)
        return out

    def hosts_table(self) -> dict[str, dict]:
        """The OPA policy table (ADR-0085): {host: {"class", "paths"}} from the real file."""
        doc = yamlio.load((REPO / "apps/opa/configmap.yaml").read_text(encoding="utf-8"))
        rows, msgs = gatemodel.read_opa_hosts(doc)
        self.assertEqual(msgs, [], "the real policy table must read clean")
        assert rows is not None
        return rows

    def test_a_public_row_is_legal_and_exercised(self):
        """The `public` field against the real rows: at least one, and its class may publish."""
        rows = self.registry_rows()
        published = {name: row for name, row in rows.items() if row.get("public") is True}
        self.assertTrue(published, "no real row is published — the control is vacuous")
        may = {row.name for row in gateclass.ROWS if row.public is gateclass.Public.OPT_IN}
        for name, row in published.items():
            self.assertIn(row.get("edge"), may, name)
        # Four since ADR-0062 and ADR-0063: agent-swarm's GitHub webhook is the second
        # `machine` name beside flux-webhook, and the two certificate-gated names come back as
        # `public: true` rows. (The fifth was ntfy, the `native` one, and it is retired —
        # ADR-0074.) The list stays pinned so a silent publication is a red test rather than a
        # plan diff nobody reads.
        self.assertEqual(
            sorted(published),
            ["agent-swarm-webhook", "flux-webhook", "immich", "vaultwarden"],
        )

    def test_the_ext_auth_column_is_what_the_real_policy_table_says(self):
        """Assert `gateclass.ROWS` matches the real `hosts.json` per Gate Class.

        A `gated` row that declares `machinePaths` (ADR-0061, CONTEXT.md "Machine Hop") is the
        one case the two columns do not settle alone: its hostname is exempt on the declared
        paths and gated everywhere else, which the table states as `paths`.
        """
        table = self.hosts_table()
        gate = self.gate()
        seen: set[str] = set()
        for name, row in self.registry_rows().items():
            klass = gateclass.row(row.get("edge"))
            if klass is None:
                continue
            served = gate.hosts_of(name)
            if not served:
                continue
            seen.add(klass.name)
            hops = tuple(row.get("machinePaths") or ())
            for host in sorted(served):
                entry = table.get(host)
                self.assertIsNotNone(entry, (klass.name, host))
                expected = "gated" if klass.ext_auth is gateclass.ExtAuth.NONE else "bypass"
                self.assertEqual(entry["class"], expected, (klass.name, host, entry))
                if klass.ext_auth is gateclass.ExtAuth.NONE:
                    self.assertEqual(tuple(entry["paths"]), hops, (klass.name, host, entry))
                    self.assertEqual(tuple(entry["groups"]), tuple(row.get("gateGroups") or ()), (klass.name, host))
        for row in gateclass.ROWS:
            self.assertIn(row.name, seen, f"no real route hostname for class {row.name} — the control is vacuous")

    def test_the_real_admission_is_the_operator_group_not_every_account(self):
        """ADR-0085 D6 as amended by ADR-0091 D5, against the REAL rows: the four gated names admit
        `auth_admins`, and nobody else.

        Pinned, because all three failure directions are quiet. The first is the hole the rule
        closed — `gateGroups` dropped, leaving the Rego asking only for a signed token, so a
        self-registered account in no group walks into every gated name. The second is any other
        group: Authelia ended in `subject: user:zhao` and Casdoor's `gate` permission was
        `users: [people/zhao]`, so the old admission was ONE person, and `group:friends` was a
        template that was never instantiated — putting a wider group here opens four of the
        operator's private services (a download client, a manga library, an audio library, file
        sync) to everyone in it. `auth_admins` is that one person in VoidAuth's vocabulary, and
        it is NOT `autoAssign` (ADR-0091 D5), which is what keeps a signup out of these names. The
        third is the list drifting off the table: check 4c compares the two, which is what this
        list is the second half of.
        """
        rows = self.registry_rows()
        gated = {
            name: row.get("gateGroups")
            for name, row in rows.items()
            if (gateclass.row(row.get("edge")) is not None
                and gateclass.row(row.get("edge")).ext_auth is gateclass.ExtAuth.NONE)
        }
        self.assertEqual(sorted(gated), ["lanraragi", "neokikoeru", "qbittorrent", "syncthing"])
        for name, groups in gated.items():
            self.assertEqual(groups, ["auth_admins"], f"{name} admits {groups!r}")

        table = self.hosts_table()
        for host, entry in table.items():
            if entry["class"] == "gated":
                self.assertEqual(tuple(entry["groups"]), ("auth_admins",), host)

    def test_every_class_the_real_rows_use_is_a_row_of_the_table(self):
        """Every class in the registries is in `gateclass.NAMES` and every row is exercised."""
        used = {
            row.get("edge")
            for row in self.registry_rows().values()
            if row.get("edge") is not None
        }
        self.assertTrue(used, "no row declares a Gate Class — the control is vacuous")
        self.assertEqual(sorted(str(c) for c in used - set(gateclass.NAMES)), [])
        self.assertEqual(sorted(set(gateclass.NAMES) - used), [], "a table row nothing uses")


if __name__ == "__main__":
    unittest.main(verbosity=2)
