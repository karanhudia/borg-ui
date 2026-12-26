from __future__ import annotations

import base64
import codecs
import hashlib
import io
import json
import math
import os
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from agent.borg_ui_agent.backup import (
    _extract_environment,
    borg1_lock_wait_args,
    build_borg_env,
    ensure_borg2_repository_url,
    env_with_repository_port,
    job_borg_major,
    parse_borg_progress,
    progress_replaces_log_line,
)
from agent.borg_ui_agent.borg import is_warning_return_code
from agent.borg_ui_agent.borg_flags import parse_borg_flags
from agent.borg_ui_agent.children import track_child
from agent.borg_ui_agent.cancel import (
    CANCEL_POLL_SECONDS,
    KEEPALIVE_SECONDS,
    KILL_GROUP_AFTER_SECONDS,
    SELF_CANCELLING_JOB_KINDS,
    cancel_requested,
    finish_pipe_reads,
    kill_group_after_grace,
    kill_process_group,
    log_leftover_killed,
    start_cancel_poller,
    start_keepalive,
    start_leftover_watch,
)
from agent.borg_ui_agent.client import AgentClient
from agent.borg_ui_agent.compact_stats import TAIL_LINES, parse_compact_stats
from agent.borg_ui_agent.failure_report import FailureTail, failure_report
from agent.borg_ui_agent.pipes import (
    CountedPipe,
    bounded_binary_pipe,
    bounded_text_pipe,
    close_bounded_pipe,
)
from agent.borg_ui_agent.borg_arguments import (
    validate_operand,
    validate_repository_location,
)
from agent.borg_ui_agent.restore_probe import (
    ComparisonStopped,
    compare_restored_probe_paths,
    is_pattern,
    link_sources_to_resolve,
    parse_archive_items,
    source_pattern,
)


REPOSITORY_JOB_KINDS = {
    "repository.init",
    "repository.info",
    "repository.rinfo",
    "repository.archive_info",
    "repository.list_archives",
    "repository.delete_archive",
    "repository.delete_archives",
    "repository.break_lock",
    "repository.list_archive_contents",
    "repository.extract_archive_file",
    "repository.export_archive_tar",
    "repository.restore",
    "repository.restore_dry_run",
    "repository.key_export",
    "repository.check",
    "repository.prune",
    "repository.compact",
    "repository.rclone_sync",
    "repository.disk_usage",
    "repository.storage_usage",
    "repository.diff",
}

# Kinds whose stdout the server parses timestamps out of. These run under
# TZ=UTC so borg1's naive rendering is UTC wall clock; borg2 renders an
# explicit offset either way. Contents listings (browse) stay in the machine
# zone - their mtimes are relayed for display, not interpreted.
MACHINE_PARSED_JOB_KINDS = {
    "repository.info",
    "repository.rinfo",
    "repository.archive_info",
    "repository.list_archives",
    "repository.diff",
}

# Borg 2's repo-create takes the cipher, where the key is stored, and the id
# hash as separate options. The server sends the combined mode
# name it stores, so the agent translates it the same way the server does for
# its own repositories (app/core/borg2.py: BORG2_ENCRYPTION_FLAGS). The two are
# separate packages and share no imports, so the table is stated twice; a mode
# missing here is rejected up front with the mode name, mirroring the server —
# passing it to repo-create would fail with an argument-parsing error that
# does not name the actual problem. Without encryption the id hash is part of
# the mode name; `authenticated` is the sha256 variant. Borg 2 has no
# unencrypted modes, so `none` is refused by name rather than mapped to
# something else.
BORG2_ENCRYPTION_FLAGS = {
    "repokey-aes-ocb": ["--encryption", "aes256-ocb", "--key-location", "repokey"],
    "repokey-chacha20-poly1305": [
        "--encryption",
        "chacha20-poly1305",
        "--key-location",
        "repokey",
    ],
    "keyfile-aes-ocb": ["--encryption", "aes256-ocb", "--key-location", "keyfile"],
    "keyfile-chacha20-poly1305": [
        "--encryption",
        "chacha20-poly1305",
        "--key-location",
        "keyfile",
    ],
    "authenticated": ["--encryption", "authenticated-sha256"],
}

BORG2_REMOVED_ENCRYPTION_MODES = {
    "none": (
        "Borg 2 has no unencrypted repositories since 2.0.0b25; use "
        "'authenticated' (data is not encrypted, but protected by a key and "
        "its passphrase) or an encrypted mode"
    ),
}

# Kill a streaming extract only when no bytes have flowed for this long — a
# wedged borg, not a slow one. Idle (not an absolute cap) so a legitimately
# large/slow download is never truncated mid-transfer.
STREAM_EXTRACT_IDLE_SECONDS = 300

# A change listing prints a line per changed path and nothing while it
# compares unchanged ones, so stdout silence says nothing about a diff.
# Its bound is absolute instead: the server's budget from the payload
# (`timeout_seconds`), else an hour. A wedged borg looks like a healthy
# one comparing unchanged paths (the padding below keeps the upload
# alive either way), so the fallback is how long the repository may be
# held by a listing that never ends, not how long a listing may take: a
# longer one gets its budget from the server.
STREAM_DIFF_MAX_SECONDS = 3600

# While a stream runs, the job row on the server sees no activity: logs and
# the result arrive at the end, and the heartbeat only lists the job. The
# server reaps an in-flight job after 15 minutes without activity
# (app/services/agent_job_reaper.py), so the watchdog reports a progress
# keepalive this often. Well inside the reaper's window, and cheap.
STREAM_KEEPALIVE_SECONDS = 60

# A diff's upload carries no bytes while borg compares unchanged paths, and
# a reverse proxy in front of the server may cut a request body that is
# idle for a minute (nginx's proxy_read_timeout default). The diff stream
# is padded with a bare newline after this much silence; the server's
# parser of these lines (app/core/borg_diff.py) skips blank ones, and a
# consumer of this stream must keep doing so. Never for an extract: its
# bytes are the file.
STREAM_DIFF_PAD_IDLE_SECONDS = 30

# An archive content listing prints a line per path as it reads the
# archive, so a listing that prints nothing for this long is a wedged
# borg (a lock wait, a stalled store), not a slow one: it is ended and the
# job fails. Idle, not absolute, so a large archive is never cut short.
LISTING_IDLE_SECONDS = 300

# A Borg 2 listing of one path prints only the entries under it and reads
# past the others silently, so silence says nothing about it. Its bound is
# absolute instead, as a change listing's (`STREAM_DIFF_MAX_SECONDS`): the
# server's budget from the payload, else an hour.
LISTING_FILTERED_MAX_SECONDS = 3600

# Advertised to the server: a restore's `verify` of the kind `probe_hashes`
# compares the restored probe paths with the archive (#1753). An older agent
# answers "verified" to a kind it does not know.
RESTORE_PROBE_HASHES_CAPABILITY = "repository.restore.probe_hashes"

# A probe listing reads every chunk of the probe paths for their hashes, so it
# takes as long as their extract. Bounded by what the server waits for a job
# without progress (`_AGENT_OP_NO_PROGRESS_MAX_SECONDS`).
PROBE_LISTING_MAX_SECONDS = 6 * 3600
PROBE_KEEPALIVE_SECONDS = KEEPALIVE_SECONDS
# Hard-link originals named in one listing: a command line has a size limit.
PROBE_SOURCES_PER_LISTING = 200

# One archive's delete in a `repository.delete_archives` job gets what a
# `repository.delete_archive` job gets (`_execute_short_repository_operation`).
DELETE_ARCHIVE_TIMEOUT_SECONDS = 300

# The share of a warning's stderr a `repository.delete_archives` completion
# carries per archive; the full text is in the job log.
DELETE_WARNING_STDERR_MAX_CHARS = 2048


@dataclass(frozen=True)
class RepositoryOperationResult:
    job_id: int
    status: str
    return_code: Optional[int] = None
    message: str = ""


