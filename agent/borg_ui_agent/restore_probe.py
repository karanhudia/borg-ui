"""Probe-path restore checks compared with the archive, on the agent (#1753).

Mirror of app/services/restore_check_probe.py, which this package cannot
import; a change there belongs here too. Beyond the server's copy it can be
stopped while it hashes, keeps only the listing's fields it needs, finds
names that a Borg 1 listing cannot show, and reads nothing outside the restore
directory.

The archive's own listing (`borg list --json-lines --format {size}{sha256}{isoctime}`)
is the manifest: every item under a probe path must be in the restore
directory, a file with the same size and SHA-256, and every probe path must
match something in the archive.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import json
import os
import posixpath
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

PROBLEM_LINES = 20
_CHUNK_BYTES = 1024 * 1024
# What the comparison reads of an item; the rest would only hold memory.
_ITEM_KEYS = ("type", "path", "size", "sha256", "source", "isoctime")
# Borg's pattern styles: such a probe is matched by Borg, not compared here.
_PATTERN_STYLE = re.compile(r"^(fm|sh|re|pp|pf):")


class ComparisonStopped(Exception):
    """`stop` was set while restored files were being compared."""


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
        items.append({key: item[key] for key in _ITEM_KEYS if key in item})
    return items


def is_pattern(probe: str) -> bool:
    return bool(_PATTERN_STYLE.match(probe))


def _add_mode(path: str, bits: int) -> None:
    # Only where a bit is missing: a file restored as immutable refuses any
    # chmod. One that stays closed is found when it is read.
    mode = os.stat(path).st_mode
    if mode & bits != bits:
        with contextlib.suppress(PermissionError):
            os.chmod(path, mode | bits)


def _make_readable(root: Path, stop: threading.Event) -> dict[str, list[Path]]:
    """Extract keeps the archived modes, so a file can come back mode 000.
    The restore directory is disposable: its directories are opened and its
    files made readable so their content can still be compared.

    Returns the restored paths that are not UTF-8 under the name a Borg 1
    listing gives them, which has a `?` for each byte it cannot show."""
    unlisted: dict[str, list[Path]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for names, bits in ((dirnames, 0o700), (filenames, 0o400)):
            for name in names:
                if stop.is_set():
                    raise ComparisonStopped
                path = os.path.join(dirpath, name)
                if not os.path.islink(path):
                    _add_mode(path, bits)
                relative = path[len(str(root)) + 1 :]
                listed = _printable(relative)
                if listed != relative:
                    unlisted.setdefault(listed, []).append(Path(path))
    return unlisted


def _match(
    target: Path, items: list[dict], stop: threading.Event, digests: dict[Path, str]
) -> dict | None:
    """The one of `items` whose size and digest the file `target` has. The
    digest is kept in `digests`, for a path that is matched more than once."""
    if target.is_symlink() or not target.is_file():
        return None
    size = target.stat().st_size
    items = [item for item in items if int(item.get("size") or 0) == size]
    if items and target not in digests:
        digests[target] = _sha256(target, stop)
    return next((i for i in items if i.get("sha256") == digests[target]), None)


def _take(
    candidates: list[Path],
    expected: list[dict],
    stop: threading.Event,
    digests: dict[Path, str],
) -> Path | None:
    """Takes the restored path that is `expected` out of those its listed name
    can mean, so that no other content is compared with it too."""
    has_content = any(item.get("sha256") for item in expected)
    for index, candidate in enumerate(candidates):
        if has_content:
            fits = _match(candidate, expected, stop, digests) is not None
        else:
            fits = candidate.is_symlink() or not candidate.is_file()
        if fits:
            return candidates.pop(index)
    return None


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
    are listed on their own for their size and digest. A listed name with a
    `?` can be another file's, so such an original is listed in any case."""
    listed = {item["path"] for item in items if "?" not in item["path"]}
    return sorted({item["source"] for item in items if _is_link(item)} - listed)


def source_pattern(source: str) -> str:
    """Names exactly one original for a listing: `pf:` keeps a name starting
    with `-` from being an option. A `?` may stand for a byte that is not
    UTF-8, so it matches any character."""
    if "?" not in source:
        return f"pf:{source}"
    return "re:^" + re.escape(source).replace(r"\?", ".") + "$"


