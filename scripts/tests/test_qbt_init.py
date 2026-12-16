"""Contract tests for `init_conf.py` extracted from `apps/qbittorrent-private/configmap.yaml`.

`init_conf.py` runs in the `check` initContainer before `qbittorrent-nox` boots: fixing
`Session\\Port=6881`, KEEPING `Session\\AnnouncePort` (the applied public port, #742 — deleting
it made every pod start re-announce the whole session), keeping a `.pre-init.bak`,
clearing stale runtime leftovers (`lockfile`, `ipc-socket`, `config/`), and chowning the
config file. This suite exercises `prepare_config(...)` and `main()` offline over temp dirs
and an injected `chown_fn` adapter.

Usage: uv run scripts/tests/test_qbt_init.py   (also a stage of validate:checks)
"""

from __future__ import annotations

import os
import pathlib
import shutil
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import embeddedpy  # noqa: E402

# The location, not the parse: one extraction for the suites and the ruff gate (#477).
CONFIGMAP = "apps/qbittorrent-private/configmap.yaml"
INIT_CONF_PY = embeddedpy.source(CONFIGMAP, "init_conf.py")


def load_init_module():
    """`init_conf.py` as a fresh module object — a new one per case, so no state survives."""
    return embeddedpy.module("init_conf", CONFIGMAP, "init_conf.py")


class QbtInitConfTest(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = load_init_module()
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.conf = self.dir / "qBittorrent" / "qBittorrent.conf"
        self.chowns: list[tuple[str, int, int]] = []
        self.logs: list[str] = []

    def _chown(self, path: str, uid: int, gid: int) -> None:
        self.chowns.append((path, uid, gid))

    def test_creates_new_config_with_fixed_listen_port_and_chowns(self):
        self.mod.prepare_config(str(self.conf), chown_fn=self._chown, log_fn=self.logs.append)
        text = self.conf.read_text(encoding="utf-8")
        self.assertIn("[BitTorrent]\nSession\\Port=6881\n", text)
        self.assertEqual(self.chowns, [(str(self.conf), 1000, 1500)])

    def test_preserves_settings_rewrites_port_keeps_announce_and_backs_up(self):
        self.conf.parent.mkdir(parents=True)
        original = (
            "[Preferences]\n"
            "WebUI\\LocalHostAuth=false\n"
            "[BitTorrent]\n"
            "Session\\Port=55555\n"
            "Session\\AnnouncePort=38698\n"
            "Session\\MaxConnections=200\n"
        )
        self.conf.write_text(original, encoding="utf-8")

        self.mod.prepare_config(str(self.conf), chown_fn=self._chown, log_fn=self.logs.append)

        updated = self.conf.read_text(encoding="utf-8")
        self.assertIn("WebUI\\LocalHostAuth=false\n", updated)
        self.assertIn("Session\\Port=6881\n", updated)
        self.assertIn("Session\\MaxConnections=200\n", updated)
        # KEPT (#742): qBittorrent applies it to libtorrent at session load, which is what
        # makes a pod restart announce the public port without a `reannounce hashes=all`.
        self.assertIn("Session\\AnnouncePort=38698\n", updated)
        self.assertTrue(any("Keeping Session\\AnnouncePort=38698" in line for line in self.logs), self.logs)
        self.assertEqual((self.dir / "qBittorrent" / "qBittorrent.conf.pre-init.bak").read_text(encoding="utf-8"), original)

        # Idempotent on a second run.
        self.mod.prepare_config(str(self.conf), chown_fn=self._chown, log_fn=self.logs.append)
        self.assertEqual(self.conf.read_text(encoding="utf-8").count("Session\\Port=6881"), 1)

    def test_clears_stale_lockfile_ipc_socket_and_runtime_config_dir(self):
        self.conf.parent.mkdir(parents=True)
        (self.conf.parent / "lockfile").write_text("1234", encoding="utf-8")
        (self.conf.parent / "ipc-socket").symlink_to("/nonexistent/socket")
        runtime_dir = self.conf.parent / "config"
        runtime_dir.mkdir()
        (runtime_dir / "leftover").write_text("x", encoding="utf-8")

        self.mod.prepare_config(str(self.conf), chown_fn=self._chown, log_fn=self.logs.append)

        self.assertFalse((self.conf.parent / "lockfile").exists())
        self.assertFalse((self.conf.parent / "ipc-socket").exists() or (self.conf.parent / "ipc-socket").is_symlink())
        self.assertFalse(runtime_dir.exists())

    def test_corrupt_ini_raises_init_error_and_main_exits_1_without_overwriting(self):
        self.conf.parent.mkdir(parents=True)
        bad = "not a section header\nSession\\Port=6881\n"
        self.conf.write_text(bad, encoding="utf-8")

        with self.assertRaises(self.mod.InitError):
            self.mod.prepare_config(str(self.conf), chown_fn=self._chown, log_fn=self.logs.append)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), bad)

        prev = os.environ.get("QB_CONFIG_FILE_PATH")
        os.environ["QB_CONFIG_FILE_PATH"] = str(self.conf)
        try:
            self.assertEqual(self.mod.main(), 1)
        finally:
            if prev is None:
                os.environ.pop("QB_CONFIG_FILE_PATH", None)
            else:
                os.environ["QB_CONFIG_FILE_PATH"] = prev

    def test_chown_permission_error_does_not_fail_boot(self):
        def denied(path: str, uid: int, gid: int) -> None:
            raise PermissionError("not root")

        self.mod.prepare_config(str(self.conf), chown_fn=denied, log_fn=self.logs.append)
        self.assertTrue(self.conf.exists())


if __name__ == "__main__":
    unittest.main()
