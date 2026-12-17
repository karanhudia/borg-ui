"""Probe-path restore checks compared with the archive (spec 2026-12-15 phase 4).

The archive's own listing (`borg list --json-lines --format {size}{sha256}`)
is the manifest: every item under a probe path must be in the restore
directory, a file with the same size and SHA-256, and every probe path must
match something in the archive.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

PROBLEM_LINES = 20


def parse_archive_items(text: str) -> list[dict]:
    """The items of a `--json-lines` listing; lines that are not one are skipped."""
    items = []
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and isinstance(item.get("path"), str):
            items.append(item)
    return items


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _under(path: str, probe: str) -> bool:
    return path == probe or path.startswith(probe + "/")


@dataclass
class ProbeComparison:
    files: int = 0
    bytes: int = 0
    missing: list[str] = field(default_factory=list)
    mismatched: list[str] = field(default_factory=list)
    absent_paths: list[str] = field(default_factory=list)

    @property
    def problems(self) -> list[str]:
        return [
            *(f"Not in the archive: {p}" for p in self.absent_paths),
            *(f"Missing after restore: {p}" for p in self.missing),
            *(f"Content differs from the archive: {p}" for p in self.mismatched),
        ]

    def summary(self) -> dict:
        return {
            "files": self.files,
            "bytes": self.bytes,
            "missing": len(self.missing),
            "mismatched": len(self.mismatched),
            "absent_paths": len(self.absent_paths),
        }

    def failure_message(self) -> str:
        counts = self.summary()
        parts = [
            f"{counts[key]} {label}"
            for key, label in (
                ("absent_paths", "probe path(s) not in the archive"),
                ("missing", "item(s) missing after restore"),
                ("mismatched", "file(s) with content that differs"),
            )
            if counts[key]
        ]
        return "Probe path verification failed: " + ", ".join(parts)

    def log_lines(self) -> list[str]:
        problems = self.problems
        if not problems:
            return [
                f"Verified {self.files} file(s), {self.bytes} bytes against "
                "the archive's SHA-256"
            ]
        lines = [self.failure_message(), *problems[:PROBLEM_LINES]]
        if len(problems) > PROBLEM_LINES:
            lines.append(f"... and {len(problems) - PROBLEM_LINES} more")
        return lines


def compare_restored_probe_paths(
    items: list[dict], probe_paths: list[str], restore_dir: str | Path
) -> ProbeComparison:
    """Compare the restored copy in `restore_dir` with the archive's listing
    of `probe_paths`. Directories recurse: the listing holds every item
    under a probe path."""
    root = Path(restore_dir)
    probes = [p.strip("/") for p in probe_paths]
    result = ProbeComparison()
    for probe in probes:
        if not any(_under(item["path"], probe) for item in items):
            result.absent_paths.append(probe)
    for item in items:
        path = item["path"]
        if not any(_under(path, probe) for probe in probes):
            continue
        target = root / path
        if not target.is_symlink() and not target.exists():
            result.missing.append(path)
            continue
        expected = item.get("sha256")
        if not expected:
            continue  # a directory, link or device: present is all it can be
        size = int(item.get("size") or 0)
        result.files += 1
        result.bytes += size
        if (
            not target.is_file()
            or target.stat().st_size != size
            or _sha256(target) != expected
        ):
            result.mismatched.append(path)
    return result