@dataclass(frozen=True)
class RepositoryOperationPayload:
    job_kind: str
    repository_path: str
    borg_version: int = 1
    borg_binary: Optional[str] = None
    remote_path: Optional[str] = None
    operation: dict[str, Any] | None = None
    environment: dict[str, str] | None = None

    @classmethod
    def from_job_payload(cls, payload: dict[str, Any]) -> "RepositoryOperationPayload":
        repository = payload.get("repository") or {}
        job_kind = str(payload.get("job_kind") or "")
        if job_kind not in REPOSITORY_JOB_KINDS:
            raise ValueError(f"unsupported repository job kind: {job_kind}")

        repository_path = repository.get("path") or payload.get("repository_path")
        if not isinstance(repository_path, str) or not repository_path.strip():
            raise ValueError("repository operation payload requires repository.path")
        validate_repository_location(repository_path)

        borg_version = job_borg_major(repository, payload)
        return cls(
            job_kind=job_kind,
            repository_path=repository_path.strip(),
            borg_version=borg_version,
            borg_binary=repository.get("borg_binary") or payload.get("borg_binary"),
            remote_path=repository.get("remote_path") or payload.get("remote_path"),
            operation=payload.get("operation") or {},
            environment=_extract_environment(payload, repository),
        )

    @property
    def borg_cmd(self) -> str:
        return self.borg_binary or ("borg2" if self.borg_version == 2 else "borg")

    def _base_borg1(self, subcommand: str) -> list[str]:
        cmd = [self.borg_cmd, *borg1_lock_wait_args(self.environment), subcommand]
        if self.remote_path:
            cmd.extend(["--remote-path", self.remote_path])
        return cmd

    def _base_borg2(self, subcommand: str) -> list[str]:
        ensure_borg2_repository_url(self.repository_path)
        # No --remote-path: Borg 2 has no such option, the remote Borg
        # command travels in BORG_REMOTE_PATH (`remote_path_env`).
        return [self.borg_cmd, "-r", self.repository_path, subcommand]

    def remote_path_env(self) -> dict[str, str]:
        if self.borg_version == 2 and self.remote_path:
            return {"BORG_REMOTE_PATH": self.remote_path}
        return {}

    def build_command(self, *, rclone_config_path: Optional[str] = None) -> list[str]:
        if self.job_kind == "repository.disk_usage":
            if not self.repository_path:
                raise ValueError("repository.disk_usage requires a repository path")
            from agent.borg_ui_agent import storage_usage

            return storage_usage.du_command(self.repository_path)[0]

        if self.job_kind == "repository.rclone_sync":
            rclone = _rclone_operation(self.operation)
            remote_name = _require_non_empty_string(
                rclone.get("remote_name"), "rclone remote_name"
            )
            remote_path = _require_non_empty_string(
                rclone.get("remote_path"), "rclone remote_path"
            )
            source_path = (
                str(rclone.get("source_path")).strip()
                if rclone.get("source_path")
                else self.repository_path
            )
            if not source_path:
                raise ValueError("repository.rclone_sync requires a source path")
            if not rclone_config_path:
                raise ValueError("repository.rclone_sync requires a rclone config path")
            return [
                "rclone",
                "--config",
                rclone_config_path,
                "sync",
                source_path,
                f"{remote_name}:{remote_path}",
                *_split_flags(rclone.get("extra_flags")),
            ]

        if self.job_kind == "repository.init":
            operation = self.operation or {}
            if not isinstance(operation, dict):
                raise ValueError("repository.init requires operation.encryption")
            encryption = operation.get("encryption")
            if not isinstance(encryption, str) or not encryption.strip():
                raise ValueError("repository.init requires operation.encryption")
            encryption = encryption.strip()
            if self.borg_version == 2:
                if encryption in BORG2_REMOVED_ENCRYPTION_MODES:
                    raise ValueError(BORG2_REMOVED_ENCRYPTION_MODES[encryption])
                encryption_flags = BORG2_ENCRYPTION_FLAGS.get(encryption)
                if encryption_flags is None:
                    raise ValueError(
                        f"unsupported Borg 2 encryption mode {encryption!r}; "
                        "expected one of " + ", ".join(BORG2_ENCRYPTION_FLAGS)
                    )
                return [
                    *self._base_borg2("repo-create"),
                    *encryption_flags,
                ]
            return [
                *self._base_borg1("init"),
                "--encryption",
                encryption,
                # Borg 2 creates missing parents on its own; Borg 1 needs asking.
                "--make-parent-dirs",
                self.repository_path,
            ]

        if self.job_kind == "repository.info":
            if self.borg_version == 2:
                return [*self._base_borg2("info"), "--json"]
            return [*self._base_borg1("info"), "--json", self.repository_path]

        if self.job_kind == "repository.rinfo":
            # Repository-level metadata (repository id, encryption). borg2 has a
            # dedicated repo-info; borg1 folds it into `info`.
            if self.borg_version == 2:
                return [*self._base_borg2("repo-info"), "--json"]
            return [*self._base_borg1("info"), "--json", self.repository_path]

        if self.job_kind == "repository.archive_info":
            archive = _operation_archive(self.operation, self.job_kind)
            if self.borg_version == 2:
                return [*self._base_borg2("info"), "--json", "--", archive]
            return [
                *self._base_borg1("info"),
                "--json",
                "--",
                f"{self.repository_path}::{archive}",
            ]

        if self.job_kind == "repository.delete_archive":
            return self.delete_archive_command(
                _operation_archive(self.operation, self.job_kind)
            )

        if self.job_kind == "repository.delete_archives":
            # One command per archive (`delete_archives_commands`); this is
            # the first, for the job's start line.
            return self.delete_archives_commands()[0][1]

        if self.job_kind == "repository.key_export":
            # Without a path both majors write the key to stdout, which the
            # job streams to the server's waiting download and nowhere else.
            if self.borg_version == 2:
                return [*self._base_borg2("key"), "export"]
            # The options after the full subcommand (`key export`), where
            # Borg 1 documents them, not between `key` and `export`.
            cmd = [
                self.borg_cmd,
                "key",
                "export",
                *borg1_lock_wait_args(self.environment),
            ]
            if self.remote_path:
                cmd.extend(["--remote-path", self.remote_path])
            return [*cmd, self.repository_path]

        if self.job_kind == "repository.break_lock":
            # Break a stale lock on the node (mirrors borg.break_lock /
            # borg2.break_lock). borg1 takes the repo positionally; borg2 has it
            # in the -r base.
            if self.borg_version == 2:
                return [*self._base_borg2("break-lock")]
            return [*self._base_borg1("break-lock"), self.repository_path]

        if self.job_kind == "repository.list_archives":
            if self.borg_version == 2:
                # A bare `repo-list --json` fills its default keys by reading
                # every archive's metadata, which borgstore serves as
                # whole-pack loads on remote repositories — listing N archives
                # can transfer N packs. Restricting the keys to what the
                # server reads (name, id, time) keeps the listing to the
                # archives directory entries; the --json output shape is
                # unchanged, borg just emits the requested keys.
                return [
                    *self._base_borg2("repo-list"),
                    "--json",
                    "--format",
                    "{name}{id}{time}",
                ]
            return [*self._base_borg1("list"), "--json", "--", self.repository_path]

        if self.job_kind == "repository.list_archive_contents":
            archive = _operation_archive(self.operation, self.job_kind)
            if self.borg_version == 2:
                cmd = [*self._base_borg2("list"), "--json-lines", "--", archive]
                path = (self.operation or {}).get("path")
                if isinstance(path, str) and path.strip():
                    validate_operand(path, "archive path", archive_path=True)
                    normalized_path = path.strip("/")
                    if normalized_path:
                        cmd.append(normalized_path)
                return cmd
            return [
                *self._base_borg1("list"),
                "--json-lines",
                "--",
                f"{self.repository_path}::{archive}",
            ]

        if self.job_kind == "repository.diff":
            # The change listing the server's history index parses
            # (app/services/operations/executors/history.py), built the way
            # the server builds it for its own repositories. Without a
            # predecessor the archive is the first of its series and gets
            # the full listing, whose entries all read as added.
            # `--` closes the options: an archive name is data, whatever it
            # begins with.
            archive = _operation_archive(self.operation, self.job_kind)
            predecessor = _operation_predecessor(self.operation)
            if self.borg_version == 2:
                if predecessor is None:
                    return [*self._base_borg2("list"), "--json-lines", "--", archive]
                return [
                    *self._base_borg2("diff"),
                    "--json-lines",
                    "--",
                    predecessor,
                    archive,
                ]
            if predecessor is None:
                return [
                    *self._base_borg1("list"),
                    "--json-lines",
                    "--",
                    f"{self.repository_path}::{archive}",
                ]
            return [
                *self._base_borg1("diff"),
                "--json-lines",
                "--",
                f"{self.repository_path}::{predecessor}",
                archive,
            ]

        if self.job_kind == "repository.extract_archive_file":
            archive = _operation_archive(self.operation, self.job_kind)
            file_path = _operation_file_path(self.operation, self.job_kind)
            if self.borg_version == 2:
                return [
                    *self._base_borg2("extract"),
                    "--stdout",
                    "--",
                    archive,
                    file_path,
                ]
            return [
                *self._base_borg1("extract"),
                "--stdout",
                "--",
                f"{self.repository_path}::{archive}",
                file_path,
            ]

        if self.job_kind == "repository.export_archive_tar":
            archive = _operation_archive(self.operation, self.job_kind)
            directory_path = _operation_directory_path(self.operation, self.job_kind)
            strip_components = _operation_strip_components(
                self.operation, self.job_kind
            )
            if self.borg_version == 2:
                cmd = [
                    *self._base_borg2("export-tar"),
                ]
                if strip_components:
                    cmd.extend(["--strip-components", str(strip_components)])
                return [*cmd, "--", archive, "-", directory_path]
            cmd = [
                *self._base_borg1("export-tar"),
            ]
            if strip_components:
                cmd.extend(["--strip-components", str(strip_components)])
            return [
                *cmd,
                "--",
                f"{self.repository_path}::{archive}",
                "-",
                directory_path,
            ]

        if self.job_kind == "repository.restore_dry_run":
            # The restore preview: the extract as the server's own preview
            # runs it (`--dry-run`, nothing written), so where the restore
            # would go does not matter. Borg still reads every chunk of the
            # selected paths, which is what the preview checks. `--` closes
            # the options before the archive: the archive and the paths
            # come from the request and are validated before command building.
            archive = _operation_archive(self.operation, self.job_kind)
            paths = _restore_paths(self.operation)
            if self.borg_version == 2:
                return [
                    *self._base_borg2("extract"),
                    "--dry-run",
                    "--",
                    archive,
                    *paths,
                ]
            return [
                *self._base_borg1("extract"),
                "--dry-run",
                "--",
                f"{self.repository_path}::{archive}",
                *paths,
            ]

        if self.job_kind == "repository.restore":
            archive = _operation_archive(self.operation, self.job_kind)
            operation = self.operation or {}
            paths = _restore_paths(operation)
            strip_components = _operation_strip_components(operation, self.job_kind)
            # Mirror BorgRouter.build_restore_extract_command so agent-side
            # restores behave identically to server-side ones. Borg only emits
            # JSON progress events when --progress is paired with --log-json, so
            # both borg versions get --progress here. A `--` separator guards
            # against user-supplied paths that start with "-".
            if self.borg_version == 2:
                cmd = [
                    *self._base_borg2("extract"),
                    "--progress",
                    "--log-json",
                    "--umask",
                    "0022",
                ]
                if _restores_into_existing_files(operation):
                    cmd.append("--continue")
                if strip_components:
                    cmd.extend(["--strip-components", str(strip_components)])
                cmd.extend(["--", archive])
                if paths:
                    cmd.extend(paths)
                return cmd
            cmd = [
                *self._base_borg1("extract"),
                "--progress",
                "--log-json",
                "--umask",
                "0022",
            ]
            if strip_components:
                cmd.extend(["--strip-components", str(strip_components)])
            cmd.extend(["--", f"{self.repository_path}::{archive}"])
            if paths:
                cmd.extend(paths)
            return cmd

        if self.job_kind == "repository.check":
            extra_flags = parse_borg_flags(
                _split_flags((self.operation or {}).get("check_extra_flags")),
                "check",
                self.borg_version,
            )
            max_duration = (self.operation or {}).get("max_duration")
            if self.borg_version == 2:
                cmd = [*self._base_borg2("check"), "--progress", "--log-json"]
            else:
                cmd = [*self._base_borg1("check"), "--progress", "--log-json"]
            if max_duration:
                cmd.extend(["--repository-only", "--max-duration", str(max_duration)])
            cmd.extend(extra_flags)
            if self.borg_version == 1:
                cmd.append(self.repository_path)
            return cmd

        if self.job_kind == "repository.compact":
            if self.borg_version == 2:
                # --stats: the only place Borg 2 reports repository-wide
                # statistics; parsed from the tail of the output into the
                # completion report (`_execute_streaming_repository_operation`).
                return [
                    *self._base_borg2("compact"),
                    "--stats",
                    "--progress",
                    "--verbose",
                    "--log-json",
                ]
            return [
                *self._base_borg1("compact"),
                "--progress",
                "--verbose",
                "--log-json",
                self.repository_path,
            ]

        if self.job_kind == "repository.prune":
            operation = self.operation or {}
            dry_run = bool(operation.get("dry_run", False))
            # Borg 2 prune has no --stats (Borg 1 does). Both versions spell
            # quarterly retention --keep-3monthly; borg 1.4 has no --keep-quarterly
            # (mirrors the server-side borg.py / borg2.py commands).
            keep_flags = [
                ("keep_hourly", "--keep-hourly"),
                ("keep_daily", "--keep-daily"),
                ("keep_weekly", "--keep-weekly"),
                ("keep_monthly", "--keep-monthly"),
                ("keep_quarterly", "--keep-3monthly"),
                ("keep_yearly", "--keep-yearly"),
            ]
            # --list names every removed archive; the server parses those
            # lines to drop the job records of pruned archives.
            if self.borg_version == 2:
                cmd = [
                    *self._base_borg2("prune"),
                    "--list",
                    "--progress",
                    "--show-rc",
                    "--log-json",
                ]
            else:
                # Borg 1 rejects --stats with --dry-run ("Ignoring --stats"
                # at WARNING level), so a dry run leaves it out, as the
                # server-side prune does.
                cmd = [
                    *self._base_borg1("prune"),
                    "--list",
                    "--progress",
                    *([] if dry_run else ["--stats"]),
                    "--show-rc",
                    "--log-json",
                ]
            for key, flag in keep_flags:
                value = operation.get(key)
                # Emit only positive retentions (matches server-side `> 0`);
                # `--keep-* 0` (or negative) is meaningless and clutters the
                # command.
                if value and int(value) > 0:
                    cmd.extend([flag, str(int(value))])
            keep_within = operation.get("keep_within")
            if keep_within is not None and str(keep_within).strip():
                # Borg 2 has no --keep-within (nor --keep-last): --keep takes
                # either form, a count or an interval like "1d". Borg 1 has
                # --keep-within.
                if self.borg_version == 2:
                    cmd.extend(["--keep", str(keep_within).strip()])
                else:
                    cmd.append(f"--keep-within={str(keep_within).strip()}")
            if dry_run:
                cmd.append("--dry-run")
            match_archives = operation.get("match_archives")
            if match_archives:
                # Limits the prune to one plan's archives (issue #1549): a
                # glob on Borg 1, an `-a` pattern on Borg 2.
                validate_operand(str(match_archives), "prune archive filter")
                if self.borg_version == 2:
                    cmd.extend(["-a", str(match_archives)])
                else:
                    cmd.extend(["--glob-archives", str(match_archives)])
            if self.borg_version == 1:
                cmd.append(self.repository_path)
            return cmd

        raise ValueError(f"unsupported repository job kind: {self.job_kind}")

    def archive_items_command(
        self, paths: list[str], *, content_hashes: bool = True
    ) -> list[str]:
        """The archive's own listing of `paths`, with each item's size and
        SHA-256 (mirrors BorgRouter.build_archive_items_command)."""
        archive = _operation_archive(self.operation, self.job_kind)
        flags = ["--json-lines"]
        if content_hashes:
            flags.extend(["--format", "{size}{sha256}{isoctime}"])
        if self.borg_version == 2:
            return [*self._base_borg2("list"), *flags, "--", archive, *paths]
        return [
            *self._base_borg1("list"),
            *flags,
            "--",
            f"{self.repository_path}::{archive}",
            *paths,
        ]

    def delete_archive_command(self, archive: str) -> list[str]:
        """Delete one archive. The server passes the exact selector (an
        `aid:<hex>` for a Borg 2 series, a unique name for Borg 1), so a
        series delete removes only the intended archive. No extra flags:
        mirrors borg.delete_archive / borg2.delete_archive. Space is
        reclaimed by a later compact."""
        validate_operand(archive, "archive selector")
        if self.borg_version == 2:
            return [*self._base_borg2("delete"), "--", archive]
        return [
            *self._base_borg1("delete"),
            "--",
            f"{self.repository_path}::{archive}",
        ]

    def delete_archives_commands(self) -> list[tuple[str, list[str]]]:
        """`repository.delete_archives`: each archive with its own delete,
        in the order the server named them. Borg 2's delete takes one
        archive, so both majors run one per archive."""
        return [
            (archive, self.delete_archive_command(archive))
            for archive in _operation_archives(self.operation, self.job_kind)
        ]


def _split_flags(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, str):
        return shlex.split(value)
    raise ValueError("repository operation flags must be a string or list")


def _require_non_empty_string(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"repository.rclone_sync requires {field_name}")
    return value.strip()


def _operation_timeout_seconds(operation: Any, default: float) -> float:
    """The server's budget for a job (`operation.timeout_seconds`), else
    `default`. Anything that is not a finite positive number (a missing or
    malformed payload, "inf", nan) falls back to the default so a stalled
    tool never runs without a deadline."""
    if not isinstance(operation, dict):
        return default
    raw = operation.get("timeout_seconds")
    if isinstance(raw, bool):
        return default
    try:
        value = float(raw or 0)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value > 0 else default


def _storage_usage_timeout(operation: Any) -> float:
    """The server's budget for a storage_usage job, else the measurement's
    own default."""
    return _operation_timeout_seconds(operation, 600.0)


def _rclone_operation(operation: dict[str, Any] | None) -> dict[str, Any]:
    rclone = (operation or {}).get("rclone")
    if not isinstance(rclone, dict):
        raise ValueError("repository.rclone_sync requires operation.rclone")
    return rclone


def _operation_archive(operation: dict[str, Any] | None, job_kind: str) -> str:
    if not isinstance(operation, dict):
        raise ValueError(f"{job_kind} requires operation.archive")
    archive = operation.get("archive")
    if not isinstance(archive, str) or not archive.strip():
        raise ValueError(f"{job_kind} requires operation.archive")
    return validate_operand(archive.strip(), "archive selector")


def _operation_archives(operation: dict[str, Any] | None, job_kind: str) -> list[str]:
    """The archives a `repository.delete_archives` job names: a non-empty
    list of selectors, each named once. Anything else is a payload error,
    never an empty run reported as done."""
    archives = operation.get("archives") if isinstance(operation, dict) else None
    if not isinstance(archives, list) or not archives:
        raise ValueError(f"{job_kind} requires a non-empty operation.archives list")
    selectors: list[str] = []
    for archive in archives:
        if not isinstance(archive, str) or not archive.strip():
            raise ValueError(f"{job_kind} requires every archive to be a name")
        selectors.append(validate_operand(archive.strip(), "archive selector"))
    if len(set(selectors)) != len(selectors):
        raise ValueError(f"{job_kind} names an archive twice")
    return selectors


