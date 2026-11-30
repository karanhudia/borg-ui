"""Full repository tools (spec 5.5 Full table, 5.6): prune, delete archives,
wipe, break a lock, remove, delete permanently.

Every call previews; only a confirmed call (or a routine one on a connection
that skips confirmations) changes anything.
"""

from __future__ import annotations

from pydantic import Field

from app.mcp import borg_routes, confirm, resolve
from app.mcp.client import LONG_TIMEOUT, ApiError
from app.mcp.confirm import Confirmable, done
from app.mcp.errors import render_error
from app.mcp.levels import Level
from app.mcp.registry import tool
from app.mcp.render import ToolResult, human_size, when
from app.mcp.tools._common import plural
from app.mcp.tools.jobs import estimate
from app.mcp.tools.operate import started
from app.mcp.tools.repositories import RETENTION_FIELDS, PruneArgs, prune_preview

REPOSITORY = Field(description="Repository id or exact name.", examples=["Photos"])
LISTED = 20


def full_retention(args) -> dict:
    """Every unit, as given or 0: the prune routes default a missing one to
    7d 4w 6m 1y, which is not what "keep 14 daily" means."""
    rules = {key: getattr(args, key) or 0 for key in RETENTION_FIELDS}
    rules["keep_within"] = args.keep_within or None
    return rules


class PruneRepositoryArgs(Confirmable, PruneArgs):
    repository: str = REPOSITORY


@tool(
    name="prune_repository",
    title="Prune old archives",
    description=(
        "Deletes the archives a retention policy does not keep. Units you leave "
        "out keep nothing. The first call shows what would go and gives a "
        "confirmation code; nothing is deleted until you call again with it. "
        "Compact afterwards to free the space."
    ),
    level=Level.FULL,
    routes=(
        "GET /api/repositories/",
        "POST /api/repositories/{repo_id}/prune/preview",
        "POST /api/repositories/{repo_id}/prune",
        "POST /api/v2/backup/prune",
        "GET /api/activity/recent",
    ),
    read_only=False,
    destructive=True,
    idempotent=False,
    confirm="routine",
)
async def prune_repository(ctx, args: PruneRepositoryArgs) -> ToolResult:
    rules = full_retention(args)
    if not any(rules.values()):
        return ToolResult(
            "A prune needs at least one rule, such as keep_daily 7 or keep_within "
            "2w. compare_retention shows the current policy.",
            is_error=True,
        )
    repo = await resolve.repository(ctx, args.repository, exact=True)
    text, preview = await prune_preview(ctx, repo, rules)
    gone = sorted(
        str(a.get("id") or a.get("name"))
        for a in preview.get("archives") or []
        if a.get("verdict") == "deleted"
    )
    if not gone:
        return ToolResult(
            f"Nothing to prune. *{repo['name']}* keeps every archive under this "
            "policy.",
            {"repository_id": repo["id"], "preview": preview},
        )
    pending = await confirm.gate(
        ctx,
        tool="prune_repository",
        args=args,
        binding={"repository": repo["id"], "deletes": gone},
        summary=text,
        routine=True,
    )
    if pending:
        return pending
    path, body = borg_routes.repository_prune(repo, rules)
    answer = await ctx.api.post(path, json=body) or {}
    took = await estimate(ctx, "prune", repository_id=repo["id"])
    return done(
        started(f"Prune of *{repo['name']}*", "prune", answer.get("job_id"), took),
        ctx,
    )


class DeleteArchivesArgs(Confirmable):
    repository: str = REPOSITORY
    archives: list[str] = Field(
        min_length=1,
        max_length=50,
        description='Archive ids or exact names, or "latest".',
        examples=[["photos-2026-11-01"]],
    )


