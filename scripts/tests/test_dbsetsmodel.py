"""The DB Sets Model's contract (`scripts/dbsetsmodel.py`): pure inputs in, diagnostics out.

SEAM — `dbsetsmodel.diagnose(pg_files=…, role_files=…, deps=…, cluster_doc=…, cluster_path=…)`.
Exercises the three legs check 3 compares — the pg-* file set, the role-Secret file set, the
registered rows' deps, and the Cluster's managed roles — without `FixtureTree` or `Snapshot`.
A case states file NAMES and a document, which is the whole input.

The REAL `cluster.yaml` is the anti-vacuous control: a suite that only ever fed the model
its own fixtures would stay green if the repository's role list stopped agreeing with its
pg-* files, which is the one thing this model exists to notice.

Usage: uv run scripts/tests/test_dbsetsmodel.py   (a stage of validate:checks)
"""

from __future__ import annotations

import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPTS = HERE.parent
REPO = SCRIPTS.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import dbsetsmodel  # noqa: E402
import yamlio  # noqa: E402

CNPG_DIR = REPO / "infrastructure" / "database" / "cnpg-cluster"


def role_file(app: str) -> str:
    return f"role-password-{app}.sops.yaml"


def cluster(roles: dict[str, str]) -> dict:
    return {
        "kind": "Cluster",
        "spec": {
            "managed": {
                "roles": [
                    {"name": name, "passwordSecret": {"name": secret}}
                    for name, secret in roles.items()
                ]
            }
        },
    }


GREEN_ROLES = {
    "alpha": "alpha-role-password",
    "grafana": "grafana-role-password",
}
GREEN_DEPS = {
    "alpha": {"infra-database-cluster", "reflector"},
    "grafana": {"infra-database-cluster", "reflector"},
}


def diagnose(**overrides) -> tuple[str, ...]:
    kwargs = {
        "pg_files": ["pg-alpha.yaml", "pg-grafana.yaml"],
        "role_files": [role_file("alpha"), role_file("grafana")],
        "deps": GREEN_DEPS,
        "cluster_doc": cluster(GREEN_ROLES),
        "cluster_path": "clusters/…/cluster.yaml",
    }
    kwargs.update(overrides)
    return dbsetsmodel.diagnose(**kwargs)