def _operation_predecessor(operation: dict[str, Any] | None) -> Optional[str]:
    """The archive a diff runs against, or None for a full listing. The key
    must be present, `null` meaning the first archive of its series: a
    payload that lost the field would otherwise read as a full listing
    on top of an indexed predecessor, every path stored as added. An
    empty value is a payload error for the same reason."""
    if not isinstance(operation, dict) or "predecessor" not in operation:
        raise ValueError(
            "repository.diff requires operation.predecessor (null for a full listing)"
        )
    predecessor = operation.get("predecessor")
    if predecessor is None:
        return None
    if not isinstance(predecessor, str) or not predecessor.strip():
        raise ValueError("repository.diff requires a non-empty operation.predecessor")
    return validate_operand(predecessor.strip(), "archive selector")


def _operation_file_path(operation: dict[str, Any] | None, job_kind: str) -> str:
    if not isinstance(operation, dict):
        raise ValueError(f"{job_kind} requires operation.file_path")
    file_path = operation.get("file_path")
    if not isinstance(file_path, str) or not file_path.strip():
        raise ValueError(f"{job_kind} requires operation.file_path")
    normalized = file_path.strip().strip("/")
    if not normalized:
        raise ValueError(f"{job_kind} requires operation.file_path")
    return validate_operand(normalized, "archive path", archive_path=True)


def _operation_directory_path(operation: dict[str, Any] | None, job_kind: str) -> str:
    if not isinstance(operation, dict):
        raise ValueError(f"{job_kind} requires operation.directory_path")
    directory_path = operation.get("directory_path")
    if not isinstance(directory_path, str) or not directory_path.strip():
        raise ValueError(f"{job_kind} requires operation.directory_path")
    normalized = directory_path.strip().strip("/")
    if not normalized:
        raise ValueError(f"{job_kind} requires operation.directory_path")
    return validate_operand(normalized, "archive path", archive_path=True)


def _restore_paths(operation: dict[str, Any] | None) -> list[str]:
    paths = (operation or {}).get("paths")
    if paths is None:
        return []
    if not isinstance(paths, list):
        raise ValueError("repository.restore requires operation.paths to be a list")
    return [
        validate_operand(path, "restore path", archive_path=True)
        for path in paths
        if isinstance(path, str) and path.strip()
    ]


def _operation_strip_components(
    operation: dict[str, Any] | None, job_kind: str
) -> Optional[int]:
    value = (operation or {}).get("strip_components")
    if value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{job_kind} strip_components must be an integer") from exc
    return number if number > 0 else None


def _write_temp_rclone_config(payload: RepositoryOperationPayload) -> str:
    rclone = _rclone_operation(payload.operation)
    remote_name = _require_non_empty_string(rclone.get("remote_name"), "remote_name")
    config = rclone.get("config")
    if not isinstance(config, dict) or not config:
        raise ValueError("repository.rclone_sync requires rclone config")
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", prefix="borg-ui-rclone-", suffix=".conf", delete=False
    )
    path = Path(handle.name)
    try:
        try:
            handle.write(f"[{remote_name}]\n")
            for key, value in config.items():
                if value is None or not str(key).strip():
                    continue
                handle.write(f"{key} = {_stringify_config_value(value)}\n")
        finally:
            handle.close()
    except Exception:
        path.unlink(missing_ok=True)
        raise
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return str(path)


def _stringify_config_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"))
    return str(value)


def execute_repository_operation_job(
    job: dict[str, Any],
    client: AgentClient,
    *,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> RepositoryOperationResult:
    job_id = int(job["id"])
    rclone_config_path: Optional[str] = None
    delete_commands: list[tuple[str, list[str]]] = []
    try:
        payload = RepositoryOperationPayload.from_job_payload(job.get("payload") or {})
        with_stats = _reports_compact_stats(payload)
        try:
            if payload.job_kind == "repository.rclone_sync":
                rclone_config_path = _write_temp_rclone_config(payload)
                cmd = payload.build_command(rclone_config_path=rclone_config_path)
            elif payload.job_kind == "repository.delete_archives":
                delete_commands = payload.delete_archives_commands()
                cmd = delete_commands[0][1]
            else:
                cmd = payload.build_command()
        except Exception:
            _remove_temp_file(rclone_config_path)
            raise
    except (TypeError, ValueError) as exc:
        error_message = f"Invalid repository operation payload: {exc}"
        client.send_log(job_id, sequence=0, stream="stderr", message=error_message)
        client.fail_job(job_id, error_message=error_message)
        return RepositoryOperationResult(
            job_id=job_id, status="failed", message=error_message
        )

    env = build_borg_env(payload.environment)
    env.update(payload.remote_path_env())
    env_with_repository_port(env, payload.repository_path)
    if payload.job_kind in MACHINE_PARSED_JOB_KINDS:
        # The server parses timestamps out of these outputs; pin the render
        # zone so they come out UTC. Applied after the server-sent overrides:
        # the reported machine timezone is "UTC" on the same contract.
        env["TZ"] = "UTC"
    if with_stats:
        # Raw units print exact byte counts in the --stats lines instead of
        # the rounded human form, which follows whatever BORG_UNITS the
        # machine environment carries.
        env["BORG_UNITS"] = "raw"
    if payload.job_kind == "repository.init":
        # Repo creation must not touch the shared pack cache: borgstore
        # rejects an already-populated cache directory on create, and borg
        # misreports that as "repository already exists".
        env["BORG_STORE_CACHE"] = ""
    sequence = 0
    start_line = f"Starting {payload.job_kind}: {shlex.join(cmd)}"
    if delete_commands:
        start_line = (
            f"Starting {payload.job_kind}: {len(delete_commands)} archives, "
            f"one delete each, the first: {shlex.join(cmd)}"
        )
    client.send_log(job_id, sequence=sequence, stream="stdout", message=start_line)
    sequence += 1

    if payload.job_kind in SELF_CANCELLING_JOB_KINDS and cancel_requested(
        should_cancel
    ):
        # Cancelled between dispatch and start (the log above may have waited
        # on the server): a fast command (an archive delete) would be done
        # before the first poll, so it is not started.
        _remove_temp_file(rclone_config_path)
        client.cancel_job(job_id)
        return RepositoryOperationResult(
            job_id=job_id,
            status="canceled",
            message=f"{payload.job_kind} canceled before it started",
        )

    if payload.job_kind == "repository.delete_archive":
        # A write that holds the repository lock: a cancel has to end it.
        try:
            return _execute_short_repository_operation(
                job_id, payload, client, cmd, env, should_cancel=should_cancel
            )
        finally:
            _remove_temp_file(rclone_config_path)

    if payload.job_kind == "repository.delete_archives":
        try:
            return _execute_delete_archives(
                job_id,
                payload,
                client,
                delete_commands,
                env,
                initial_sequence=sequence,
                should_cancel=should_cancel,
            )
        finally:
            _remove_temp_file(rclone_config_path)

    if payload.job_kind == "repository.key_export":
        # The key reaches the server only as the artifact upload, which the
        # keyfile download relays from memory: never as a log line or in the
        # completion report, both of which the server stores.
        try:
            return _execute_streaming_artifact_operation(
                job_id,
                payload,
                client,
                cmd,
                env,
                should_cancel=should_cancel,
                idle_timeout_seconds=STREAM_EXTRACT_IDLE_SECONDS,
                keepalive_seconds=STREAM_KEEPALIVE_SECONDS,
            )
        finally:
            _remove_temp_file(rclone_config_path)

    if payload.job_kind in {
        "repository.info",
        "repository.rinfo",
        "repository.archive_info",
        "repository.list_archives",
        "repository.break_lock",
        "repository.disk_usage",
    }:
        try:
            return _execute_short_repository_operation(
                job_id, payload, client, cmd, env
            )
        finally:
            _remove_temp_file(rclone_config_path)

    if payload.job_kind == "repository.list_archive_contents":
        try:
            return _execute_limited_output_repository_operation(
                job_id, payload, client, cmd, env, should_cancel=should_cancel
            )
        finally:
            _remove_temp_file(rclone_config_path)

    if payload.job_kind == "repository.diff":
        # Always the artifact path: a change listing of a large archive runs
        # to tens of megabytes, which the WebSocket result must not carry.
        # The listing is worthless unless the server consumed it, so a
        # rejected upload fails the job. Borg reports a warning when it
        # could not read part of an archive; the listing it did produce is
        # still consumed, as the server's own history index does for rc 1
        # (the agent's warning set also covers Borg's modern codes).
        try:
            return _execute_streaming_artifact_operation(
                job_id,
                payload,
                client,
                cmd,
                env,
                should_cancel=should_cancel,
                warnings_ok=True,
                idle_timeout_seconds=None,
                max_duration_seconds=_operation_timeout_seconds(
                    payload.operation, STREAM_DIFF_MAX_SECONDS
                ),
                keepalive_seconds=STREAM_KEEPALIVE_SECONDS,
                pad_idle_seconds=STREAM_DIFF_PAD_IDLE_SECONDS,
                delivery_required=True,
            )
        finally:
            _remove_temp_file(rclone_config_path)

    if payload.job_kind in {
        "repository.extract_archive_file",
        "repository.export_archive_tar",
    }:
        try:
            return _execute_binary_output_repository_operation(
                job_id, payload, client, cmd, env, should_cancel=should_cancel
            )
        finally:
            _remove_temp_file(rclone_config_path)

    if payload.job_kind == "repository.restore":
        try:
            return _execute_restore_operation(
                job_id,
                payload,
                client,
                cmd,
                env,
                initial_sequence=sequence,
                should_cancel=should_cancel,
            )
        finally:
            _remove_temp_file(rclone_config_path)

    try:
        return _execute_streaming_repository_operation(
            job_id,
            payload,
            client,
            cmd,
            env,
            initial_sequence=sequence,
            should_cancel=should_cancel,
            compact_stats=with_stats,
            report_output=payload.job_kind == "repository.restore_dry_run",
        )
    finally:
        _remove_temp_file(rclone_config_path)


def _remove_temp_file(path: Optional[str]) -> None:
    if not path:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def _execute_short_repository_operation(
    job_id: int,
    payload: RepositoryOperationPayload,
    client: AgentClient,
    cmd: list[str],
    env: dict[str, str],
    *,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> RepositoryOperationResult:
    """Run a command that finishes within five minutes and report its
    captured output (`_run_captured`). With `should_cancel` a cancel poller
    ends it when the server cancels the job."""
    try:
        run = _run_captured(cmd, env, should_cancel, timeout=300)
        process = run.process
        if run.cancelled:
            client.cancel_job(job_id)
            return RepositoryOperationResult(
                job_id=job_id,
                status="canceled",
                return_code=process.returncode,
                message=f"{payload.job_kind} canceled",
            )
    except OSError as exc:
        error_message = f"Failed to start {payload.job_kind}: {exc}"
        client.send_log(job_id, sequence=1, stream="stderr", message=error_message)
        client.fail_job(job_id, error_message=error_message)
        return RepositoryOperationResult(
            job_id=job_id, status="failed", message=error_message
        )
    except subprocess.TimeoutExpired:
        error_message = f"{payload.job_kind} timed out"
        client.send_log(job_id, sequence=1, stream="stderr", message=error_message)
        client.fail_job(job_id, error_message=error_message)
        return RepositoryOperationResult(
            job_id=job_id, status="failed", message=error_message
        )

    if run.leftover_killed:
        # after the output's lines (1 and 2)
        log_leftover_killed(client, job_id, 3, payload.job_kind)
    if payload.job_kind in _STDOUT_IS_THE_ANSWER and (
        process.returncode == 0 or is_warning_return_code(process.returncode)
    ):
        if run.output_incomplete:
            return _fail_incomplete_output(
                client, job_id, payload.job_kind, process.returncode
            )
        if run.foreign_bytes:
            return _fail_grown_output(
                client, job_id, payload.job_kind, process.returncode, run.foreign_bytes
            )

    if payload.job_kind == "repository.disk_usage":
        from agent.borg_ui_agent import storage_usage

        process.stdout = storage_usage.du_output_in_bytes(process.stdout)

    succeeded = process.returncode == 0 or is_warning_return_code(process.returncode)
    parsed = _parse_json_output(process.stdout) if succeeded else None
    if parsed is not None and payload.job_kind in MACHINE_PARSED_JOB_KINDS:
        # The parsed output travels in the completion report; the log keeps
        # one line about it. A failed run, or output that did not parse,
        # keeps what Borg printed: the server builds its error message from
        # these lines.
        client.send_log(
            job_id,
            sequence=1,
            stream="stdout",
            message=_output_summary(payload.job_kind, process, parsed),
        )
    elif process.stdout:
        client.send_log(
            job_id, sequence=1, stream="stdout", message=process.stdout.rstrip()
        )
    if process.stderr:
        client.send_log(
            job_id, sequence=2, stream="stderr", message=process.stderr.rstrip()
        )

    if succeeded:
        # Warnings (rc 1 / 100-127) mean the operation ran through; the server
        # records completed_with_warnings from the return code, matching the
        # classification its own borg processes get.
        client.complete_job(
            job_id,
            result={
                "return_code": process.returncode,
                "command": cmd,
                "stdout": process.stdout,
                "stderr": process.stderr,
                "data": parsed,
            },
        )
        return RepositoryOperationResult(
            job_id=job_id,
            status="completed"
            if process.returncode == 0
            else "completed_with_warnings",
            return_code=process.returncode,
            message=f"{payload.job_kind} exited with code {process.returncode}",
        )

    error_message = f"{payload.job_kind} exited with code {process.returncode}"
    client.fail_job(
        job_id,
        error_message=error_message,
        return_code=process.returncode,
        # borg prints an argument error on stdout
        **failure_report(process.returncode, process.stderr or process.stdout or ""),
    )
    return RepositoryOperationResult(
        job_id=job_id,
        status="failed",
        return_code=process.returncode,
        message=error_message,
    )


# The short kinds whose stdout is what the server reads as the answer. A
# delete's or a lock break's output is only logged: bytes a process the
# command left behind wrote there do not change what the command did.
_STDOUT_IS_THE_ANSWER = frozenset(
    {
        "repository.info",
        "repository.rinfo",
        "repository.archive_info",
        "repository.list_archives",
        "repository.disk_usage",
    }
)


def _fail_grown_output(
    client: AgentClient,
    job_id: int,
    job_kind: str,
    return_code: int,
    foreign_bytes: int,
) -> RepositoryOperationResult:
    """Fail a job whose command succeeded but whose stdout grew after the
    command exited: a process it left behind wrote there, and what was read
    is not the command's answer alone."""
    error_message = (
        f"{job_kind} output is not borg's alone: {foreign_bytes} more bytes "
        f"arrived after borg exited with code {return_code}, from a process "
        "it left running"
    )
    client.fail_job(job_id, error_message=error_message, return_code=return_code)
    return RepositoryOperationResult(
        job_id=job_id,
        status="failed",
        return_code=return_code,
        message=error_message,
    )


def _fail_incomplete_output(
    client: AgentClient, job_id: int, job_kind: str, return_code: int
) -> RepositoryOperationResult:
    """Never report success when a pipe had to stop with unread bytes."""
    error_message = (
        f"{job_kind} output may be incomplete: the pipe remained readable "
        "after borg exited and its read deadline passed"
    )
    client.fail_job(job_id, error_message=error_message, return_code=return_code)
    return RepositoryOperationResult(
        job_id=job_id,
        status="failed",
        return_code=return_code,
        message=error_message,
    )


def _output_summary(
    job_kind: str, process: subprocess.CompletedProcess, parsed: Any
) -> str:
    """The log line that stands for a machine-parsed kind's JSON output."""
    archives = parsed.get("archives") if isinstance(parsed, dict) else None
    if job_kind == "repository.list_archives" and isinstance(archives, list):
        detail = f"{len(archives)} archives"
    else:
        detail = f"{len(process.stdout)} characters of JSON"
    name = job_kind.removeprefix("repository.")
    return f"{name}: {detail}, rc {process.returncode}"


@dataclass
class _CapturedRun:
    """What `_run_captured` returns: the finished process, as `subprocess.run`
    gives it, and what happened around it."""

    process: subprocess.CompletedProcess
    # a cancel ended the command
    cancelled: bool = False
    # stdout bytes read beyond what the command had written when it exited:
    # a process it left behind wrote them (`pipes.CountedPipe`)
    foreign_bytes: int = 0
    # `start_leftover_watch` ended what the command left running
    leftover_killed: bool = False
    # a read stopped with bytes still waiting (`CountedPipe.output_incomplete`)
    output_incomplete: bool = False


def _run_captured(
    cmd: list[str],
    env: dict[str, str],
    should_cancel: Optional[Callable[[], bool]] = None,
    *,
    timeout: float,
    text: bool = True,
) -> _CapturedRun:
    """`subprocess.run(capture_output=True, timeout=...)` for a Borg command
    that finishes in minutes, started in a session of its own.

    With `should_cancel`, a cancel poller ends the command when the job is
    cancelled. Once the command has exited, a process it left behind that
    still holds stdout or stderr is given `KILL_GROUP_AFTER_SECONDS` and then
    killed with what is left of its group (`start_leftover_watch`): the
    command's output and return code stand. What reached stdout after the
    exit is counted, not taken for the command's (`foreign_bytes`). A
    holder outside the group, which no group kill reaches, is not waited
    for: the reads end once the command's own bytes are read and the same
    grace has passed (`CountedPipe.give_up_reading`).

    `timeout` bounds the whole run, as for `subprocess.run`: once it passes
    with the command still running, the command is ended and
    `subprocess.TimeoutExpired` raised; the same once it passes while a
    pipe is still read after the exit. The reads stop then and the pipes
    are closed; the leftover watch goes on to the end of its grace."""
    deadline = time.monotonic() + timeout
    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": text,
        "env": env,
    }
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    process = subprocess.Popen(cmd, **popen_kwargs)
    track_child(process)

    pipes = {
        "stdout": CountedPipe.of(process.stdout) if process.stdout else None,
        "stderr": CountedPipe.of(process.stderr) if process.stderr else None,
    }
    read_grace = KILL_GROUP_AFTER_SECONDS + 2 * CANCEL_POLL_SECONDS
    for pipe in pipes.values():
        if pipe is not None:
            pipe.note_exit_of(process, give_up_after=read_grace)
    counted = pipes["stdout"]
    chunks: dict[str, list[Any]] = {"stdout": [], "stderr": []}
    stop_reading = threading.Event()
    # A read that failed (text the locale cannot decode) fails the run, as
    # it failed `subprocess.run`, instead of passing for empty output.
    read_errors: list[BaseException] = []

    def _read(name: str) -> None:
        pipe = pipes[name]
        if pipe is None:
            # No pipe to read by its descriptor (not posix, a stand-in):
            # read the stream to its end, as `subprocess.run` does.
            stream = getattr(process, name)
            if stream is not None:
                try:
                    chunks[name].append(stream.read())
                except BaseException as exc:  # noqa: BLE001 - raised below
                    read_errors.append(exc)
            return
        while not stop_reading.is_set():
            if not pipe.wait_readable(CANCEL_POLL_SECONDS):
                if pipe.stopped_early:
                    return
                continue
            data = pipe.read_ready(65536)
            if not data:
                return
            chunks[name].append(data)

    readers = [
        threading.Thread(target=_read, args=(name,), daemon=True)
        for name in ("stdout", "stderr")
    ]
    for thread in readers:
        thread.start()
    done = threading.Event()
    cancelled = _start_cancel_poller(process, should_cancel, done)
    # Set once the reads are done: until then the watch may end what the
    # command left in its group.
    reads_done = threading.Event()
    watch_ended = threading.Event()
    leftover_killed = start_leftover_watch(process, reads_done, watch_ended)

    def _end_the_rest_of_the_group() -> None:
        """For a run given up after the command exited: kill what is left
        of its group now rather than at the end of its grace, which `once`
        may not live to see. Only while the watch still runs: it has seen
        the group alive within a poll period, as its own kill has. Once it
        ended, it killed the group or saw it empty, and the id may be
        another group's by now."""
        if not watch_ended.is_set():
            kill_process_group(process)

    def _join_readers(until: float) -> bool:
        for thread in readers:
            thread.join(max(0.0, until - time.monotonic()))
        return not any(thread.is_alive() for thread in readers)

    def _give_up_reading() -> None:
        stop_reading.set()
        _join_readers(time.monotonic() + 2 * CANCEL_POLL_SECONDS + 1)
        if not any(thread.is_alive() for thread in readers):
            _close_pipes()

    def _close_pipes() -> None:
        for pipe in pipes.values():
            if pipe is not None:
                pipe.close()
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()

    try:
        try:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            _terminate_process(process)
            if not _join_readers(time.monotonic() + KILL_GROUP_AFTER_SECONDS):
                # A child that ignored SIGTERM may still hold the pipes.
                _end_the_rest_of_the_group()
                _join_readers(time.monotonic() + 5)
            reads_done.set()
            _give_up_reading()
            raise
        except BaseException:
            # Interrupted (Ctrl-C on `once`): the command runs in a session
            # of its own, out of the terminal's reach, and would go on
            # unsupervised, as `subprocess.run` never let it. What it
            # started and did not end with it goes too: no watch is left to
            # see to it.
            _terminate_process(process)
            kill_process_group(process)
            reads_done.set()
            _give_up_reading()
            raise
        try:
            joined = _join_readers(deadline)
        except BaseException:
            # Interrupted while a pipe is held after the exit.
            _end_the_rest_of_the_group()
            reads_done.set()
            _give_up_reading()
            raise
        if not joined:
            # A pipe is still held: by what is left of the group, whose
            # grace may not be over, or by a holder outside it, which no
            # group kill reaches.
            _end_the_rest_of_the_group()
            reads_done.set()
            _give_up_reading()
            raise subprocess.TimeoutExpired(cmd, timeout)
        try:
            # `reads_done` is set here, not by `finish_pipe_reads`: an
            # interrupt must find the watch as it was.
            finish_pipe_reads(
                process,
                threading.Event(),
                watch_ended,
                leftover_killed,
                stopped_early=any(
                    pipe is not None and pipe.stopped_early for pipe in pipes.values()
                ),
            )
        except BaseException:
            # Interrupted while the watch may still owe its kill.
            _end_the_rest_of_the_group()
            reads_done.set()
            _give_up_reading()
            raise
        reads_done.set()
    finally:
        done.set()

    try:
        if read_errors:
            raise read_errors[0]
        foreign_bytes = counted.read_after_exit() if counted is not None else 0
        stdout = _captured_output(
            chunks["stdout"],
            process.stdout,
            pipes["stdout"],
            text,
            own_bytes=counted.written_at_exit if foreign_bytes else None,
            cut_short=counted is not None and counted.stopped_early,
        )
        stderr_pipe = pipes["stderr"]
        stderr_foreign = stderr_pipe.read_after_exit() if stderr_pipe else 0
        stderr = _captured_output(
            chunks["stderr"],
            process.stderr,
            stderr_pipe,
            text,
            own_bytes=stderr_pipe.written_at_exit if stderr_foreign else None,
            cut_short=stderr_pipe is not None and stderr_pipe.stopped_early,
        )
    finally:
        _close_pipes()
    return _CapturedRun(
        process=subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr),
        cancelled=cancelled.is_set(),
        foreign_bytes=foreign_bytes,
        leftover_killed=leftover_killed.is_set(),
        output_incomplete=any(
            pipe is not None and pipe.output_incomplete for pipe in pipes.values()
        ),
    )


