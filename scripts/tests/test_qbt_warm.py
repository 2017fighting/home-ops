"""Contract tests for `warm.py` extracted from `apps/qbittorrent-private/configmap.yaml` (#742).

`warm.py` runs in the `prewarm` initContainer before qBittorrent's session load: it reads /config
end to end with O_DIRECT, so a NAS that has just rebooted answers that load out of a warm ARC
instead of at ~20 ms per page. What this suite pins is the part the cluster would otherwise be
the first to find — WHICH files are planned (largest first, `logs/` out), that a read is
whole-page-aligned and consumes the whole file, that one unreadable file is a WARN inside the
summary rather than the end of the warm-up, and that `main()` returns 0 on every failure path,
because an initContainer that fails blocks a pod whose app was fine.

INJECTED, NOT MOCKED: `opener`, `log_fn` and `clock` go into `warm()` the way `chown_fn` goes
into `init_conf.prepare_config`, so no case depends on this machine's filesystem, on whether
O_DIRECT happens to be accepted under /tmp, or on wall-clock time. The one exception is the
O_DIRECT refusal case, which patches `os.open` to raise EINVAL — the shape a filesystem without
direct I/O has.

Usage: uv run scripts/tests/test_qbt_warm.py   (also a stage of validate:checks)
"""

from __future__ import annotations

import errno
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
import unittest.mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import embeddedpy  # noqa: E402

# The location, not the parse: one extraction for the suites and the ruff gate (#477).
CONFIGMAP = "apps/qbittorrent-private/configmap.yaml"
WARM_PY = embeddedpy.source(CONFIGMAP, "warm.py")
PAGE = 4096


def load_warm_module():
    """`warm.py` as a fresh module object — a new one per case, so no state survives."""
    return embeddedpy.module("warm", CONFIGMAP, "warm.py")


def buffered_opener(path: str) -> int:
    """The opener that forces the buffered path, so a case never depends on O_DIRECT support."""
    return os.open(path, os.O_RDONLY)


class WarmPlanTest(unittest.TestCase):
    """What gets read, in what order, and what is deliberately left alone."""

    def setUp(self) -> None:
        self.mod = load_warm_module()
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)

    def _write(self, rel: str, data: bytes) -> pathlib.Path:
        path = self.dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_plans_every_regular_file_largest_first(self):
        big = self._write("qBittorrent/torrents.db", b"x" * 8192)
        small = self._write("qBittorrent/categories.json", b"{}")
        mid = self._write("BT_backup/abc.fastresume", b"y" * 4096)
        planned = self.mod.plan(str(self.dir))
        self.assertEqual([path for _size, path in planned], [str(big), str(mid), str(small)])
        self.assertEqual([size for size, _path in planned], [8192, 4096, 2])

    def test_skips_the_named_directories_at_any_depth(self):
        keep = self._write("qBittorrent/torrents.db", b"x" * 4096)
        self._write("logs/qbittorrent.log", b"no")
        self._write("qBittorrent/logs/qbittorrent.log.bak1", b"no")
        planned = self.mod.plan(str(self.dir), ("logs",))
        self.assertEqual([path for _size, path in planned], [str(keep)])

    def test_a_skipped_directory_that_does_not_exist_changes_nothing(self):
        keep = self._write("a.txt", b"abc")
        planned = self.mod.plan(str(self.dir), ("logs", "nope"))
        self.assertEqual([path for _size, path in planned], [str(keep)])

    def test_ignores_a_broken_symlink_and_a_directory(self):
        keep = self._write("a.txt", b"abc")
        (self.dir / "dangling").symlink_to(self.dir / "nothing-here")
        (self.dir / "subdir").mkdir()
        planned = self.mod.plan(str(self.dir))
        self.assertEqual([path for _size, path in planned], [str(keep)])

    def test_a_root_that_is_not_there_plans_nothing(self):
        self.assertEqual(self.mod.plan(str(self.dir / "absent")), [])


