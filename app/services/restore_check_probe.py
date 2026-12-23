"""Probe-path restore checks compared with the archive (spec 2026-12-15 phase 4).

The archive's own listing (`borg list --json-lines --format {size}{sha256}`)
is the manifest: every item under a probe path must be in the restore
directory, a file with the same size and SHA-256, and every probe path must
match something in the archive.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path

PROBLEM_LINES = 20
# Borg's pattern styles: such a probe is matched by Borg, not compared here.
_PATTERN_STYLE = re.compile(r"^(fm|sh|re|pp|pf):")


def parse_archive_items(text: str) -> list[dict]:
    """The items of a `--json-lines` listing; lines that are not one are skipped."""
    items = []
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            continue
        if item.get("path_b64"):
            # Borg 2 gives the exact bytes of a name that is not UTF-8 here
            try:
                item["path"] = os.fsdecode(base64.b64decode(item["path_b64"]))
            except (binascii.Error, ValueError):
                pass
        items.append(item)
    return items


def is_pattern(probe: str) -> bool:
    return bool(_PATTERN_STYLE.match(probe))


def _make_readable(root: Path) -> None:
    """Extract keeps the archived modes, so a file can come back mode 000.
    The restore directory is disposable: its directories are opened and its
    files made readable so their content can still be compared."""
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames:
            path = os.path.join(dirpath, name)
            if not os.path.islink(path):
                os.chmod(path, os.stat(path).st_mode | 0o700)
        for name in filenames:
            path = os.path.join(dirpath, name)
            if not os.path.islink(path):
                os.chmod(path, os.stat(path).st_mode | 0o400)


def _literal(probe: str) -> str | None:
    """A literal probe as Borg reads it (no leading `/`, `.` and repeated
    separators folded), or None for a pattern-style probe."""
    if is_pattern(probe):
        return None
    path = posixpath.normpath("/" + probe).lstrip("/")
    return path


def _is_link(item: dict) -> bool:
    # Borg 1 lists a hard link with its original's path in `source` and no
    # chunks of its own: size 0, no digest.
    return (
        item.get("type") in ("-", "h")
        and not item.get("sha256")
        and bool(item.get("source"))
    )


def link_sources_to_resolve(items: list[dict]) -> list[str]:
    """Originals of Borg 1 hard links that the listing does not hold: they
    are listed on their own for their size and digest."""
    listed = {item["path"] for item in items}
    return sorted({item["source"] for item in items if _is_link(item)} - listed)


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _under(path: str, probe: str) -> bool:
    return not probe or path == probe or path.startswith(probe + "/")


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
    items: list[dict],
    probe_paths: list[str],
    restore_dir: str | Path,
    masters: list[dict] | None = None,
    unmatched_patterns: list[str] | None = None,
) -> ProbeComparison:
    """Compare the restored copy in `restore_dir` with the archive's listing
    of `probe_paths`. The listing is Borg's own selection, the same one the
    extract made, so every item in it is compared: directories recurse and
    pattern-style probes need no matching here. `masters` lists the
    originals of hard links that sit outside the probe paths;
    `unmatched_patterns` the pattern-style probes a listing of their own found
    nothing for (None: the probe is the only one, judged by `items`)."""
    root = Path(restore_dir)
    _make_readable(root)
    result = ProbeComparison()
    for probe in probe_paths:
        literal = _literal(probe)
        if literal is None:
            # Borg matched it; which items are its is not known here.
            if (
                probe in unmatched_patterns
                if unmatched_patterns is not None
                else not items
            ):
                result.absent_paths.append(probe)
        elif not any(_under(item["path"], literal) for item in items):
            result.absent_paths.append(literal)
    content = {
        item["path"]: item for item in [*items, *(masters or [])] if item.get("sha256")
    }
    for item in items:
        path = item["path"]
        target = root / path
        if not target.is_symlink() and not target.exists():
            result.missing.append(path)
            continue
        expected_item = content.get(item["source"]) if _is_link(item) else item
        if expected_item is None:
            # a hard link whose original is not in the archive's listing
            result.mismatched.append(path)
            continue
        expected = expected_item.get("sha256")
        if not expected:
            continue  # a directory, link or device: present is all it can be
        size = int(expected_item.get("size") or 0)
        result.files += 1
        result.bytes += size
        if (
            not target.is_file()
            or target.stat().st_size != size
            or _sha256(target) != expected
        ):
            result.mismatched.append(path)
    return result