def _captured_output(
    chunks: list[Any],
    stream: Any,
    pipe: Optional[CountedPipe],
    text: bool,
    *,
    own_bytes: Optional[int] = None,
    cut_short: bool = False,
) -> Any:
    """One stream's captured output as `subprocess.run` gives it. Bytes read
    by the descriptor are decoded as the text stream would have (its
    encoding and errors, universal newlines); a decoding error is raised,
    as it was by `subprocess.run`.

    `own_bytes`: how much of the output is the command's; what follows came
    from a process it left behind, after its exit. That part is decoded
    with replacement: it is not the command's to fail on (a caller that
    takes stdout as its answer fails on it anyway, `foreign_bytes`).

    `cut_short`: the reads stopped after the grace (`CountedPipe.stopped_early`)
    rather than at the pipe's end; a character the output ends inside of
    was cut there, not written so."""
    if pipe is None:
        return chunks[0] if chunks else ("" if text else b"")
    data = b"".join(chunks)
    if not text:
        return data

    def _decode(part: bytes, errors: Optional[str]) -> str:
        return io.TextIOWrapper(
            io.BytesIO(part), encoding=stream.encoding, errors=errors
        ).read()

    if own_bytes is None or own_bytes >= len(data):
        if not cut_short:
            return _decode(data, stream.errors)
        own_bytes = len(data)
    own = data[:own_bytes]
    # A character cut at the exit's count or at the cutoff was not the
    # command's to end: it goes with what followed.
    decoder = codecs.getincrementaldecoder(stream.encoding)(stream.errors)
    decoder.decode(own, final=False)
    cut = len(decoder.getstate()[0])
    return _decode(own[: len(own) - cut], stream.errors) + _decode(
        data[len(own) - cut :], "replace"
    )


def _start_cancel_poller(
    process: subprocess.Popen,
    should_cancel: Optional[Callable[[], bool]],
    done: threading.Event,
) -> threading.Event:
    """`start_cancel_poller` ending the process group (`_terminate_process`)."""
    return start_cancel_poller(process, should_cancel, done, _terminate_process)