@tool(
    name="delete_archives",
    title="Delete archives",
    description=(
        "Deletes archives from a repository. The first call lists them with "
        "their sizes and gives a confirmation code; nothing is deleted until "
        "you call again with it."
    ),
    level=Level.FULL,
    routes=(
        "GET /api/repositories/",
        "GET /api/repositories/{repo_id}/archives",
        "GET /api/repositories/{repo_id}/archives/live",
        "GET /api/v2/repositories/{repo_id}/archives/live",
        "DELETE /api/archives/{archive_id}",
        "DELETE /api/v2/archives/{archive_id}",
    ),
    read_only=False,
    destructive=True,
    idempotent=False,
    confirm="routine",
)
async def delete_archives(ctx, args: DeleteArchivesArgs) -> ToolResult:
    repo = await resolve.repository(ctx, args.repository, exact=True)
    found: list[dict] = []
    for ref in dict.fromkeys(args.archives):
        archive = await resolve.archive(ctx, repo, ref, exact=True)
        if archive not in found:
            found.append(archive)
    ctx.target = f"{plural(len(found), 'archive')} in {repo['name']}"
    total = sum(a.get("original_size") or 0 for a in found)
    lines = [
        f"Deleting {plural(len(found), 'archive')} from *{repo['name']}* "
        f"({human_size(total)} before deduplication):"
    ]
    lines += [f"- *{a['name']}* ({when(a.get('start'))})" for a in found[:LISTED]]
    if len(found) > LISTED:
        lines.append(f"- and {len(found) - LISTED} more")
    pending = await confirm.gate(
        ctx,
        tool="delete_archives",
        args=args,
        binding={
            "repository": repo["id"],
            "archives": sorted(str(a.get("borg_id") or a["id"]) for a in found),
        },
        summary="\n".join(lines),
        routine=True,
    )
    if pending:
        return pending
    jobs, refused = [], []
    for archive in found:
        path, params = borg_routes.archive_delete(repo, archive)
        try:
            answer = await ctx.api.delete(path, **params) or {}
        except ApiError as exc:
            refused.append((archive, render_error(exc, tool="delete_archives").text))
            continue
        jobs.append((archive, answer.get("job_id")))
    text = []
    if jobs:
        text.append(
            f"⏳ Deleting {plural(len(jobs), 'archive')} from *{repo['name']}*:"
        )
        text += [f"- *{a['name']}* (archive_delete {job})" for a, job in jobs]
    if refused:
        text += ["", f"✗ {plural(len(refused), 'delete')} did not start:"]
        text += [f"- *{a['name']}*: {reason}" for a, reason in refused]
    if jobs and repo.get("borg_version") == 2:
        text += ["", "Borg 2 frees the space at the next compact."]
    result = ToolResult(
        "\n".join(text),
        {
            "repository_id": repo["id"],
            "jobs": [{"archive": a["name"], "job_id": job} for a, job in jobs],
            "refused": [a["name"] for a, _ in refused],
        },
        is_error=not jobs,
    )
    return done(result, ctx)


class WipeArgs(Confirmable):
    repository: str = REPOSITORY
    compact: bool = Field(True, description="Compact afterwards to free the space.")


@tool(
    name="wipe_repository",
    title="Wipe all archives",
    description=(
        "Deletes every archive in a repository and keeps the repository itself. "
        "Always asks first: the first call shows what would go and gives a "
        "confirmation code."
    ),
    level=Level.FULL,
    routes=(
        "GET /api/repositories/",
        "POST /api/repositories/{repo_id}/wipe-preview",
        "POST /api/repositories/{repo_id}/wipe",
    ),
    read_only=False,
    destructive=True,
    idempotent=False,
    confirm="always",
)
async def wipe_repository(ctx, args: WipeArgs) -> ToolResult:
    repo = await resolve.repository(ctx, args.repository, exact=True)
    preview = await ctx.api.post(
        f"/api/repositories/{repo['id']}/wipe-preview",
        json={"run_compact": args.compact},
        timeout=LONG_TIMEOUT,
    )
    if preview.get("blocked"):
        return ToolResult(
            f"*{repo['name']}* cannot be wiped right now: "
            f"{preview.get('blocking_reason') or 'Borg UI refused the preview'}.",
            is_error=True,
        )
    count = preview.get("archive_count") or len(preview.get("archives") or [])
    protected = preview.get("protected_archives") or []
    lines = [
        f"Wiping *{repo['name']}* would delete all {plural(count, 'archive')} in it. "
        "The repository itself stays, empty. This cannot be undone."
    ]
    if protected:
        lines.append(f"⚠ {plural(len(protected), 'archive')} among them are protected.")
    if args.compact:
        lines.append("A compact runs afterwards to free the space.")
    pending = await confirm.gate(
        ctx,
        tool="wipe_repository",
        args=args,
        binding={
            "repository": repo["id"],
            "fingerprint": preview.get("archive_fingerprint"),
        },
        summary="\n".join(lines),
        routine=False,
    )
    if pending:
        return pending
    job = await ctx.api.post(
        f"/api/repositories/{repo['id']}/wipe",
        json={
            "preview_id": preview["id"],
            "preview_fingerprint": preview.get("archive_fingerprint"),
            "confirmation_phrase": f"WIPE {repo['name']}",
            "understood": True,
            "run_compact": args.compact,
        },
    )
    return done(
        ToolResult(
            f"⏳ Wiping *{repo['name']}* (wipe {job.get('id')}). "
            "list_running_jobs shows it while it runs.",
            {"repository_id": repo["id"], "wipe_job_id": job.get("id")},
        ),
        ctx,
    )


class RepositoryTarget(Confirmable):
    repository: str = REPOSITORY


SYSTEM_WARNING = (
    "⚠ Borg UI uses this repository to protect this machine and itself. "
    "Without it, that protection stops."
)


def _system(repo: dict) -> dict:
    """The query a system repository's delete routes need, sent only once
    the call is confirmed (phase 5 plan, open question 3)."""
    return {"confirm_system": True} if repo.get("system_role") else {}


def _about(repo: dict) -> str:
    size = repo.get("total_size") or "size unknown"
    return f"{plural(repo.get('archive_count') or 0, 'archive')}, {size}"