class WarmReadTest(unittest.TestCase):
    """One file: whole-page requests, the whole file consumed, and no O_DIRECT assumption."""

    def setUp(self) -> None:
        self.mod = load_warm_module()
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)

    def _write(self, data: bytes) -> pathlib.Path:
        path = self.dir / "blob"
        path.write_bytes(data)
        return path

    def test_reads_the_whole_file_and_requests_whole_pages(self):
        path = self._write(b"z" * (3 * PAGE + 100))
        calls: list[tuple[int, int]] = []
        real_preadv = os.preadv

        def spy(fd, buffers, offset):
            calls.append((offset, len(buffers[0])))
            return real_preadv(fd, buffers, offset)

        with unittest.mock.patch.object(self.mod.os, "preadv", spy):
            read = self.mod.read_file(str(path), 3 * PAGE + 100, block_bytes=PAGE, opener=buffered_opener)
        self.assertEqual(read, 3 * PAGE + 100)
        self.assertTrue(calls, "the file was not read at all")
        for offset, length in calls:
            self.assertEqual(offset % PAGE, 0, f"unaligned O_DIRECT offset {offset}")
            self.assertEqual(length % PAGE, 0, f"unaligned O_DIRECT length {length}")

    def test_a_file_smaller_than_one_block_is_still_read_in_one_page(self):
        path = self._write(b"tiny")
        read = self.mod.read_file(str(path), 4, block_bytes=PAGE, opener=buffered_opener)
        self.assertEqual(read, 4)

    def test_an_empty_file_costs_no_syscall(self):
        path = self._write(b"")
        opener = unittest.mock.Mock()
        self.assertEqual(self.mod.read_file(str(path), 0, opener=opener), 0)
        opener.assert_not_called()

    def test_a_short_unaligned_read_stops_instead_of_spinning(self):
        # O_DIRECT requires the next offset to be aligned as well, so a 1-byte return cannot be
        # continued. It must end the file, not raise EINVAL and not loop forever — an initContainer
        # that hangs blocks the pod it was meant to speed up.
        path = self._write(b"q" * (2 * PAGE))
        calls: list[int] = []

        def one_byte(fd, buffers, offset):
            calls.append(offset)
            return 1

        with unittest.mock.patch.object(self.mod.os, "preadv", one_byte):
            read = self.mod.read_file(str(path), 2 * PAGE, block_bytes=PAGE, opener=buffered_opener)
        self.assertEqual(read, 1)
        self.assertEqual(len(calls), 1)

    def test_a_refused_odirect_falls_back_to_a_plain_open(self):
        path = self._write(b"abc")
        real_open = os.open
        calls: list[int] = []

        def refuse_direct(path_arg, flags, *args, **kwargs):
            calls.append(flags)
            if flags & getattr(os, "O_DIRECT", 0):
                raise OSError(errno.EINVAL, "Invalid argument", path_arg)
            return real_open(path_arg, flags, *args, **kwargs)

        logs: list[str] = []
        with unittest.mock.patch.object(self.mod.os, "open", refuse_direct), unittest.mock.patch.object(
            self.mod, "log", logs.append
        ):
            fd = self.mod.open_for_read(str(path))
            try:
                self.assertEqual(os.read(fd, 8), b"abc")
            finally:
                os.close(fd)
        self.assertEqual(len(calls), 2, "the fallback did not retry with a buffered open")
        self.assertTrue(calls[0] & getattr(os, "O_DIRECT", 0))
        self.assertFalse(calls[1] & getattr(os, "O_DIRECT", 0))
        self.assertTrue(any("O_DIRECT refused" in line for line in logs), logs)