def _execute_limited_output_repository_operation(
    job_id: int,
    payload: RepositoryOperationPayload,
    client: AgentClient,
    cmd: list[str],
    env: dict[str, str],
    *,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> RepositoryOperationResult:
    """List an archive's contents (`repository.list_archive_contents`), up to
    the payload's line limit. A cancel poller ends Borg when the job is
    cancelled, and the job reports the cancel once Borg ended
    (SELF_CANCELLING_JOB_KINDS); a keepalive keeps the job alive on the
    server while Borg is silent; a listing silent for
    `LISTING_IDLE_SECONDS` is ended and fails."""
    max_lines = _operation_max_lines(payload.operation)
    try:
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=os.name == "posix",
        )
        track_child(process)
    except OSError as exc:
        error_message = f"Failed to start {payload.job_kind}: {exc}"
        client.send_log(job_id, sequence=1, stream="stderr", message=error_message)
        client.fail_job(job_id, error_message=error_message)
        return RepositoryOperationResult(
            job_id=job_id, status="failed", message=error_message
        )

    stdout_lines: list[str] = []
    line_count = 0
    line_count_exceeded = False
    return_code: int | None = None
    stderr_read = threading.Event()
    # The listing is stdout: counted, so that lines a process Borg left
    # behind wrote after Borg's exit are not taken for Borg's.
    read_grace = KILL_GROUP_AFTER_SECONDS + 2 * CANCEL_POLL_SECONDS
    stdout, counted = bounded_text_pipe(
        process.stdout, process, give_up_after=read_grace
    )
    stderr_stream, _stderr_counted = bounded_text_pipe(
        process.stderr, process, give_up_after=read_grace
    )
    started_at = time.monotonic()
    last_line_at = [started_at]
    # Taken around a line's timestamp and the idle verdict: a line recorded
    # before the verdict counts.
    activity = threading.Lock()
    timed_out = threading.Event()
    limit = _listing_limit(payload)
    # Set once Borg has been waited for: the cancel poller, the keepalive and
    # the deadline follow Borg itself, which may run on after it closed its
    # pipes. The leftover watch follows the reads (`stderr_read`).
    finished = threading.Event()

    def _watchdog() -> None:
        while not finished.wait(CANCEL_POLL_SECONDS):
            if process.poll() is not None:
                return
            with activity:
                since = last_line_at[0] if limit.idle else started_at
                if time.monotonic() - since < limit.seconds:
                    continue
                if process.poll() is not None:
                    return  # Borg's own end is its verdict
                timed_out.set()
            _terminate_process(process)
            # A child that ignored the SIGTERM may hold a pipe the worker
            # still reads.
            kill_group_after_grace(process, stderr_read)
            return

    threading.Thread(target=_watchdog, daemon=True).start()
    cancelled = _start_cancel_poller(process, should_cancel, finished)
    start_keepalive(process, client, job_id, finished, seconds=STREAM_KEEPALIVE_SECONDS)
    watch_ended = threading.Event()
    leftover_killed = start_leftover_watch(process, stderr_read, watch_ended)
    foreign_bytes = 0
    try:
        try:
            if stdout is not None:
                for line in stdout:
                    with activity:
                        last_line_at[0] = time.monotonic()
                    line_count += 1
                    if line_count > max_lines:
                        line_count_exceeded = True
                        return_code = _terminate_unwatched(process, stderr_read)
                        break
                    stdout_lines.append(line.rstrip("\n"))

            stderr = stderr_stream.read() if stderr_stream is not None else ""
        finally:
            finish_pipe_reads(
                process,
                stderr_read,
                watch_ended,
                leftover_killed,
                stopped_early=any(
                    pipe is not None and pipe.stopped_early
                    for pipe in (counted, _stderr_counted)
                ),
            )
        if return_code is None:
            return_code = process.wait()
        # Keep the descriptor open until the exit watcher has recorded its
        # byte count; closing it first can hide output from a leftover writer.
        if counted is not None:
            foreign_bytes = counted.read_after_exit()
    except BaseException:
        # Borg runs in a session of its own, out of the terminal's reach,
        # and must not run on unsupervised; nor must what it started.
        _terminate_process(process)
        kill_process_group(process)
        raise
    finally:
        finished.set()
        close_bounded_pipe(stdout, process.stdout, counted)
        close_bounded_pipe(stderr_stream, process.stderr, _stderr_counted)
    # A listing cut at its line limit was not read to its end.
    if cancelled.is_set():
        client.cancel_job(job_id)
        return RepositoryOperationResult(
            job_id=job_id,
            status="canceled",
            return_code=return_code,
            message=f"{payload.job_kind} canceled",
        )
    if timed_out.is_set():
        error_message = f"{payload.job_kind} timed out: {limit.reason()}"
        # What Borg said before it went silent (a connection or lock
        # message) explains the stall.
        if stderr:
            client.send_log(
                job_id, sequence=1, stream="stderr", message=stderr.rstrip()
            )
        client.send_log(job_id, sequence=2, stream="stderr", message=error_message)
        client.fail_job(
            job_id,
            error_message=error_message,
            return_code=return_code,
            **failure_report(return_code, stderr),
        )
        return RepositoryOperationResult(
            job_id=job_id,
            status="failed",
            return_code=return_code,
            message=error_message,
        )
    if leftover_killed.is_set():
        log_leftover_killed(client, job_id, 2, payload.job_kind)

    if any(
        pipe is not None and pipe.output_incomplete
        for pipe in (counted, _stderr_counted)
    ):
        return _fail_incomplete_output(client, job_id, payload.job_kind, return_code)

    result = {
        "return_code": return_code,
        "command": cmd,
        "stdout": "\n".join(stdout_lines),
        "stderr": stderr,
        "success": return_code == 0 and not line_count_exceeded,
        "line_count_exceeded": line_count_exceeded,
        "lines_read": line_count,
    }

    # Before the line limit: a line of the leftover process may be the one
    # that crossed it.
    if return_code == 0 and foreign_bytes:
        return _fail_grown_output(
            client, job_id, payload.job_kind, return_code, foreign_bytes
        )

    if line_count_exceeded:
        message = f"{payload.job_kind} exceeded max line count"
        client.send_log(job_id, sequence=1, stream="stderr", message=message)
        client.complete_job(job_id, result=result)
        return RepositoryOperationResult(
            job_id=job_id,
            status="completed",
            return_code=return_code,
            message=message,
        )

    if return_code == 0:
        client.complete_job(job_id, result=result)
        return RepositoryOperationResult(
            job_id=job_id,
            status="completed",
            return_code=return_code,
            message=f"{payload.job_kind} exited with code {return_code}",
        )

    if stderr:
        client.send_log(job_id, sequence=1, stream="stderr", message=stderr.rstrip())
    error_message = f"{payload.job_kind} exited with code {return_code}"
    client.fail_job(
        job_id,
        error_message=error_message,
        return_code=return_code,
        **failure_report(return_code, stderr),
    )
    return RepositoryOperationResult(
        job_id=job_id,
        status="failed",
        return_code=return_code,
        message=error_message,
    )


@dataclass(frozen=True)
class _ListingLimit:
    seconds: float
    # on the time since the last line, else on the time since the start
    idle: bool

    def reason(self) -> str:
        if self.idle:
            return f"no output for {self.seconds:g}s"
        return f"ran longer than {self.seconds:g}s"


def _listing_limit(payload: RepositoryOperationPayload) -> _ListingLimit:
    """An archive content listing's deadline. A full listing prints a line
    per entry, so silence means a wedged Borg (`LISTING_IDLE_SECONDS`). A
    Borg 2 listing of one path prints only the entries under it and reads
    the rest of the archive silently: its bound is absolute, the server's
    budget (`timeout_seconds`) or `LISTING_FILTERED_MAX_SECONDS`."""
    path = (payload.operation or {}).get("path")
    if payload.borg_version == 2 and isinstance(path, str) and path.strip().strip("/"):
        return _ListingLimit(
            _operation_timeout_seconds(payload.operation, LISTING_FILTERED_MAX_SECONDS),
            idle=False,
        )
    return _ListingLimit(LISTING_IDLE_SECONDS, idle=True)


def _operation_max_lines(operation: dict[str, Any] | None) -> int:
    value = (operation or {}).get("max_lines")
    try:
        max_lines = int(value)
    except (TypeError, ValueError):
        return 1_000_000
    return max(1, max_lines)


class _ActivityTrackingReader:
    """Wrap a readable stream and record when it last yielded data.

    Lets the streaming watchdog tell an actively-transferring extract (bytes
    flowing) from a wedged one (read blocked, no data) without capping the total
    duration, so legitimately large/slow downloads are never truncated.

    Reads go to the pipe's file descriptor directly (`CountedPipe`),
    unbuffered: the buffered `read(n)` of a Popen pipe blocks until it has
    n bytes, however long the command is silent after writing fewer, so
    its last bytes would wait for the pipe's end, which a process the
    command left behind can hold back. A sized read returns what the pipe
    has. Needs a real pipe (posix); elsewhere reads block as before.

    With `pad_idle_seconds`, a read that finds no data for that long returns
    a bare newline instead of blocking on, so the upload connection carries
    something while the command is silent. Only for line-oriented output
    whose consumer skips blank lines. Output is then passed on whole lines:
    the command flushes its output in blocks that can end inside a record,
    and a partial line is held back until its end arrives, so the padding
    never lands inside one. Padding is not counted as activity or as bytes
    read. A held-back partial line puts nothing on the wire and grows until
    its end arrives, so the output must be short lines, as borg's are.
    Without a real pipe there is no padding.
    """

    def __init__(self, stream: Any, *, pad_idle_seconds: Optional[float] = None):
        self._stream = stream
        self.last_activity = time.monotonic()
        self._bytes_read = 0
        self._pad_idle_seconds = pad_idle_seconds
        self._pending = b""
        self._pipe = CountedPipe.of(stream)

    @property
    def bytes_read(self) -> int:
        return self._bytes_read if self._pipe is None else self._pipe.bytes_read

    @property
    def stopped_early(self) -> bool:
        return self._pipe is not None and self._pipe.stopped_early

    @property
    def output_incomplete(self) -> bool:
        return self._pipe is not None and self._pipe.output_incomplete

    def note_exit_of(
        self, process: subprocess.Popen, *, give_up_after: Optional[float] = None
    ) -> None:
        """`CountedPipe.note_exit_of`; nothing without a real pipe."""
        if self._pipe is not None:
            self._pipe.note_exit_of(process, give_up_after=give_up_after)

    def read_after_exit(self) -> int:
        return 0 if self._pipe is None else self._pipe.read_after_exit()

    def read(self, *args: Any) -> bytes:
        if self._pipe is None:
            chunk = self._stream.read(*args)
            if chunk:
                self.last_activity = time.monotonic()
                self._bytes_read += len(chunk)
            return chunk
        if not (args and isinstance(args[0], int) and args[0] > 0):
            if self._pad_idle_seconds is not None:
                # A whole-output read would take one batch of lines for the
                # whole listing; the padded reader serves sized reads only.
                raise ValueError("padded reads need a size")
            return b"".join(iter(lambda: self.read(65536), b""))
        size = args[0]
        while True:
            if self._pipe.give_up_reading():
                tail, self._pending = self._pending, b""
                return tail
            if not self._pipe.wait_readable(self._pad_idle_seconds):
                if self._pipe.give_up_reading():
                    tail, self._pending = self._pending, b""
                    return tail
                return b"\n"
            data = self._pipe.read_ready(size)
            if not data:
                # End of output: the held-back tail goes out as it is, then
                # the empty read that ends the upload.
                tail, self._pending = self._pending, b""
                return tail
            self.last_activity = time.monotonic()
            if self._pad_idle_seconds is None:
                return data
            combined = self._pending + data
            cut = combined.rfind(b"\n")
            if cut < 0:
                self._pending = combined
                continue
            self._pending = combined[cut + 1 :]
            # May exceed `size`: whole lines only, and the held-back part of
            # a line joins the read that completes it. The upload's chunked
            # body loop takes what it gets.
            return combined[: cut + 1]

    def close(self) -> None:
        if self._pipe is not None:
            self._pipe.close()
        self._stream.close()