@tool(
    name="break_repository_lock",
    title="Break a repository lock",
    description=(
        "Removes a stale Borg lock from a repository, for when a crashed run "
        "left it locked. Refused while Borg UI shows a job running on it. "
        "Always asks first."
    ),
    level=Level.FULL,
    routes=(
        "GET /api/repositories/",
        "GET /api/activity/recent",
        "POST /api/repositories/{repo_id}/break-lock",
    ),
    read_only=False,
    destructive=True,
    idempotent=False,
    confirm="always",
)
async def break_repository_lock(ctx, args: RepositoryTarget) -> ToolResult:
    repo = await resolve.repository(ctx, args.repository, exact=True)
    running = [
        job
        for job in await ctx.api.get(
            "/api/activity/recent", status="running", repository_id=repo["id"]
        )
        or []
        if job.get("repository_id") == repo["id"]
    ]
    if running:
        job = running[0]
        return ToolResult(
            f"*{repo['name']}* has a {job.get('type') or 'job'} running (job "
            f"{job.get('id')}). Breaking the lock now could damage the repository. "
            "Cancel it or wait for it to finish first.",
            is_error=True,
        )
    pending = await confirm.gate(
        ctx,
        tool="break_repository_lock",
        args=args,
        binding={"repository": repo["id"]},
        summary=(
            f"Breaking the lock of *{repo['name']}* ({repo.get('path')}). Borg UI "
            "shows nothing running on it. Only do this if no Borg process on any "
            "machine is using the repository."
        ),
        routine=False,
    )
    if pending:
        return pending
    await ctx.api.post(f"/api/repositories/{repo['id']}/break-lock")
    return done(
        ToolResult(
            f"✓ Broke the lock of *{repo['name']}*.",
            {"repository_id": repo["id"]},
        ),
        ctx,
    )


@tool(
    name="remove_repository",
    title="Remove a repository from Borg UI",
    description=(
        "Removes a repository from Borg UI and keeps its data where it is, so "
        "it can be connected again. Always asks first."
    ),
    level=Level.FULL,
    routes=(
        "GET /api/repositories/",
        "GET /api/backup-plans/",
        "DELETE /api/repositories/{repo_id}",
    ),
    read_only=False,
    destructive=True,
    idempotent=False,
    confirm="always",
)
async def remove_repository(ctx, args: RepositoryTarget) -> ToolResult:
    repo = await resolve.repository(ctx, args.repository, exact=True)
    plans = (await ctx.api.get("/api/backup-plans/")).get("backup_plans") or []
    using = [
        plan["name"]
        for plan in plans
        if any(
            link.get("repository_id") == repo["id"]
            for link in plan.get("repositories") or []
        )
    ]
    lines = [
        f"Removes *{repo['name']}* ({_about(repo)}) from Borg UI. The data at "
        f"{repo.get('path')} stays, and you can connect it again later."
    ]
    if using:
        names = ", ".join(f"*{name}*" for name in using)
        lines.append(f"Backup plans that write to it stop using it: {names}.")
    if repo.get("system_role"):
        lines.append(SYSTEM_WARNING)
    pending = await confirm.gate(
        ctx,
        tool="remove_repository",
        args=args,
        binding={"repository": repo["id"], "path": repo.get("path")},
        summary="\n".join(lines),
        routine=False,
    )
    if pending:
        return pending
    await ctx.api.delete(f"/api/repositories/{repo['id']}", **_system(repo))
    return done(
        ToolResult(
            f"✓ Removed *{repo['name']}* from Borg UI. Its data is still at "
            f"{repo.get('path')}.",
            {"repository_id": repo["id"]},
        ),
        ctx,
    )


@tool(
    name="delete_repository_permanently",
    title="Delete a repository and its data",
    description=(
        "Deletes a repository's files and removes it from Borg UI. This cannot "
        "be undone. Always asks first."
    ),
    level=Level.FULL,
    routes=(
        "GET /api/repositories/",
        "POST /api/repositories/{repo_id}/permanent-delete",
    ),
    read_only=False,
    destructive=True,
    idempotent=False,
    confirm="always",
)
async def delete_repository_permanently(ctx, args: RepositoryTarget) -> ToolResult:
    repo = await resolve.repository(ctx, args.repository, exact=True)
    lines = [
        f"Deleting *{repo['name']}* deletes the repository's files at "
        f"{repo.get('path')} ({_about(repo)}) and removes it from Borg UI. "
        "It cannot be undone."
    ]
    if repo.get("system_role"):
        lines.append(SYSTEM_WARNING)
    pending = await confirm.gate(
        ctx,
        tool="delete_repository_permanently",
        args=args,
        binding={"repository": repo["id"], "path": repo.get("path")},
        summary="\n".join(lines),
        routine=False,
    )
    if pending:
        return pending
    await ctx.api.post(
        f"/api/repositories/{repo['id']}/permanent-delete",
        json={"confirmation_phrase": repo["name"], "understood": True},
        timeout=LONG_TIMEOUT,
        **_system(repo),
    )
    return done(
        ToolResult(
            f"✓ Deleted *{repo['name']}* and its data.",
            {"repository_id": repo["id"]},
        ),
        ctx,
    )
