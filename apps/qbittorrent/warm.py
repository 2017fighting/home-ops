#!/usr/bin/env python3
"""Read /config end to end before qBittorrent does, so the NAS answers it from cache (#742).

WHAT THIS IS FOR. The NAS rebooted at 2026-12-14 21:31-21:36, four minutes before this pod's
qBittorrent started, with an empty ARC. The session load then spent **51 minutes** in
/config: 3.28 GiB in **175,803 reads** averaging 19.6 KB, at **~20 ms each**, with the
volume's util pinned at 0.99-1.00 and the container's own CPU at 0.007 cores (it was in
page-wait). The same reads against the same volume, warm, cost 0.3-0.8 ms — so the cost is
ROUND TRIPS, not bytes, and SQLite's 4 KB pages cannot be batched by the app. Reading the
1.19 GiB `torrents.db` sequentially at 1 MiB is ~1,200 operations instead of 175,803 (9.5 s
warm, measured), and it leaves those bytes in the NAS's ARC, where the loader's own reads
then cost ~1 ms instead of 20.

O_DIRECT BECAUSE THIS CONTAINER IS TINY. Page cache charged here would be reclaimed as it
went — the 64Mi limit is smaller than the volume — so the container would thrash against its
own limit for no gain, while the NAS was warmed either way (the read still reached it). One
mmap of `WARM_BLOCK_BYTES` per lane is the whole memory cost, and it is page-aligned because
O_DIRECT requires that of both the buffer and the length. A filesystem that refuses O_DIRECT
(EINVAL) is read buffered instead, once, with a WARN.

NEVER FAILS THE POD. Missing root, unreadable file, refused O_DIRECT: each is one WARN or one
line in the summary, and `main()` returns 0 either way. A slow start is the thing this
improves; a pod that will not start because its optimisation broke is worse than no fix.

THE SUMMARY LINE IS THE MEASUREMENT for the next cold start:
`warm.py: reading 10600 file(s), 2032 MiB under /config, skip dirs ['logs'], 2 lane(s), 1024 KiB blocks`
`warm.py: progress 812/10600 files, 490/2032 MiB, 3s` ...
`warm.py: done: 2032 MiB in 10600/10600 files, 11.3s (180 MiB/s), 0 failed`

Files are read LARGEST FIRST, so the session database is warm before anything else even if
this is ever cut short.
"""
import concurrent.futures
import mmap
import os
import stat
import time
from typing import Callable, Iterable

DEFAULT_ROOT = "/config"
DEFAULT_SKIP_DIRS = "logs"
DEFAULT_BLOCK_BYTES = 1 << 20
DEFAULT_LANES = 2
PAGE = 4096


def log(msg: str):
    print(f"[prewarm] {msg}", flush=True)