def _execute_streaming_artifact_operation(
    job_id: int,
    payload: RepositoryOperationPayload,
    client: AgentClient,
    cmd: list[str],
    env: dict[str, str],
    *,
    should_cancel: Optional[Callable[[], bool]] = None,
    warnings_ok: bool = False,
    idle_timeout_seconds: Optional[float],
    max_duration_seconds: Optional[float] = None,
    keepalive_seconds: Optional[float] = None,
    pad_idle_seconds: Optional[float] = None,
    delivery_required: bool = False,
) -> RepositoryOperationResult:
    """Stream a command's stdout straight to the server over HTTP.

    The output never enters the WebSocket, so it works at any size. stderr
    is drained on a thread so a full stderr pipe can't deadlock the stdout the
    upload is reading. A watchdog terminates borg if it wedges past a deadline,
    and a poller of `should_cancel` terminates it on cancellation, so a hung
    process can't pin this worker — terminating closes stdout, which unblocks
    the upload read below. A child of borg's that ignored the SIGTERM and
    keeps a pipe open goes with the process group
    `KILL_GROUP_AFTER_SECONDS` later, whoever sent it: the watchdog, the
    cancel poller, or this worker after a broken or refused upload.

    A process borg left behind when it exited by itself goes the same way
    (`start_leftover_watch`), and the job keeps borg's verdict: what borg
    wrote is uploaded whole before the kill. Only bytes that reached stdout
    after borg's exit, from that process, fail the job: the artifact would
    not be borg's output.

    The deadline is `idle_timeout_seconds` without stdout activity (an extract
    that stopped producing bytes is wedged), `max_duration_seconds` since the
    start (a diff is silent while it compares unchanged paths, so only an
    absolute bound tells a long one from a stuck one), or both; None disables
    that bound.

    `warnings_ok` completes the job on a Borg warning exit code as well: the
    output was streamed in full and the server decides what the warning
    means for it. An extract keeps failing on a warning, since a partially
    served file is not a download.

    `keepalive_seconds` reports an empty progress keepalive this often, so
    the server sees the job alive while nothing else reaches it; a
    keepalive that fails to send is dropped, never fatal.
    `pad_idle_seconds` keeps the upload connection itself carrying bytes
    while the command is silent (see `_ActivityTrackingReader`).

    `delivery_required` fails the job unless the server confirms the upload
    (`accepted: true`); it answers `false` when no consumer was registered
    for the job or it left mid-stream. A download's consumer is a person who
    may have closed the tab; a listing nobody consumed is a job that did not
    happen, and a `completed` row would read as a delivered one.

    The stream itself carries no end marker: a kill by the watchdog closes
    stdout and the server sees a clean end of stream, the same as a run that
    finished. Whether the bytes are the whole output is the job's terminal
    status, which lands after the upload; a consumer commits nothing before
    it has read that status.
    """
    try:
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "env": env,
        }
        if os.name == "posix":
            # Own session so the watchdog's process-group SIGTERM hits only borg.
            popen_kwargs["start_new_session"] = True
        process = subprocess.Popen(cmd, **popen_kwargs)
        track_child(process)
    except OSError as exc:
        error_message = f"Failed to start {payload.job_kind}: {exc}"
        client.send_log(job_id, sequence=1, stream="stderr", message=error_message)
        client.fail_job(job_id, error_message=error_message)
        return RepositoryOperationResult(
            job_id=job_id, status="failed", message=error_message
        )

    read_grace = KILL_GROUP_AFTER_SECONDS + 2 * CANCEL_POLL_SECONDS
    stderr_stream, _stderr_counted = bounded_binary_pipe(
        process.stderr, process, give_up_after=read_grace
    )
    stderr_chunks: list[bytes] = []

    def _drain_stderr() -> None:
        if stderr_stream is not None:
            stderr_chunks.append(stderr_stream.read())

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    timed_out = threading.Event()
    timeout_reason: list[str] = []
    watchdog_done = threading.Event()

    reader = _ActivityTrackingReader(process.stdout, pad_idle_seconds=pad_idle_seconds)
    started_at = time.monotonic()

    def _keepalive() -> None:
        # Its own thread: on the polling transport a send is an HTTP request
        # with retries, and a server that is down would otherwise hold the
        # watchdog (cancellation, deadline) for the length of those retries.
        # The session transport queues the message without blocking. A send
        # that fails is dropped; the next one is due a minute later.
        while not watchdog_done.wait(keepalive_seconds):
            if process.poll() is not None:
                return
            try:
                # No fields: the report is a sign of life, and every field
                # the progress schema offers is a backup statistic that
                # would be read as one.
                client.send_progress(job_id, {})
            except Exception:  # noqa: BLE001 - a keepalive is best effort
                pass

    def _watchdog() -> None:
        while not watchdog_done.wait(0.5):
            if process.poll() is not None:
                return
            now = time.monotonic()
            # Idle, not absolute: only kill borg once no bytes have flowed for
            # the timeout, so an actively-streaming large transfer is not cut off.
            if (
                idle_timeout_seconds is not None
                and now - reader.last_activity >= idle_timeout_seconds
            ):
                timeout_reason.append(f"no output for {idle_timeout_seconds:g}s")
                timed_out.set()
                _terminate_process(process)
                # As after a cancel: a child that ignored the SIGTERM may
                # hold stdout, which the upload is still reading, or stderr.
                kill_group_after_grace(process, watchdog_done)
                return
            if (
                max_duration_seconds is not None
                and now - started_at >= max_duration_seconds
            ):
                timeout_reason.append(f"ran longer than {max_duration_seconds:g}s")
                timed_out.set()
                _terminate_process(process)
                kill_group_after_grace(process, watchdog_done)
                return

    watchdog = threading.Thread(target=_watchdog, daemon=True)
    watchdog.start()
    # Its own thread, apart from the watchdog: on the polling transport the
    # check is a heartbeat request with retries, and the deadlines must not
    # wait for an unreachable server to answer it.
    cancelled = _start_cancel_poller(process, should_cancel, watchdog_done)
    if keepalive_seconds is not None:
        threading.Thread(target=_keepalive, daemon=True).start()
    # All of them stop looking once borg has exited; these two start there.
    reader.note_exit_of(process, give_up_after=read_grace)
    watch_ended = threading.Event()
    leftover_killed = start_leftover_watch(process, watchdog_done, watch_ended)

    upload_error: Optional[BaseException] = None
    upload_response: Any = None
    try:
        upload_response = client.upload_artifact(job_id, reader)
    except BaseException as exc:  # noqa: BLE001 - reported below
        upload_error = exc
        # A broken upload leaves nobody reading stdout. Closing the pipe
        # ends borg only at its next write, and a diff comparing unchanged
        # paths may not write for a long time; end it now instead.
        _terminate_unwatched(process, watchdog_done)
    finally:
        # Closing stdout makes borg see EPIPE and exit if the upload broke;
        # the reader's selector goes with it.
        try:
            reader.close()
        except OSError:
            pass

    delivered = isinstance(upload_response, dict) and (
        upload_response.get("accepted") is True
    )
    if delivery_required and not delivered and process.poll() is None:
        # The server ended the request without a consumer while borg is
        # still comparing: nothing will take the rest, so borg does not
        # run it (it would otherwise hold the repository until the
        # deadline, kept alive by the keepalives).
        _terminate_unwatched(process, watchdog_done)

    return_code = process.wait()
    # A child of Borg's that ignored SIGTERM, or one it left behind when it
    # exited, may still hold stderr; whoever ended Borg, or the leftover
    # watch, kills the group unless `watchdog_done` is set first.
    stderr_thread.join()
    close_bounded_pipe(stderr_stream, process.stderr, _stderr_counted)
    finish_pipe_reads(
        process,
        watchdog_done,
        watch_ended,
        leftover_killed,
        stopped_early=reader.stopped_early
        or (_stderr_counted is not None and _stderr_counted.stopped_early),
    )
    watchdog.join(timeout=5)
    # The keepalive and cancel-poller threads are not joined: a request in
    # flight may be waiting out an unreachable server's retries, and the
    # verdict must not wait for it. They end on their own, and a progress
    # report that lands after the verdict is refused by the server as a
    # report on a final job.
    stderr = b"".join(stderr_chunks).decode("utf-8", errors="replace")

    if cancelled.is_set():
        client.cancel_job(job_id)
        return RepositoryOperationResult(
            job_id=job_id,
            status="canceled",
            return_code=return_code,
            message=f"{payload.job_kind} canceled",
        )

    if timed_out.is_set():
        reason = timeout_reason[0] if timeout_reason else "deadline reached"
        if upload_error is not None:
            reason = f"{reason}; upload failed meanwhile: {upload_error}"
        if stderr:
            # Whatever borg said before it was ended is the operator's lead.
            client.send_log(
                job_id, sequence=1, stream="stderr", message=stderr.rstrip()
            )
        error_message = f"{payload.job_kind} stopped by the watchdog: {reason}"
        client.fail_job(
            job_id,
            error_message=error_message,
            return_code=return_code,
            **failure_report(return_code, stderr),
        )
        return RepositoryOperationResult(
            job_id=job_id,
            status="failed",
            return_code=return_code,
            message=error_message,
        )

    # Whatever the verdict from here on: the kill belongs to the job's log.
    if leftover_killed.is_set():
        log_leftover_killed(client, job_id, 2, payload.job_kind)

    if upload_error is not None:
        error_message = f"{payload.job_kind} artifact upload failed: {upload_error}"
        client.fail_job(
            job_id,
            error_message=error_message,
            return_code=return_code,
            **failure_report(return_code, stderr),
        )
        return RepositoryOperationResult(
            job_id=job_id,
            status="failed",
            return_code=return_code,
            message=error_message,
        )

    if delivery_required and not delivered:
        # The server answers 200 either way; only the body says whether a
        # consumer took the bytes, so anything but its explicit yes (a
        # bodyless answer from a proxy included) is not a delivery. Checked
        # before the exit code: a consumer that left mid-stream closes the
        # pipe and borg's EPIPE exit would otherwise name the wrong cause.
        # borg may have failed before writing a byte (a held lock, say): the
        # consumer gave up waiting, and its reason is on stderr.
        if stderr:
            client.send_log(
                job_id, sequence=1, stream="stderr", message=stderr.rstrip()
            )
        error_message = (
            f"{payload.job_kind} artifact not delivered: the server did not "
            f"confirm a consumer for it (borg exited with code {return_code})"
        )
        client.fail_job(
            job_id,
            error_message=error_message,
            return_code=return_code,
            **failure_report(return_code, stderr),
        )
        return RepositoryOperationResult(
            job_id=job_id,
            status="failed",
            return_code=return_code,
            message=error_message,
        )

    if reader.output_incomplete or (
        _stderr_counted is not None and _stderr_counted.output_incomplete
    ):
        return _fail_incomplete_output(client, job_id, payload.job_kind, return_code)

    if return_code == 0 or (warnings_ok and is_warning_return_code(return_code)):
        if return_code != 0 and stderr:
            client.send_log(
                job_id, sequence=1, stream="stderr", message=stderr.rstrip()
            )
        foreign_bytes = reader.read_after_exit()
        if foreign_bytes:
            error_message = (
                f"{payload.job_kind} artifact is not borg's output alone: "
                f"{foreign_bytes} more bytes arrived after borg exited with "
                f"code {return_code}, from a process it left running"
            )
            client.fail_job(
                job_id, error_message=error_message, return_code=return_code
            )
            return RepositoryOperationResult(
                job_id=job_id,
                status="failed",
                return_code=return_code,
                message=error_message,
            )
        client.complete_job(
            job_id,
            result={"return_code": return_code, "command": cmd, "artifact": True},
        )
        return RepositoryOperationResult(
            job_id=job_id,
            status="completed" if return_code == 0 else "completed_with_warnings",
            return_code=return_code,
            message=f"{payload.job_kind} exited with code {return_code}",
        )

    if stderr:
        client.send_log(job_id, sequence=1, stream="stderr", message=stderr.rstrip())
    error_message = f"{payload.job_kind} exited with code {return_code}"
    client.fail_job(
        job_id,
        error_message=error_message,
        return_code=return_code,
        **failure_report(return_code, stderr),
    )
    return RepositoryOperationResult(
        job_id=job_id,
        status="failed",
        return_code=return_code,
        message=error_message,
    )