def _sha256(path: Path, stop: threading.Event) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK_BYTES):
            if stop.is_set():
                raise ComparisonStopped
            digest.update(chunk)
    return digest.hexdigest()


def _printable(line: str) -> str:
    """A name that is not UTF-8 holds surrogates, which no report can carry."""
    return line.encode("utf-8", "replace").decode("utf-8")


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
        lines = [
            *(f"Not in the archive: {p}" for p in self.absent_paths),
            *(f"Missing after restore: {p}" for p in self.missing),
            *(f"Content differs from the archive: {p}" for p in self.mismatched),
        ]
        return [_printable(line) for line in lines]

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

    def problem_lines(self) -> list[str]:
        """The first problems, and how many more there are."""
        problems = self.problems
        lines = problems[:PROBLEM_LINES]
        if len(problems) > PROBLEM_LINES:
            lines.append(f"... and {len(problems) - PROBLEM_LINES} more")
        return lines


def compare_restored_probe_paths(
    items: list[dict],
    probe_paths: list[str],
    restore_dir: str | Path,
    masters: list[dict] | None = None,
    unmatched_patterns: list[str] | None = None,
    stop: threading.Event | None = None,
) -> ProbeComparison:
    """Compare the restored copy in `restore_dir` with the archive's listing
    of `probe_paths`. The listing is Borg's own selection, the same one the
    extract made, so every item in it is compared: directories recurse and
    pattern-style probes need no matching here. `masters` lists the
    originals of hard links that sit outside the probe paths;
    `unmatched_patterns` the pattern-style probes a listing of their own found
    nothing for (None: the probe is the only one, judged by `items`). Setting
    `stop` ends the comparison with ComparisonStopped."""
    stop = stop or threading.Event()
    root = Path(restore_dir).resolve()
    unlisted = _make_readable(root, stop)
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
    # Borg 1 can list two originals under one name.
    content: dict[str, list[dict]] = {}
    for item in [*items, *(masters or [])]:
        if item.get("sha256"):
            content.setdefault(item["path"], []).append(item)
    inside: dict[Path, bool] = {}

    def contained(path: Path) -> bool:
        # not through a restored symlink or `..` to a file elsewhere
        if path.parent not in inside:
            inside[path.parent] = path.parent.resolve().is_relative_to(root)
        return path == root or inside[path.parent]

    # Overlapping sources list one file twice: an equal item shares its path.
    # The change time tells it from another file listed alike.
    taken: dict[tuple, Path] = {}
    digests: dict[Path, str] = {}
    unplaced: list[dict] = []
    counted: set[str] = set()
    # Also where only the file with a real `?` was restored.
    for item in items:
        if "?" in item["path"]:
            unlisted.setdefault(item["path"], [])
    # Borg 2 lists such a path exactly: it is that item's alone.
    exact = {root / item["path"] for item in items} if unlisted else set()
    for path, candidates in unlisted.items():
        candidates[:] = [found for found in candidates if found not in exact]
        if contained(root / path) and os.path.lexists(root / path):
            candidates.insert(0, root / path)
    for item in items:
        if stop.is_set():
            raise ComparisonStopped
        path = item["path"]
        expected = content.get(item["source"], []) if _is_link(item) else [item]
        target = root / path
        if path in unlisted:
            key = tuple(
                item.get(k)
                for k in ("path", "type", "size", "sha256", "source", "isoctime")
            )
            if key not in taken:
                found = _take(unlisted[path], expected, stop, digests)
                if found is None:
                    unplaced.append(item)
                    continue
                taken[key] = found
            target = taken[key]
        elif not contained(target) or not os.path.lexists(target):
            result.missing.append(path)
            continue
        if not expected:
            # a hard link whose original is not in the archive's listing
            result.mismatched.append(path)
            continue
        if not expected[0].get("sha256"):
            continue  # a directory, link or device: present is all it can be
        match = _match(target, expected, stop, digests if path in unlisted else {})
        if str(target) not in counted:
            counted.add(str(target))
            result.files += 1
            result.bytes += int((match or expected[0]).get("size") or 0)
        if match is None:
            result.mismatched.append(path)
    # Only now, so that no file that another item matches is taken for these.
    for item in unplaced:
        path = item["path"]
        if not unlisted[path]:
            result.missing.append(path)
            continue
        unlisted[path].pop(0)
        result.files += 1
        result.bytes += int(item.get("size") or 0)
        result.mismatched.append(path)
    return result
