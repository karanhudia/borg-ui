"""Guided prompts (spec 2026-11-14-mcp-server, 5.10).

Each prompt is one user message that walks the model through a flow with the
tools. A prompt is listed only for connections whose level has the tools it
needs to finish, the same rule as tools (5.2 rule 4).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import mcp.types as types

from app.mcp.levels import Level

ARGUMENT_LIMIT = 200


@dataclass(frozen=True)
class PromptSpec:
    name: str
    title: str
    description: str
    level: Level
    arguments: tuple[types.PromptArgument, ...]
    render: Callable[[dict[str, str]], str]


def _said(arguments: dict[str, str], key: str) -> str:
    value = " ".join(str(arguments.get(key) or "").split())[:ARGUMENT_LIMIT]
    return f'\n\nThe user said: "{value}"' if value else ""


def _arg(name: str, description: str) -> types.PromptArgument:
    return types.PromptArgument(name=name, description=description, required=False)


def _health_check(arguments: dict[str, str]) -> str:
    return """Check how my Borg UI backups are doing.

1. Call get_overview, then list_problems.
2. Look for repositories with no recent backup, failing checks or restore checks, and anything else list_problems raises.
3. Answer with a verdict of one or two lines first (all fine, or what needs a look), then one line per problem, worst first. Offer to dig into the worst one. Do not change anything."""


def _set_up_backup(arguments: dict[str, str]) -> str:
    return """Help me set up a backup in Borg UI as a backup plan.

1. Ask me, one question at a time, what to protect, where to keep it, how often, and how long to keep it. Never invent an answer I did not give.
2. To help me answer, use list_repositories for where it can go, browse_server_folders, list_ssh_connections, list_agents and discover_sources for what it can protect, and check_cron for a schedule.
3. If I need a new repository, create it with create_repository and tell me to save its passphrase from the link in the answer.
4. Then call create_backup_plan. If it says something is missing, ask me for it.
5. Finish with what the plan does and when it runs next.""" + _said(arguments, "what")


def _restore_a_file(arguments: dict[str, str]) -> str:
    return """Help me restore a file from my Borg UI backups.

1. Find it with search_files. If several files match, ask me which one.
2. Show its versions with get_file_history and ask which version I want.
3. Call preview_restore and show me what would be restored and where.
4. Restore with restore_files into a new or empty folder. Never restore over existing files.
5. Offer to wait for it with wait_for_job, then tell me where the file is.""" + _said(
        arguments, "file"
    )


def _free_up_space(arguments: dict[str, str]) -> str:
    return """Help me free up space in a Borg UI repository.

1. If I did not say which repository, ask, or use list_repositories to find the largest.
2. Show where the space goes with get_repository_space.
3. Compare retention policies with compare_retention and suggest one that fits.
4. Show what that would remove with preview_prune.
5. Only if this connection has prune_repository: prune after I agree, going through its confirmation, then offer compact_repository to free the space. Otherwise tell me the prune needs full access in Borg UI under Settings > MCP.""" + _said(
        arguments, "repository"
    )


def _why_did_it_fail(arguments: dict[str, str]) -> str:
    return """Find out why my last Borg UI job failed.

1. Find the latest failure with list_problems, or list_activity if that shows none.
2. Call explain_failure on it.
3. Tell me in plain words what went wrong and what I can do about it. If the cause is not clear from the log, say so instead of guessing."""


def _weekly_report(arguments: dict[str, str]) -> str:
    return """Give me a weekly report on my Borg UI backups.

1. Call list_activity for the last 7 days, then get_overview.
2. For the repositories that grew, call get_repository_space.
3. Report in four short parts: what ran, what failed, how much the repositories grew, and what to look at next. Keep it to what a person reads in a minute."""


PROMPTS: dict[str, PromptSpec] = {
    spec.name: spec
    for spec in (
        PromptSpec(
            "health-check",
            "Check my backups",
            "A quick look at every repository and a short verdict.",
            Level.READ,
            (),
            _health_check,
        ),
        PromptSpec(
            "set-up-backup",
            "Set up a backup",
            "Asks what to protect, where, how often and how long, then builds a backup plan.",
            Level.MANAGE,
            (_arg("what", "What to protect, in your words."),),
            _set_up_backup,
        ),
        PromptSpec(
            "restore-a-file",
            "Restore a file",
            "Finds a file across archives, previews it and restores it to a safe place.",
            Level.OPERATE,
            (_arg("file", "A file name or part of its path."),),
            _restore_a_file,
        ),
        PromptSpec(
            "free-up-space",
            "Free up space",
            "Shows where the space goes, compares retention and previews a prune.",
            Level.OPERATE,
            (_arg("repository", "The repository to look at."),),
            _free_up_space,
        ),
        PromptSpec(
            "why-did-it-fail",
            "Why did it fail?",
            "Picks the latest failure and explains what went wrong.",
            Level.READ,
            (),
            _why_did_it_fail,
        ),
        PromptSpec(
            "weekly-report",
            "Weekly report",
            "What ran, what failed, how much grew and what to look at.",
            Level.READ,
            (),
            _weekly_report,
        ),
    )
}


def prompts_for(level: Level) -> list[PromptSpec]:
    return [spec for spec in PROMPTS.values() if spec.level <= level]
