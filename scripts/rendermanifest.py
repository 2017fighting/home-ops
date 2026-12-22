"""A render pass's manifest: a render's identity is one record, never its filename.

`buildroots.py --render-all` writes `manifest.json` beside the renders it produced. Each record
says which file holds the render (`000.yaml`), what kind of source produced it (`root` or
`resourceset`), the repo-relative `root` path or the ResourceSet `name`, the `conform` file the
schema pass may read (null when the render held nothing an offline judge can see), and the
`failure` header when the render failed and left no file behind.

That is the whole statement of identity. The render files on disk carry only their index in the
pass (`000.yaml`); no consumer parses a source out of a filename, and no special case lives in a
suffix. `server-dry-run.py` reads this manifest for the root it pairs with the App Registry and
for the Hardlink Substrate, and `validate.sh` reads the record count to decide whether there is
a render to admit.

`read()` is strict on purpose: a missing or unparseable manifest is `ManifestError`, which the
consumer reports as "cannot run" (exit 2), never as a pass with the exemption silently off.

Usage: imported by `buildroots.py` and `server-dry-run.py`; `rendermanifest.py --count <dir>`
prints the record count for `validate.sh`.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

MANIFEST = "manifest.json"
FORMAT_VERSION = 1
ROOT = "root"
RESOURCESET = "resourceset"
KINDS = (ROOT, RESOURCESET)
FIELDS = ("file", "kind", "root", "name", "conform", "failure")


class ManifestError(Exception):
    """The manifest is missing, unreadable, or not the format this reader knows."""


def _basename(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value or "/" in value or value in (".", ".."):
        raise ValueError(f"{field} must be a basename, got {value!r}")
    return value


def _optional_basename(value: Any, field: str) -> str | None:
    return None if value is None else _basename(value, field)


def _optional_str(value: Any, field: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{field} must be a string or null, got {value!r}")
    return value


@dataclass(frozen=True)
class Record:
    """One root's identity in a render pass (the manifest's unit)."""

    file: str
    kind: str
    root: str | None = None
    name: str | None = None
    conform: str | None = None
    failure: str | None = None

    def __post_init__(self) -> None:
        _basename(self.file, "file")
        if self.file == MANIFEST:
            raise ValueError(f"file cannot be {MANIFEST}")
        if self.kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}, got {self.kind!r}")
        _optional_basename(self.conform, "conform")
        _optional_str(self.failure, "failure")
        if self.kind == ROOT:
            if not isinstance(self.root, str) or not self.root:
                raise ValueError("a root record needs a repo-relative root path")
            if self.name is not None:
                raise ValueError("a root record cannot carry a ResourceSet name")
        else:
            if not isinstance(self.name, str) or not self.name:
                raise ValueError("a resourceset record needs a name")
            if self.root is not None:
                raise ValueError("a resourceset record cannot carry a root path")

    @property
    def is_resourceset(self) -> bool:
        return self.kind == RESOURCESET

    @property
    def is_failure(self) -> bool:
        return self.failure is not None

    @property
    def label(self) -> str:
        """The name a finding or note quotes for this render: its root, else its ResourceSet name."""
        return self.root if self.kind == ROOT and self.root else (self.name or self.file)

    def to_json(self) -> dict[str, Any]:
        return {field: getattr(self, field) for field in FIELDS}

    @classmethod
    def from_json(cls, raw: Any) -> "Record":
        if not isinstance(raw, dict):
            raise ManifestError(f"record must be an object, got {type(raw).__name__}")
        unknown = sorted(set(raw) - set(FIELDS))
        if unknown:
            raise ManifestError(f"record has unknown field(s): {', '.join(unknown)}")
        if "file" not in raw or "kind" not in raw:
            raise ManifestError("record needs both `file` and `kind`")
        try:
            return cls(
                file=raw["file"],
                kind=raw["kind"],
                root=raw.get("root"),
                name=raw.get("name"),
                conform=raw.get("conform"),
                failure=raw.get("failure"),
            )
        except ValueError as err:
            raise ManifestError(str(err)) from err


def write(directory: pathlib.Path, records: Iterable[Record]) -> pathlib.Path:
    """Write `directory/manifest.json` with `records` in render order."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / MANIFEST
    payload = {"version": FORMAT_VERSION, "renders": [record.to_json() for record in records]}
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def read(directory: pathlib.Path) -> tuple[Record, ...]:
    """Read `directory/manifest.json`, or raise `ManifestError` when it is not usable."""
    path = directory / MANIFEST
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as err:
        raise ManifestError(f"{path}: missing — the render pass did not write a manifest") from err
    except OSError as err:
        raise ManifestError(f"{path}: unreadable ({err.strerror or err.__class__.__name__})") from err
    except json.JSONDecodeError as err:
        raise ManifestError(f"{path}: unparseable JSON ({err.msg} at character {err.pos})") from err
    if not isinstance(raw, dict):
        raise ManifestError(f"{path}: expected an object, got {type(raw).__name__}")
    if raw.get("version") != FORMAT_VERSION:
        raise ManifestError(f"{path}: unsupported manifest version {raw.get('version')!r}")
    renders = raw.get("renders")
    if not isinstance(renders, list):
        raise ManifestError(f"{path}: `renders` must be a list")
    records = tuple(Record.from_json(item) for item in renders)
    files = [record.file for record in records]
    if len(files) != len(set(files)):
        raise ManifestError(f"{path}: duplicate render file in manifest")
    return records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rendermanifest.py", description=__doc__.split("\n\n")[0])
    parser.add_argument("--count", metavar="DIR", help="Print the number of records in DIR/manifest.json")
    args = parser.parse_args(argv)
    if args.count is None:
        parser.print_usage()
        return 2
    try:
        print(len(read(pathlib.Path(args.count))))
    except ManifestError as err:
        print(f"rendermanifest: {err}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