def _execute_binary_output_repository_operation(
    job_id: int,
    payload: RepositoryOperationPayload,
    client: AgentClient,
    cmd: list[str],
    env: dict[str, str],
    *,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> RepositoryOperationResult:
    operation = payload.operation or {}
    if operation.get("delivery") == "artifact" and hasattr(client, "upload_artifact"):
        return _execute_streaming_artifact_operation(
            job_id,
            payload,
            client,
            cmd,
            env,
            should_cancel=should_cancel,
            idle_timeout_seconds=STREAM_EXTRACT_IDLE_SECONDS,
            keepalive_seconds=STREAM_KEEPALIVE_SECONDS,
        )

    try:
        # The session leaves the cancel report of this kind to the worker
        # (SELF_CANCELLING_JOB_KINDS): end Borg and report it.
        run = _run_captured(cmd, env, should_cancel, timeout=300, text=False)
        process = run.process
        if run.cancelled:
            client.cancel_job(job_id)
            return RepositoryOperationResult(
                job_id=job_id,
                status="canceled",
                return_code=process.returncode,
                message=f"{payload.job_kind} canceled",
            )
    except OSError as exc:
        error_message = f"Failed to start {payload.job_kind}: {exc}"
        client.send_log(job_id, sequence=1, stream="stderr", message=error_message)
        client.complete_job(
            job_id,
            result={
                "return_code": None,
                "command": cmd,
                "stdout": "",
                "stderr": error_message,
                "success": False,
            },
        )
        return RepositoryOperationResult(
            job_id=job_id, status="completed", message=error_message
        )
    except subprocess.TimeoutExpired:
        error_message = f"{payload.job_kind} timed out"
        client.send_log(job_id, sequence=1, stream="stderr", message=error_message)
        client.complete_job(
            job_id,
            result={
                "return_code": None,
                "command": cmd,
                "stdout": "",
                "stderr": error_message,
                "success": False,
            },
        )
        return RepositoryOperationResult(
            job_id=job_id, status="completed", message=error_message
        )

    if run.leftover_killed:
        # after the stderr line (1)
        log_leftover_killed(client, job_id, 2, payload.job_kind)
    if process.returncode == 0 and run.output_incomplete:
        # The file may lack Borg's own bytes.
        return _fail_incomplete_output(
            client, job_id, payload.job_kind, process.returncode
        )
    if process.returncode == 0 and run.foreign_bytes:
        # The file would carry them: not Borg's content.
        return _fail_grown_output(
            client, job_id, payload.job_kind, process.returncode, run.foreign_bytes
        )

    stderr = process.stderr.decode("utf-8", errors="replace")
    result = {
        "return_code": process.returncode,
        "command": cmd,
        "stdout": "",
        "stderr": stderr,
        "success": process.returncode == 0,
    }
    if process.returncode == 0:
        result["content_base64"] = base64.b64encode(process.stdout).decode("ascii")
        client.complete_job(job_id, result=result)
        return RepositoryOperationResult(
            job_id=job_id,
            status="completed",
            return_code=process.returncode,
            message=f"{payload.job_kind} exited with code {process.returncode}",
        )

    if stderr:
        client.send_log(job_id, sequence=1, stream="stderr", message=stderr.rstrip())
    client.complete_job(job_id, result=result)
    return RepositoryOperationResult(
        job_id=job_id,
        status="completed",
        return_code=process.returncode,
        message=f"{payload.job_kind} exited with code {process.returncode}",
    )


def _execute_streaming_repository_operation(
    job_id: int,
    payload: RepositoryOperationPayload,
    client: AgentClient,
    cmd: list[str],
    env: dict[str, str],
    *,
    initial_sequence: int,
    should_cancel: Optional[Callable[[], bool]],
    compact_stats: bool = False,
    report_output: bool = False,
) -> RepositoryOperationResult:
    """Run a Borg (or rclone) command to completion, streaming its output
    as log lines. `compact_stats`: the command is a Borg 2 `compact
    --stats`, whose statistics are parsed from the tail of the output into
    the completion report, and whose Borg warning exit code completes the
    job with warnings (`_warning_exit`). `report_output`: the completion
    report carries the last lines of the output as `output` (the restore
    preview's answer)."""
    try:
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "env": env,
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        process = subprocess.Popen(cmd, **popen_kwargs)
        track_child(process)
    except OSError as exc:
        error_message = f"Failed to start {payload.job_kind}: {exc}"
        client.send_log(
            job_id, sequence=initial_sequence, stream="stderr", message=error_message
        )
        client.fail_job(job_id, error_message=error_message)
        return RepositoryOperationResult(
            job_id=job_id, status="failed", message=error_message
        )

    sequence = initial_sequence
    # The last lines as Borg wrote them, for the compact statistics; and
    # the last plain lines, for a failure's report.
    tail: deque[str] = deque(maxlen=TAIL_LINES)
    failure_tail = FailureTail()
    done = threading.Event()
    # The per-line check below answers at once while output flows; the
    # poller reaches a Borg that prints nothing (a lock wait, a compact).
    cancelled = _start_cancel_poller(process, should_cancel, done)
    start_keepalive(process, client, job_id, done)
    # A process Borg left behind may hold the output open after Borg's
    # exit; the loop below would read on for as long as it lives.
    watch_ended = threading.Event()
    leftover_killed = start_leftover_watch(process, done, watch_ended)
    output, _counted = bounded_text_pipe(
        process.stdout,
        process,
        give_up_after=KILL_GROUP_AFTER_SECONDS + 2 * CANCEL_POLL_SECONDS,
    )
    try:
        if output is not None:
            for line in output:
                message = line.rstrip("\n")
                if compact_stats or report_output:
                    tail.append(message)
                failure_tail.append(message)
                progress = parse_borg_progress(message)
                if progress:
                    client.send_progress(job_id, progress)
                if not progress_replaces_log_line(progress):
                    client.send_log(
                        job_id, sequence=sequence, stream="stdout", message=message
                    )
                    sequence += 1
                if cancel_requested(should_cancel) and process.poll() is None:
                    # not once Borg ended on its own while the check ran (it
                    # may have asked the server): that run is its verdict
                    cancelled.set()
                    _terminate_process(process)
                    break
        return_code = process.wait()
    except BaseException:
        # A report that failed (the server unreachable) unwinds this worker;
        # Borg must not run on unsupervised, holding the repository.
        _terminate_process(process)
        raise
    finally:
        finish_pipe_reads(
            process,
            done,
            watch_ended,
            leftover_killed,
            stopped_early=_counted is not None and _counted.stopped_early,
        )
        close_bounded_pipe(output, process.stdout, _counted)

    if cancelled.is_set():
        client.cancel_job(job_id)
        return RepositoryOperationResult(
            job_id=job_id,
            status="canceled",
            return_code=return_code,
            message=f"{payload.job_kind} canceled",
        )

    if leftover_killed.is_set():
        log_leftover_killed(client, job_id, sequence, payload.job_kind)

    if _counted is not None and _counted.output_incomplete:
        return _fail_incomplete_output(client, job_id, payload.job_kind, return_code)

    if return_code == 0 or _warning_exit(payload, return_code):
        status = "completed" if return_code == 0 else "completed_with_warnings"
        result: dict[str, Any] = {
            "return_code": return_code,
            "command": cmd,
            "status": status,
        }
        if compact_stats:
            # The statistics ride with the completion report: the log lines
            # that carry them are queued behind it on the outbox, so the
            # server would otherwise have to wait for them.
            stats = parse_compact_stats(tail)
            if stats is not None:
                result["stats"] = stats
        if report_output:
            result["output"] = "\n".join(tail)
        client.complete_job(job_id, result=result)
        return RepositoryOperationResult(
            job_id=job_id,
            status=status,
            return_code=return_code,
            message=f"{payload.job_kind} exited with code {return_code}",
        )

    error_message = f"{payload.job_kind} exited with code {return_code}"
    client.fail_job(
        job_id,
        error_message=error_message,
        return_code=return_code,
        **failure_report(return_code, failure_tail.lines()),
    )
    return RepositoryOperationResult(
        job_id=job_id,
        status="failed",
        return_code=return_code,
        message=error_message,
    )


def _reports_compact_stats(payload: RepositoryOperationPayload) -> bool:
    """Whether this job is a Borg 2 compact, the one operation with
    repository statistics (Borg 1 compact has none)."""
    return payload.job_kind == "repository.compact" and payload.borg_version == 2


def _warning_exit(payload: RepositoryOperationPayload, return_code: int) -> bool:
    """Whether `return_code` is a Borg warning that still leaves this job a
    completion: a compact that warned ran through and printed its
    statistics, as the short and backup paths and the server classify it.
    The other streamed kinds keep failing on any non-zero exit as they did:
    `check` exits 1 for consistency errors found, which must not count as
    a repository checked; `prune` is left as it was until its warning
    semantics are settled with the server's; rclone has no warning range
    at all. A restore preview that warned (a path that matched nothing)
    ran through as well: the warning is its answer, which the server's own
    preview returns too."""
    if payload.job_kind not in {"repository.compact", "repository.restore_dry_run"}:
        return False
    return is_warning_return_code(return_code)


def _execute_delete_archives(
    job_id: int,
    payload: RepositoryOperationPayload,
    client: AgentClient,
    commands: list[tuple[str, list[str]]],
    env: dict[str, str],
    *,
    initial_sequence: int,
    should_cancel: Optional[Callable[[], bool]],
) -> RepositoryOperationResult:
    """Delete the named archives one after the other, each as a
    `repository.delete_archive` job would, in one job.

    A Borg warning is noted and the next archive follows. The first failure
    ends the job, and its report says how many archives were deleted before
    it (`deleted_archives`): the server tells a partial wipe from one that
    deleted nothing by it. A cancel ends the archive at hand and starts no
    other. Each archive's log line is the job's sign of life on the server.
    """
    count = len(commands)
    sequence = initial_sequence
    warnings: list[dict[str, Any]] = []
    first_warning_code = 0

    def canceled(deleted: int, return_code: Optional[int] = None):
        client.cancel_job(job_id)
        return RepositoryOperationResult(
            job_id=job_id,
            status="canceled",
            return_code=return_code,
            message=f"{payload.job_kind} canceled after {deleted} of {count} archives",
        )

    for deleted, (archive, cmd) in enumerate(commands):
        if cancel_requested(should_cancel):
            return canceled(deleted)
        return_code: Optional[int] = None
        stdout = stderr = ""
        reason: Optional[str] = None
        try:
            run = _run_captured(
                cmd, env, should_cancel, timeout=DELETE_ARCHIVE_TIMEOUT_SECONDS
            )
        except OSError as exc:
            reason = f"could not start: {exc}"
        except subprocess.TimeoutExpired:
            reason = f"timed out after {DELETE_ARCHIVE_TIMEOUT_SECONDS}s"
        else:
            process = run.process
            if run.cancelled:
                return canceled(deleted, process.returncode)
            if run.leftover_killed:
                log_leftover_killed(client, job_id, sequence, payload.job_kind)
                sequence += 1
            return_code = process.returncode
            stdout, stderr = process.stdout or "", process.stderr or ""
            for stream, text in (("stdout", stdout), ("stderr", stderr)):
                if text.strip():
                    client.send_log(
                        job_id, sequence=sequence, stream=stream, message=text.rstrip()
                    )
                    sequence += 1
            if return_code == 0 or is_warning_return_code(return_code):
                if return_code != 0:
                    first_warning_code = first_warning_code or return_code
                    warnings.append(
                        {
                            "archive": archive,
                            "return_code": return_code,
                            "stderr": stderr.strip()[-DELETE_WARNING_STDERR_MAX_CHARS:],
                        }
                    )
                client.send_log(
                    job_id,
                    sequence=sequence,
                    stream="stdout",
                    message=f"Deleted archive {archive} ({deleted + 1}/{count})",
                )
                sequence += 1
                continue
            reason = f"exited with code {return_code}"

        error_message = (
            f"{payload.job_kind}: deleting archive {archive} {reason}; "
            f"{deleted} of {count} archives were deleted"
        )
        client.send_log(
            job_id, sequence=sequence, stream="stderr", message=error_message
        )
        client.fail_job(
            job_id,
            error_message=error_message,
            return_code=return_code,
            deleted_archives=deleted,
            # borg prints an argument error on stdout
            **failure_report(return_code, stderr or stdout or reason or ""),
        )
        return RepositoryOperationResult(
            job_id=job_id,
            status="failed",
            return_code=return_code,
            message=error_message,
        )

    client.complete_job(
        job_id,
        result={
            # The first warning's code: the server records the job
            # completed_with_warnings from it, as for one archive's delete.
            "return_code": first_warning_code,
            "deleted_archives": count,
            "warnings": warnings,
        },
    )
    return RepositoryOperationResult(
        job_id=job_id,
        status="completed_with_warnings" if warnings else "completed",
        return_code=first_warning_code,
        message=f"{payload.job_kind} deleted {count} archives",
    )


def _restores_into_existing_files(operation: dict[str, Any]) -> bool:
    """Whether the restore was asked to write into what the destination
    holds (#1261) rather than to restore exactly into an empty directory."""
    target = operation.get("target")
    return isinstance(target, dict) and target.get("existing_files") == "continue"


def _restore_target_refusal(
    cmd: list[str], payload: RepositoryOperationPayload, target_dir: str
) -> str | None:
    """Why a Borg 2 restore into `target_dir` is refused, or None.

    Borg 2.0.0b25 refuses to extract into a directory that is not empty
    ("Extraction directory ... is not empty", exit 33), the original location
    and a fresh filesystem with its lost+found included. Its way around,
    --continue, skips a file that already has the archived type, mode, size
    and modification time, so a file damaged in place would stay damaged
    behind a restore that reports success. The agent passes the option only
    for a restore that asks for it (`target.existing_files`); any other is
    refused before Borg runs, with what to do. Borg 1 and an empty, missing
    or unreadable directory are left to Borg.
    """
    # the subcommand by its place in `_base_borg2`, not by the first word
    # that reads "extract": a repository or a binary may be named that
    subcommand = 3
    if payload.borg_version != 2 or cmd[subcommand : subcommand + 1] != ["extract"]:
        return None
    if _restores_into_existing_files(payload.operation or {}):
        return None
    try:
        with os.scandir(target_dir) as entries:
            occupied = next(entries, None) is not None
    except OSError:
        return None
    if not occupied:
        return None
    return (
        "Borg 2 does not restore into a directory that already holds files, "
        f"and {target_dir} is not empty. Choose an empty directory as the "
        "destination, or choose \u201cRestore into existing files\u201d in the "
        "restore dialog."
    )


def _resolve_restore_target(operation: dict[str, Any]) -> tuple[str, bool]:
    """Return (target_dir, is_temp) for a repository.restore job.

    `target.type == "temp"` extracts into a throwaway directory the agent owns
    and deletes afterwards (used by restore checks); otherwise it extracts into
    the given absolute path on the node (used by ad-hoc restores).
    """
    target = operation.get("target")
    if not isinstance(target, dict):
        raise ValueError("repository.restore requires operation.target")
    if target.get("type") == "temp":
        return tempfile.mkdtemp(prefix="borg-ui-restore-"), True
    path = target.get("path")
    if not isinstance(path, str) or not path.strip():
        raise ValueError("repository.restore requires operation.target.path")
    destination = Path(path.strip())
    # borg extract runs with cwd=destination, so a relative path would extract
    # into the agent service's working directory rather than the intended node
    # location. Require an absolute path.
    if not destination.is_absolute():
        raise ValueError("repository.restore operation.target.path must be absolute")
    destination.mkdir(parents=True, exist_ok=True)
    return str(destination), False


def _execute_restore_operation(
    job_id: int,
    payload: RepositoryOperationPayload,
    client: AgentClient,
    cmd: list[str],
    env: dict[str, str],
    *,
    initial_sequence: int,
    should_cancel: Optional[Callable[[], bool]],
) -> RepositoryOperationResult:
    """Run `borg extract` into a destination on the node, streaming progress.

    Extraction is relative to the working directory, so we run it with cwd set
    to the resolved target. Optionally verifies a restore check (its canary, or
    its probe paths against the archive) on the node afterwards and reports the
    verdict in the completion result; the server maps that verdict onto the
    RestoreCheckJob status.
    """
    operation = payload.operation or {}
    try:
        target_dir, is_temp = _resolve_restore_target(operation)
    except (OSError, ValueError) as exc:
        error_message = f"Failed to prepare restore destination: {exc}"
        client.send_log(
            job_id, sequence=initial_sequence, stream="stderr", message=error_message
        )
        client.fail_job(job_id, error_message=error_message)
        return RepositoryOperationResult(
            job_id=job_id, status="failed", message=error_message
        )

    refusal = _restore_target_refusal(cmd, payload, target_dir)
    if refusal:
        client.send_log(
            job_id, sequence=initial_sequence, stream="stderr", message=refusal
        )
        client.fail_job(job_id, error_message=refusal)
        return RepositoryOperationResult(
            job_id=job_id, status="failed", message=refusal
        )

    try:
        try:
            popen_kwargs: dict[str, Any] = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
                "env": env,
                "cwd": target_dir,
            }
            if os.name == "posix":
                popen_kwargs["start_new_session"] = True
            process = subprocess.Popen(cmd, **popen_kwargs)
            track_child(process)
        except OSError as exc:
            error_message = f"Failed to start {payload.job_kind}: {exc}"
            client.send_log(
                job_id,
                sequence=initial_sequence,
                stream="stderr",
                message=error_message,
            )
            client.fail_job(job_id, error_message=error_message)
            return RepositoryOperationResult(
                job_id=job_id, status="failed", message=error_message
            )

        sequence = initial_sequence
        failure_tail = FailureTail()
        done = threading.Event()
        # As in the streaming path: the poller reaches a silent extract.
        cancelled = _start_cancel_poller(process, should_cancel, done)
        start_keepalive(process, client, job_id, done)
        # As in the streaming path: a process Borg left behind.
        watch_ended = threading.Event()
        leftover_killed = start_leftover_watch(process, done, watch_ended)
        output, _counted = bounded_text_pipe(
            process.stdout,
            process,
            give_up_after=KILL_GROUP_AFTER_SECONDS + 2 * CANCEL_POLL_SECONDS,
        )
        try:
            if output is not None:
                for line in output:
                    message = line.rstrip("\n")
                    failure_tail.append(message)
                    progress = parse_borg_progress(message)
                    if progress:
                        client.send_progress(job_id, progress)
                    if not progress_replaces_log_line(progress):
                        client.send_log(
                            job_id,
                            sequence=sequence,
                            stream="stdout",
                            message=message,
                        )
                        sequence += 1
                    if cancel_requested(should_cancel) and process.poll() is None:
                        # not once Borg ended on its own while the check ran (it
                        # may have asked the server): that run is its verdict
                        cancelled.set()
                        _terminate_process(process)
                        break
            return_code = process.wait()
        except BaseException:
            # As in the streaming path: never leave Borg unsupervised.
            _terminate_process(process)
            raise
        finally:
            finish_pipe_reads(
                process,
                done,
                watch_ended,
                leftover_killed,
                stopped_early=_counted is not None and _counted.stopped_early,
            )
            close_bounded_pipe(output, process.stdout, _counted)

        if cancelled.is_set():
            client.cancel_job(job_id)
            return RepositoryOperationResult(
                job_id=job_id,
                status="canceled",
                return_code=return_code,
                message=f"{payload.job_kind} canceled",
            )

        if leftover_killed.is_set():
            log_leftover_killed(client, job_id, sequence, payload.job_kind)
            sequence += 1

        warning = is_warning_return_code(return_code)

        # A hard borg failure has no meaningful verification verdict.
        if return_code != 0 and not warning:
            error_message = f"{payload.job_kind} exited with code {return_code}"
            client.fail_job(
                job_id,
                error_message=error_message,
                return_code=return_code,
                **failure_report(return_code, failure_tail.lines()),
            )
            return RepositoryOperationResult(
                job_id=job_id,
                status="failed",
                return_code=return_code,
                message=error_message,
            )

        if _counted is not None and _counted.output_incomplete:
            return _fail_incomplete_output(
                client, job_id, payload.job_kind, return_code
            )

        result_payload: dict[str, Any] = {
            "return_code": return_code,
            "command": cmd,
            "status": "completed",
            "warning": warning,
        }
        verify_spec = operation.get("verify")
        if verify_spec:

            def log_line(message: str) -> None:
                nonlocal sequence
                client.send_log(
                    job_id, sequence=sequence, stream="stderr", message=message
                )
                sequence += 1

            def verify_probe_hashes(spec: dict[str, Any]) -> dict[str, Any]:
                if not is_temp:
                    # it changes the modes of what it reads
                    return {
                        "status": "failed",
                        "message": "Probe paths are only compared in a "
                        "temporary restore directory",
                    }
                return _verify_probe_hashes(
                    job_id,
                    payload,
                    client,
                    env,
                    target_dir,
                    spec,
                    log_line=log_line,
                    should_cancel=should_cancel,
                )

            try:
                verification = _verify_restore(
                    target_dir, verify_spec, verify_probe_hashes
                )
            except ComparisonStopped:
                client.cancel_job(job_id)
                return RepositoryOperationResult(
                    job_id=job_id,
                    status="canceled",
                    return_code=return_code,
                    message=f"{payload.job_kind} canceled",
                )
            result_payload["verification"] = verification
            if verification.get("status") != "verified":
                client.send_log(
                    job_id,
                    sequence=sequence,
                    stream="stderr",
                    message=verification.get(
                        "message", "restore verification did not pass"
                    ),
                )

        client.complete_job(job_id, result=result_payload)
        return RepositoryOperationResult(
            job_id=job_id,
            status="completed",
            return_code=return_code,
            message=f"{payload.job_kind} exited with code {return_code}",
        )
    finally:
        if is_temp:
            shutil.rmtree(target_dir, ignore_errors=True)