def plan(root: str, skip_dirs: Iterable[str] = (DEFAULT_SKIP_DIRS,)) -> list[tuple[int, str]]:
    """Every regular file under `root`, largest first, minus the skipped directory NAMES."""
    skip = set(skip_dirs)
    found: list[tuple[int, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in skip]
        for name in filenames:
            path = os.path.join(dirpath, name)
            try:
                info = os.stat(path)
            except OSError:
                continue  # a broken symlink, or a file that vanished; nothing to warm
            if stat.S_ISREG(info.st_mode):
                found.append((info.st_size, path))
    found.sort(key=lambda entry: entry[0], reverse=True)
    return found


def open_for_read(path: str) -> int:
    """An fd whose reads leave no page cache: O_DIRECT wherever the filesystem takes it."""
    direct = getattr(os, "O_DIRECT", 0)
    if direct:
        try:
            return os.open(path, os.O_RDONLY | direct)
        except OSError as e:
            log(f"WARN {path}: O_DIRECT refused ({e.strerror}); reading it buffered")
    return os.open(path, os.O_RDONLY)


def read_file(
    path: str,
    size: int,
    *,
    block_bytes: int = DEFAULT_BLOCK_BYTES,
    opener: Callable[[str], int] = open_for_read,
) -> int:
    """Read `path` to the end in `block_bytes` steps; return the bytes read.

    Every request is a whole number of pages, which is what O_DIRECT requires and what keeps
    the offset — advanced by the bytes returned — aligned for the next request. The last
    request may run under a page past EOF; that is legal and returns short.
    """
    if size <= 0:
        return 0
    fd = opener(path)
    try:
        with mmap.mmap(-1, block_bytes) as buf, memoryview(buf) as view:
            offset = 0
            while offset < size:
                want = min(block_bytes, size - offset)
                want = max(PAGE, want - want % PAGE)
                read = os.preadv(fd, [view[:want]], offset)
                if read <= 0:
                    break
                offset += read
                if read % PAGE:
                    # O_DIRECT needs the NEXT offset aligned too, so a short unaligned return
                    # cannot be continued — stop this file rather than raise EINVAL or spin.
                    # The bytes already read are warm, and nothing here is load-bearing.
                    break
            return offset
    finally:
        os.close(fd)


def warm(
    root: str = DEFAULT_ROOT,
    *,
    skip_dirs: Iterable[str] = (DEFAULT_SKIP_DIRS,),
    block_bytes: int = DEFAULT_BLOCK_BYTES,
    lanes: int = DEFAULT_LANES,
    opener: Callable[[str], int] = open_for_read,
    log_fn: Callable[[str], None] = log,
    clock: Callable[[], float] = time.monotonic,
    progress_seconds: float = 5.0,
) -> dict[str, float]:
    """Read every planned file, log progress, and return the summary."""
    entries = plan(root, skip_dirs)
    planned = sum(size for size, _ in entries)
    log_fn(
        f"reading {len(entries)} file(s), {planned / 2**20:.0f} MiB under {root}, "
        f"skip dirs {sorted(skip_dirs)}, {lanes} lane(s), {block_bytes // 1024} KiB blocks"
    )
    started = clock()
    read_bytes = 0
    failed = 0
    seen = 0
    next_progress = started + progress_seconds
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, lanes)) as pool:
        futures = {
            pool.submit(read_file, path, size, block_bytes=block_bytes, opener=opener): path
            for size, path in entries
        }
        for future in concurrent.futures.as_completed(futures):
            seen += 1
            try:
                read_bytes += future.result()
            except Exception as e:  # noqa: BLE001 - one bad file must not end the warm-up
                failed += 1
                log_fn(f"WARN {futures[future]}: {type(e).__name__}: {e}")
            now = clock()
            if now >= next_progress:
                next_progress = now + progress_seconds
                log_fn(
                    f"progress {seen}/{len(entries)} files, "
                    f"{read_bytes / 2**20:.0f}/{planned / 2**20:.0f} MiB, {now - started:.0f}s"
                )
    seconds = clock() - started
    rate = (read_bytes / 2**20 / seconds) if seconds > 0 else 0.0
    log_fn(
        f"done: {read_bytes / 2**20:.0f} MiB in {len(entries) - failed}/{len(entries)} files, "
        f"{seconds:.1f}s ({rate:.0f} MiB/s), {failed} failed"
    )
    return {
        "files": len(entries),
        "failed": failed,
        "bytes": read_bytes,
        "seconds": seconds,
        "mib_per_second": rate,
    }


def main() -> int:
    root = os.environ.get("WARM_ROOT", DEFAULT_ROOT)
    raw_skip = os.environ.get("WARM_SKIP_DIRS", DEFAULT_SKIP_DIRS)
    skip_dirs = tuple(part for part in raw_skip.split(",") if part)
    lanes = int(os.environ.get("WARM_LANES", DEFAULT_LANES))
    block_bytes = int(os.environ.get("WARM_BLOCK_BYTES", DEFAULT_BLOCK_BYTES))
    if not os.path.isdir(root):
        log(f"WARN {root} is not a directory; nothing to warm")
        return 0
    try:
        warm(root, skip_dirs=skip_dirs, block_bytes=block_bytes, lanes=lanes)
    except Exception as e:  # noqa: BLE001 - never keep qBittorrent from starting
        log(f"WARN warm-up gave up: {type(e).__name__}: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
