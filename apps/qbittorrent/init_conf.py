#!/usr/bin/env python3
"""Initialize qBittorrent configuration before startup (spec #206, ticket #211).

Ensures the BitTorrent listen port is fixed to 6881 and KEEPS Session\\AnnouncePort.

Keeping it is #742's fix. qBittorrent persists the announce_port the sidecar applies there
and hands it to libtorrent at session load (`initializeNativeSession()` ->
`loadLTSettings()` -> `settings_pack.announce_port`), so a boot that finds the key announces
the public port on its own. Deleting it here made the sidecar's read-back `none` on EVERY
start, which made it re-announce all ~7,900 torrents (measured 2026-12-16 19:00:50Z, on a
plain pod restart): announce traffic with no announcement behind it.

The trade this takes, stated because it is the reason the deletion existed: if the punch
moved while this pod was down, qbt boots announcing the OLD public port, for the length of
the boot (the sidecar cannot reach the WebUI until the session load ends). It corrects the
port at its first successful tick, and the re-announce that follows is then the correct one —
the port really did change. Idempotent and preserves all other settings.
"""
import configparser
import os
import shutil
from typing import Callable

DEFAULT_CONF_PATH = "/config/qBittorrent/qBittorrent.conf"
FIXED_LISTEN_PORT = "6881"
DEFAULT_UID = 1000
DEFAULT_GID = 1500


class InitError(RuntimeError):
    """Raised when qBittorrent configuration cannot be read or written."""


def log(msg: str):
    print(f"[init-conf] {msg}", flush=True)


def prepare_config(
    conf_path: str,
    *,
    fixed_port: str = FIXED_LISTEN_PORT,
    uid: int = DEFAULT_UID,
    gid: int = DEFAULT_GID,
    chown_fn: Callable[[str, int, int], None] = os.chown,
    log_fn: Callable[[str], None] = log,
) -> None:
    """Prepare `conf_path` with `fixed_port`, clear stale runtime files, and chown."""
    parser = configparser.ConfigParser(
        interpolation=None, strict=False, delimiters=("=",)
    )
    parser.optionxform = str

    if os.path.exists(conf_path):
        log_fn(f"Reading existing configuration from {conf_path}")
        try:
            with open(conf_path, encoding="utf-8") as fh:
                parser.read_file(fh, source=conf_path)
        except Exception as e:
            raise InitError(f"ERROR reading {conf_path}: {e}") from e
    else:
        log_fn(f"{conf_path} does not exist; creating new configuration")

    found_session_port = False
    for section in parser.sections():
        if "Session\\Port" in parser[section]:
            parser[section]["Session\\Port"] = fixed_port
            found_session_port = True
        # KEPT, never dropped (#742). qBittorrent writes this key whenever the sidecar
        # applies a port, and applies it to libtorrent at session load, so a pod restart
        # that keeps it needs no `reannounce hashes=all` over 7,882 torrents. Dropping it
        # was what made every start re-announce everything; the price of keeping it is a
        # wrong-port announce for one boot when the punch moved while the pod was down.
        if "Session\\AnnouncePort" in parser[section]:
            kept = parser[section]["Session\\AnnouncePort"]
            log_fn(
                f"Keeping Session\\AnnouncePort={kept} "
                f"from section [{section}] — qBittorrent announces it at load, so an "
                "unchanged punch needs no re-announce"
            )

    if not found_session_port:
        if not parser.has_section("BitTorrent"):
            parser.add_section("BitTorrent")
        parser["BitTorrent"]["Session\\Port"] = fixed_port
        log_fn(f"Set Session\\Port={fixed_port} in section [BitTorrent]")
    else:
        log_fn(f"Ensured Session\\Port={fixed_port}")

    conf_dir = os.path.dirname(conf_path)
    if conf_dir:
        os.makedirs(conf_dir, exist_ok=True)
    # One-file insurance. This container rewrites the WHOLE file through
    # configparser to change two keys, and that file holds every setting
    # qBittorrent has (the torrents' fastresume data lives elsewhere, in
    # /config/qBittorrent/data). If a rewrite ever goes wrong, the previous
    # bytes are right here, next to it, and the next pod start has not
    # touched them.
    try:
        shutil.copy2(conf_path, conf_path + ".pre-init.bak")
    except Exception as e:  # noqa: BLE001 - a missing backup must not block boot
        log_fn(f"WARN could not write {conf_path}.pre-init.bak: {e}")
    try:
        with open(conf_path, "w", encoding="utf-8") as f:
            parser.write(f, space_around_delimiters=False)
    except Exception as e:
        raise InitError(f"ERROR writing {conf_path}: {e}") from e

    # Runtime leftovers from the PREVIOUS container, which share this hostPath.
    # A stale lockfile/ipc-socket makes qbittorrent-nox exit silently with code 0
    # the moment it starts, and s6's supervisor then restarts it forever: the
    # container log says nothing after "custom-init", the process is up for
    # milliseconds, and the WebUI never listens (observed 2026-11-09, twice, after
    # pod restarts during the #211 rollout). The pod always begins with a fresh
    # process space, so nothing is entitled to hold these across a restart.
    for leftover in ("lockfile", "ipc-socket"):
        path = os.path.join(conf_dir, leftover)
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
                log_fn(f"Cleared stale {path}")
            elif os.path.lexists(path):
                os.remove(path)
                log_fn(f"Cleared stale {path}")
        except FileNotFoundError:
            pass
        except OSError as e:  # noqa: BLE001 - best effort, qbt decides
            log_fn(f"WARN could not clear {path}: {e}")
    runtime_dir = os.path.join(conf_dir, "config")
    if os.path.isdir(runtime_dir):
        shutil.rmtree(runtime_dir, ignore_errors=True)
        log_fn(f"Cleared stale {runtime_dir}")

    try:
        chown_fn(conf_path, uid, gid)
    except Exception:
        pass

    log_fn(f"Config successfully prepared at {conf_path}")


def main() -> int:
    conf_path = os.environ.get("QB_CONFIG_FILE_PATH", DEFAULT_CONF_PATH)
    try:
        prepare_config(conf_path)
    except InitError as e:
        log(str(e))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