def _verify_restore(
    target_dir: str,
    verify_spec: Any,
    verify_probe_hashes: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    kind = verify_spec.get("kind") if isinstance(verify_spec, dict) else None
    if kind == "canary":
        return _verify_canary(target_dir, verify_spec)
    if kind == "probe_hashes":
        return verify_probe_hashes(verify_spec)
    # Unknown/absent verification: the extract itself succeeded, so treat as
    # verified rather than failing a restore that actually produced files.
    return {"status": "verified"}


class _ProbeListingFailed(Exception):
    """The archive's listing cannot be compared with; the message says why."""


def _verify_probe_hashes(
    job_id: int,
    payload: RepositoryOperationPayload,
    client: AgentClient,
    env: dict[str, str],
    target_dir: str,
    verify_spec: dict[str, Any],
    *,
    log_line: Callable[[str], None],
    should_cancel: Optional[Callable[[], bool]],
) -> dict[str, Any]:
    """Compare the restored probe paths with the archive's own listing of them
    (mirrors RestoreCheckService.execute_restore_check). Raises
    ComparisonStopped when the job is cancelled meanwhile."""
    done = threading.Event()
    cancelled = threading.Event()

    def _watch_cancel() -> None:
        while not done.wait(CANCEL_POLL_SECONDS):
            if cancel_requested(should_cancel):
                cancelled.set()
                return

    def _keep_alive() -> None:
        # Neither a listing nor the hashing reports anything on its own.
        while not done.wait(PROBE_KEEPALIVE_SECONDS):
            try:
                client.send_progress(job_id, {})
            except Exception:  # noqa: BLE001 - a keepalive is best effort
                pass

    def list_items(paths: list[str], *, content_hashes: bool = True) -> list[dict]:
        cmd = payload.archive_items_command(paths, content_hashes=content_hashes)
        try:
            run = _run_captured(
                cmd,
                env,
                cancelled.is_set,
                timeout=PROBE_LISTING_MAX_SECONDS,
                text=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            if isinstance(exc, OSError):
                reason = str(exc)
            else:
                reason = "timed out"
            raise _ProbeListingFailed(reason) from exc
        if cancelled.is_set():
            raise ComparisonStopped
        stderr = run.process.stderr.decode("utf-8", "replace").rstrip()
        if stderr:
            log_line(stderr)
        return_code = run.process.returncode
        if return_code != 0 and not is_warning_return_code(return_code):
            raise _ProbeListingFailed(f"exit code {return_code}")
        if run.output_incomplete or run.foreign_bytes:
            raise _ProbeListingFailed("its output is not complete or not Borg's alone")
        return parse_archive_items(run.process.stdout.decode("utf-8", "replace"))

    for target in (_watch_cancel, _keep_alive):
        threading.Thread(target=target, daemon=True).start()
    try:
        paths = _restore_paths(verify_spec)
        # Borg 1 gives the restore root the mode of an archived `.` directory.
        if stat.S_IMODE(os.stat(target_dir).st_mode) != 0o700:
            os.chmod(target_dir, 0o700)
        items = list_items(paths)
        masters: list[dict] = []
        # Borg 1 hard links whose original is outside the probe paths: the
        # original carries the size and digest.
        sources = [source_pattern(source) for source in link_sources_to_resolve(items)]
        for start in range(0, len(sources), PROBE_SOURCES_PER_LISTING):
            masters += list_items(sources[start : start + PROBE_SOURCES_PER_LISTING])
        # One listing cannot tell which pattern matched what: beside other
        # probes, each pattern is listed on its own.
        unmatched_patterns: Optional[list[str]] = None
        if len(paths) > 1:
            unmatched_patterns = [
                path
                for path in paths
                if is_pattern(path) and not list_items([path], content_hashes=False)
            ]
        comparison = compare_restored_probe_paths(
            items, paths, target_dir, masters, unmatched_patterns, cancelled
        )
    except _ProbeListingFailed as exc:
        return {
            "status": "failed",
            "message": f"Could not list the probe paths in the archive ({exc})",
        }
    except (OSError, ValueError) as exc:
        if cancelled.is_set():
            raise ComparisonStopped from exc
        return {
            "status": "failed",
            "message": f"Could not compare the probe paths with the archive: {exc}",
        }
    finally:
        done.set()
    if cancelled.is_set():
        raise ComparisonStopped
    if comparison.problems:
        return {
            "status": "failed",
            "message": comparison.failure_message(),
            "problems": comparison.problem_lines(),
            "summary": comparison.summary(),
        }
    return {"status": "verified", "summary": comparison.summary()}


def _verify_canary(target_dir: str, verify_spec: dict[str, Any]) -> dict[str, Any]:
    """Verify Borg UI restore-check canary files on the node.

    Data-driven mirror of app.services.restore_check_canary.verify_restored_canary:
    locate the manifest among the candidate archive-relative paths, then confirm
    each listed file's sha256 and size. The agent package cannot import app.*, so
    the logic is reproduced here but reads all expectations from the manifest.
    """
    # Resolve against the real restored root and reject any candidate/manifest
    # entry that escapes it (via "..") so verification can only ever read files
    # inside the just-restored tree, never arbitrary files on the agent.
    restore_root = Path(target_dir).resolve()
    manifest_path: Optional[Path] = None
    for candidate in verify_spec.get("manifest_candidates") or []:
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        candidate_path = (restore_root / candidate.strip().strip("/")).resolve()
        if not candidate_path.is_relative_to(restore_root):
            continue
        if candidate_path.is_file():
            manifest_path = candidate_path
            break

    if manifest_path is None:
        return {
            "status": "needs_backup",
            "message": (
                "The Borg UI canary file was not found in the latest archive. "
                "Run a backup while canary mode is enabled, then run this restore "
                "check again."
            ),
        }

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"status": "failed", "message": f"Could not read canary manifest: {exc}"}

    base_dir = manifest_path.parent.parent
    verified_files: list[str] = []
    for entry in manifest.get("files", []):
        if not isinstance(entry, dict):
            continue
        relative_path = entry.get("path")
        if not isinstance(relative_path, str):
            continue
        target = (base_dir / relative_path).resolve()
        if not target.is_relative_to(restore_root):
            return {
                "status": "failed",
                "message": f"Canary path escapes restore root: {relative_path}",
            }
        if not target.is_file():
            return {
                "status": "failed",
                "message": f"Canary file missing after restore: {relative_path}",
            }
        content = target.read_bytes()
        if hashlib.sha256(content).hexdigest() != entry.get("sha256"):
            return {
                "status": "failed",
                "message": f"Canary hash mismatch for {relative_path}",
            }
        if len(content) != entry.get("size"):
            return {
                "status": "failed",
                "message": f"Canary size mismatch for {relative_path}",
            }
        verified_files.append(relative_path)

    return {"status": "verified", "verified_files": verified_files}


def _parse_json_output(stdout: str) -> Any:
    if not stdout.strip():
        return None
    try:
        return json.loads(stdout)
    except json.JSONDecodeError:
        return None


def _terminate_process(process: subprocess.Popen) -> int | None:
    if process.poll() is not None:
        return process.returncode
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        else:
            process.terminate()
        return process.wait(timeout=10)
    except Exception:
        try:
            process.kill()
        except Exception:
            return process.poll()
        return process.wait(timeout=10)


def _terminate_unwatched(
    process: subprocess.Popen, done: threading.Event
) -> int | None:
    """`_terminate_process` from a worker that no poller or watchdog follows
    and that goes on to read a pipe to its end: a child that ignored the
    SIGTERM may hold that pipe, so the group is killed unless `done` is set
    `KILL_GROUP_AFTER_SECONDS` later. A process found already ended was not
    ended here: what it left behind is the caller's leftover watch's
    (`start_leftover_watch`). One that ends between that look and the
    SIGTERM counts as ended here (`kill_group_after_grace`)."""
    if process.poll() is not None:
        return process.returncode
    return_code = _terminate_process(process)
    threading.Thread(
        target=kill_group_after_grace, args=(process, done), daemon=True
    ).start()
    return return_code


def execute_storage_usage_job(
    job: dict[str, Any],
    client: AgentClient,
    *,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> RepositoryOperationResult:
    """`repository.storage_usage`: measure a Borg 2 repository read-only and
    report one JSON object (bytes, objects, source); see storage_usage.py."""
    from agent.borg_ui_agent import storage_usage

    job_id = int(job["id"])
    try:
        payload = RepositoryOperationPayload.from_job_payload(job.get("payload") or {})
    except (TypeError, ValueError) as exc:
        error_message = f"Invalid repository operation payload: {exc}"
        client.send_log(job_id, sequence=0, stream="stderr", message=error_message)
        client.fail_job(job_id, error_message=error_message)
        return RepositoryOperationResult(
            job_id=job_id, status="failed", message=error_message
        )
    env = build_borg_env(payload.environment)
    env_with_repository_port(env, payload.repository_path)
    if payload.remote_path:
        # The index step runs through Borg's Python API, where the remote
        # path travels in the environment: the payload's value must win over
        # an inherited one.
        env["BORG_REMOTE_PATH"] = payload.remote_path
    # The server stops waiting after its info timeout; a measurement that
    # outlives it would hold the job open and refuse the next refresh.
    timeout = _storage_usage_timeout(payload.operation)
    try:
        data = storage_usage.measure(
            payload.repository_path,
            borg_version=payload.borg_version,
            borg_binary=payload.borg_cmd,
            env=env,
            timeout=timeout,
            should_cancel=should_cancel,
        )
    except storage_usage.Cancelled:
        client.cancel_job(job_id)
        return RepositoryOperationResult(
            job_id=job_id, status="canceled", message=f"{payload.job_kind} canceled"
        )
    except Exception as exc:
        error_message = f"storage usage failed: {exc}"
        client.send_log(job_id, sequence=0, stream="stderr", message=error_message)
        client.fail_job(job_id, error_message=error_message)
        return RepositoryOperationResult(
            job_id=job_id, status="failed", message=error_message
        )
    stdout = json.dumps(data)
    client.send_log(job_id, sequence=1, stream="stdout", message=stdout)
    client.complete_job(
        job_id,
        result={
            "return_code": 0,
            "command": ["repository.storage_usage"],
            "stdout": stdout,
            "stderr": "",
            "data": data,
        },
    )
    return RepositoryOperationResult(job_id=job_id, status="completed", return_code=0)