class DbSetsModelTest(unittest.TestCase):
    def test_green_control(self):
        self.assertEqual(diagnose(), ())

    def test_a_non_app_database_is_not_an_app(self):
        """pg-ops.yaml (an ops database, #310) and pg-javdb.yaml (parked legacy data) need no
        role Secret, no row and no managed role."""
        self.assertEqual(
            diagnose(pg_files=["pg-alpha.yaml", "pg-grafana.yaml", "pg-ops.yaml", "pg-javdb.yaml"]),
            (),
        )
        self.assertEqual(
            dbsetsmodel.pg_apps(["pg-alpha.yaml", "pg-ops.yaml", "pg-javdb.yaml", "kustomization.yaml"]),
            {"alpha"},
        )

    def test_pg_file_without_its_role_secret(self):
        # Two sentences: the set comparison, and the Cluster role whose Secret file is gone —
        # which is exactly the cascade a reader needs (the missing file is the cause).
        msgs = diagnose(role_files=[role_file("alpha")])
        self.assertEqual(len(msgs), 2, msgs)
        self.assertIn("only-pg=['grafana']", msgs[0])
        self.assertIn("only-rp=[]", msgs[0])
        self.assertIn("but no role-password-grafana.sops.yaml exists", msgs[1])

    def test_role_secret_without_its_pg_file(self):
        (msg,) = diagnose(role_files=[role_file("alpha"), role_file("grafana"), role_file("ghost")])
        self.assertIn("only-rp=['ghost']", msg)

    def test_pg_set_against_the_registry_deps(self):
        """`pg-beta.yaml` has no row asking for it, and no role Secret either."""
        msgs = diagnose(pg_files=["pg-alpha.yaml", "pg-grafana.yaml", "pg-beta.yaml"])
        self.assertIn("pg-* set != role-password-* set: only-pg=['beta'] only-rp=[]", msgs)
        self.assertIn("pg-* set != registry DB apps: only-pg=['beta'] only-dep=[]", msgs)
        self.assertIn("pg-beta.yaml exists but registry row lacks dep infra-database-cluster", msgs)

    def test_a_registered_database_app_must_declare_its_two_deps(self):
        msgs = diagnose(
            pg_files=["pg-alpha.yaml"],
            role_files=[role_file("alpha")],
            deps={"alpha": set()},
            cluster_doc=cluster({"alpha": GREEN_ROLES["alpha"]}),
        )
        self.assertEqual(
            msgs,
            (
                "pg-* set != registry DB apps: only-pg=['alpha'] only-dep=[]",
                "pg-alpha.yaml exists but registry row lacks dep infra-database-cluster",
                "pg-alpha.yaml exists but registry row lacks dep reflector",
            ),
        )

    def test_a_naming_override_is_compared_on_the_db_side(self):
        """`hapi-hub` holds role `hapi`; the deps rule must not demand a row called `hapi`."""
        hapi_role = "hapi-role-password"
        self.assertEqual(
            diagnose(
                pg_files=["pg-hapi.yaml", "pg-grafana.yaml"],
                role_files=[role_file("hapi"), role_file("grafana")],
                deps={
                    "hapi-hub": {"infra-database-cluster", "reflector"},
                    "grafana": {"infra-database-cluster", "reflector"},
                },
                cluster_doc=cluster({"hapi": hapi_role, "grafana": GREEN_ROLES["grafana"]}),
            ),
            (),
        )

    # -- the Cluster's own shape: named once, and the rest declined -----------

    def test_a_cluster_spec_that_is_not_a_mapping_is_named_not_a_cascade(self):
        msgs = diagnose(cluster_doc={"spec": 7})
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("clusters/…/cluster.yaml: `spec` is int, not a mapping", msgs[0])
        self.assertNotIn("only-role", msgs[0])

    def test_managed_roles_that_are_not_a_list_are_named(self):
        (msg,) = diagnose(cluster_doc={"spec": {"managed": {"roles": 7}}})
        self.assertIn("`spec.managed.roles` is int, not a list", msg)

    def test_a_malformed_role_entry_is_one_sentence(self):
        msgs = diagnose(cluster_doc={"spec": {"managed": {"roles": [{"name": "alpha", "passwordSecret": "x"}]}}})
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("Cluster spec.managed.roles entry malformed", msgs[0])

    def test_duplicate_role_names(self):
        doc = {"spec": {"managed": {"roles": [
            {"name": "alpha", "passwordSecret": {"name": "alpha-role-password"}},
            {"name": "alpha", "passwordSecret": {"name": "alpha-role-password"}},
            {"name": "grafana", "passwordSecret": {"name": "grafana-role-password"}},
        ]}}}
        msgs = diagnose(cluster_doc=doc)
        self.assertIn("Cluster spec.managed.roles has duplicate role name(s): ['alpha']", msgs)

    def test_managed_roles_that_disagree_with_the_pg_set(self):
        msgs = diagnose(cluster_doc=cluster({"alpha": GREEN_ROLES["alpha"]}))
        self.assertIn("only-role=[] only-pg=['grafana']", " ".join(msgs))

    def test_a_role_pointing_at_the_wrong_secret(self):
        msgs = diagnose(
            cluster_doc=cluster({**GREEN_ROLES, "alpha": "gamma-role-password"}),
        )
        self.assertIn(
            "Cluster role 'alpha' declares passwordSecret 'gamma-role-password', "
            "expected 'alpha-role-password'",
            msgs,
        )

    def test_a_role_whose_secret_file_does_not_exist(self):
        msgs = diagnose(role_files=[role_file("grafana")], pg_files=["pg-alpha.yaml", "pg-grafana.yaml"])
        self.assertTrue(
            any("but no role-password-alpha.sops.yaml exists" in m for m in msgs),
            msgs,
        )

    # -- NON_APP_ROLES: a managed role that owns no database (ADR-0057) ----------

    def test_a_non_app_role_is_expected_in_the_cluster_and_absent_from_pg(self):
        """agent-swarm-reader is the db-query login: declared on the Cluster, no pg-<x>.yaml."""
        roles = {**GREEN_ROLES, "agent-swarm-reader": "agent-swarm-reader-role-password"}
        msgs = diagnose(
            cluster_doc=cluster(roles),
            role_files=[role_file("alpha"), role_file("grafana"), role_file("agent-swarm-reader")],
        )
        self.assertEqual(msgs, (), "a declared non-app role with its Secret file is fully green")

    def test_a_non_app_role_without_its_secret_file_is_named_once(self):
        """Same sentence as any other role, and exactly once — not a second, dedicated finding."""
        roles = {**GREEN_ROLES, "agent-swarm-reader": "agent-swarm-reader-role-password"}
        msgs = diagnose(cluster_doc=cluster(roles))
        hits = [m for m in msgs if "Cluster role 'agent-swarm-reader' declares Secret" in m and "exists to create it" in m]
        self.assertEqual(len(hits), 1, msgs)
        # and it is NOT additionally reported as "an app missing its pg file":
        self.assertFalse(any("only-pg=['agent-swarm-reader']" in m for m in msgs), msgs)

    def test_the_non_app_exception_is_permissive_not_required(self):
        """A Cluster that declares no non-app role stays green (fixtures, other trees)."""
        self.assertEqual(diagnose(), ())

    def test_an_unknown_extra_role_is_still_a_violation(self):
        """The exception is a named list, not a wildcard: an undeclared role still fails."""
        msgs = diagnose(
            cluster_doc=cluster({**GREEN_ROLES, "mystery": "mystery-role-password"}),
            role_files=[role_file("alpha"), role_file("grafana"), role_file("mystery")],
        )
        self.assertIn("only-role=['mystery']", " ".join(msgs))

    # -- ensure: absent — the operator's drop path needs no Secret (ADR-0057) ------

    def test_an_absent_role_needs_no_secret_and_is_not_a_violation(self):
        """A retired login is dropped via ensure: absent; its Secret file is gone by design."""
        roles = {**GREEN_ROLES}
        doc = cluster(roles)
        doc["spec"]["managed"]["roles"].append({"name": "legacy", "ensure": "absent"})
        self.assertEqual(diagnose(cluster_doc=doc), ())

    def test_an_absent_role_is_exempt_from_the_pg_set_but_not_from_naming(self):
        """It may have no pg-<x>.yaml — but a role with NO ensure and no Secret is still malformed."""
        doc = cluster(GREEN_ROLES)
        doc["spec"]["managed"]["roles"].append({"name": "ghost"})  # no ensure, no Secret
        msgs = diagnose(cluster_doc=doc)
        self.assertTrue(any("malformed" in m and "ghost" in m for m in msgs), msgs)

    def test_an_absent_role_does_not_excuse_a_missing_app_role(self):
        """The exemption is for the absent role alone; a real app still has to be present."""
        doc = cluster({"alpha": GREEN_ROLES["alpha"]})
        doc["spec"]["managed"]["roles"].append({"name": "legacy", "ensure": "absent"})
        msgs = diagnose(cluster_doc=doc)
        self.assertIn("only-pg=['grafana']", " ".join(msgs))

    # -- the anti-vacuous control: the REAL files ------------------------------

    def test_every_real_cluster_agrees_with_the_real_pg_files(self):
        """Read the checkout, not a fixture: the model's one job on this tree.

        The deps are stated (every app row declares both) rather than read through a
        `Snapshot` — the adapter is `test_lint.py`'s subject, and this case is about the
        two DECLARATIONS agreeing: the pg-* files on disk and `spec.managed.roles` in the
        real `cluster.yaml`.
        """
        pg_files = sorted(p.name for p in CNPG_DIR.glob("pg-*.yaml"))
        role_files = sorted(p.name for p in CNPG_DIR.glob("role-*.sops.yaml"))
        stems = dbsetsmodel.pg_apps(pg_files) - dbsetsmodel.INFRA_DB_APPS
        deps = {stem: {"infra-database-cluster", "reflector"} for stem in stems}
        deps.update({stem: {"infra-database-cluster", "reflector"} for stem in dbsetsmodel.INFRA_DB_APPS})
        # Every Cluster file, by kind: during ADR-0057's cutover merge two are declared and
        # BOTH must satisfy the model. A fixed filename would judge only the one being retired.
        cluster_paths = sorted(
            path
            for path in CNPG_DIR.glob("cluster*.yaml")
            if yamlio.load(path.read_text(encoding="utf-8")).get("kind") == "Cluster"
        )
        self.assertGreaterEqual(len(cluster_paths), 1, "no Cluster declared under cnpg-cluster/")
        for path in cluster_paths:
            with self.subTest(cluster=path.name):
                self.assertEqual(
                    dbsetsmodel.diagnose(
                        pg_files=pg_files,
                        role_files=role_files,
                        deps=deps,
                        cluster_doc=yamlio.load(path.read_text(encoding="utf-8")),
                        cluster_path=f"infrastructure/database/cnpg-cluster/{path.name}",
                    ),
                    (),
                )


if __name__ == "__main__":
    unittest.main()