class WarmRunTest(unittest.TestCase):
    """The summary is the measurement the next cold start is read for — it must be exact."""

    def setUp(self) -> None:
        self.mod = load_warm_module()
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.logs: list[str] = []

    def _write(self, rel: str, data: bytes) -> None:
        path = self.dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def _clock(self, *values: float):
        seq = iter(values)
        return lambda: next(seq, values[-1])

    def test_summary_counts_files_bytes_and_rate(self):
        self._write("torrents.db", b"x" * (2 * PAGE))
        self._write("categories.json", b"{}")
        summary = self.mod.warm(
            str(self.dir),
            block_bytes=PAGE,
            lanes=1,
            opener=buffered_opener,
            log_fn=self.logs.append,
            clock=self._clock(0.0, 1.0, 2.0, 4.0),
            progress_seconds=60.0,
        )
        self.assertEqual(summary["files"], 2)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["bytes"], 2 * PAGE + 2)
        self.assertEqual(summary["seconds"], 4.0)
        self.assertEqual(summary["mib_per_second"], summary["bytes"] / 2**20 / 4.0)
        self.assertTrue(any(line.startswith("reading 2 file(s)") for line in self.logs), self.logs)
        self.assertTrue(any(line.startswith("done:") and "0 failed" in line for line in self.logs), self.logs)
        # The `reading` line is what an operator greps to see the size of the tree and the knobs
        # that were actually in effect.
        self.assertTrue(
            any("skip dirs ['logs']" in line and "4 KiB blocks" in line for line in self.logs), self.logs
        )

    def test_one_unreadable_file_is_a_warning_inside_the_summary(self):
        self._write("good", b"x" * PAGE)
        bad = self.dir / "bad"
        bad.write_bytes(b"x" * PAGE)

        def opener(path: str) -> int:
            if path == str(bad):
                raise OSError(errno.EIO, "Input/output error", path)
            return buffered_opener(path)

        summary = self.mod.warm(
            str(self.dir),
            block_bytes=PAGE,
            lanes=1,
            opener=opener,
            log_fn=self.logs.append,
            clock=self._clock(0.0, 1.0, 2.0, 2.0),
            progress_seconds=60.0,
        )
        self.assertEqual(summary["files"], 2)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["bytes"], PAGE)
        self.assertTrue(any("WARN" in line and str(bad) in line for line in self.logs), self.logs)

    def test_progress_is_logged_while_it_runs(self):
        for index in range(3):
            self._write(f"f{index}", b"x" * PAGE)
        self.mod.warm(
            str(self.dir),
            block_bytes=PAGE,
            lanes=1,
            opener=buffered_opener,
            log_fn=self.logs.append,
            clock=self._clock(0.0, 1.0, 2.0, 3.0, 3.0),
            progress_seconds=0.0,
        )
        self.assertTrue(any(line.startswith("progress ") for line in self.logs), self.logs)

    def test_a_tree_with_no_files_is_a_clean_no_op(self):
        summary = self.mod.warm(
            str(self.dir),
            lanes=2,
            opener=buffered_opener,
            log_fn=self.logs.append,
            clock=self._clock(0.0, 0.0),
            progress_seconds=60.0,
        )
        self.assertEqual(summary, {"files": 0, "failed": 0, "bytes": 0, "seconds": 0.0, "mib_per_second": 0.0})
        self.assertTrue(any(line.startswith("done: 0 MiB in 0/0 files") for line in self.logs), self.logs)


class WarmMainTest(unittest.TestCase):
    """`main()` must never be the reason a pod stops: every failure path is exit 0."""

    def setUp(self) -> None:
        self.mod = load_warm_module()
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_main_reads_the_env_and_forwards_it(self):
        with unittest.mock.patch.dict(
            os.environ,
            {"WARM_ROOT": str(self.dir), "WARM_SKIP_DIRS": "logs,cache", "WARM_LANES": "3", "WARM_BLOCK_BYTES": "4096"},
            clear=False,
        ), unittest.mock.patch.object(self.mod, "warm") as called:
            self.assertEqual(self.mod.main(), 0)
        called.assert_called_once()
        _root, kwargs = called.call_args
        self.assertEqual(_root[0], str(self.dir))
        self.assertEqual(kwargs["skip_dirs"], ("logs", "cache"))
        self.assertEqual(kwargs["lanes"], 3)
        self.assertEqual(kwargs["block_bytes"], 4096)

    def test_a_root_that_is_not_a_directory_is_a_warning_and_exit_0(self):
        logs: list[str] = []
        with unittest.mock.patch.dict(os.environ, {"WARM_ROOT": str(self.dir / "gone")}, clear=False), \
                unittest.mock.patch.object(self.mod, "log", logs.append), \
                unittest.mock.patch.object(self.mod, "warm") as called:
            self.assertEqual(self.mod.main(), 0)
        called.assert_not_called()
        self.assertTrue(any("is not a directory" in line for line in logs), logs)

    def test_exit_0_even_when_the_warm_up_raises(self):
        logs: list[str] = []
        with unittest.mock.patch.dict(os.environ, {"WARM_ROOT": str(self.dir)}, clear=False), \
                unittest.mock.patch.object(self.mod, "log", logs.append), \
                unittest.mock.patch.object(self.mod, "warm", side_effect=RuntimeError("boom")):
            self.assertEqual(self.mod.main(), 0)
        self.assertTrue(any("gave up" in line and "boom" in line for line in logs), logs)

    def test_the_extracted_module_is_the_one_the_pod_mounts(self):
        # The ConfigMap key the initContainer invokes (`python3 /scripts/warm.py`), so a rename
        # here without the helmrelease change is caught offline.
        self.assertIn("def main() -> int:", WARM_PY)
        self.assertIn('if __name__ == "__main__":', WARM_PY)


if __name__ == "__main__":
    unittest.main()
