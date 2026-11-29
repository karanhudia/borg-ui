"""Restore tools (spec 5.5, phase 3): preview, and restore to a new place.

At operate the destination must be empty or not exist yet, checked once
before the restore starts (Borg 2 also refuses existing files while it
extracts; Borg 1 does not). restore_files_overwrite (full, phase 5) writes
over existing files after a confirmed preview.
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.mcp import borg_routes, confirm, resolve
from app.mcp.client import LONG_TIMEOUT, ApiError
from app.mcp.confirm import Confirmable
from app.mcp.levels import Level
from app.mcp.registry import tool
from app.mcp.render import ToolResult
from app.mcp.tools.jobs import estimate
from app.mcp.tools.operate import started

PREVIEW_SHOWN = 50
SERVER_BROWSE = "/api/filesystem/browse"


class RestoreTarget(BaseModel):
    repository: str = Field(description="Repository name or id.", examples=["Photos"])
    archive: str = Field(
        description='Archive name or id, or "latest".', examples=["latest"]
    )
    paths: list[str] = Field(
        min_length=1,
        description="Paths inside the archive to restore, as browse_archive shows them.",
        examples=[["home/alex/notes"]],
    )


async def _target(ctx, args: RestoreTarget) -> tuple[dict, dict]:
    repo = await resolve.repository(ctx, args.repository)
    archive = await resolve.archive(ctx, repo, args.archive)
    return repo, archive


@tool(
    name="preview_restore",
    title="Preview a restore",
    description=(
        "Shows which files restoring these paths from an archive would write, "
        "from Borg's own dry run. Nothing is written."
    ),
    level=Level.OPERATE,
    routes=(
        "GET /api/repositories/",
        "GET /api/repositories/{repo_id}/archives",
        "POST /api/restore/preview",
    ),
    read_only=False,
)
async def preview_restore(ctx, args: RestoreTarget) -> ToolResult:
    repo, archive = await _target(ctx, args)
    answer = await ctx.api.post(
        "/api/restore/preview",
        json={
            "repository": repo["path"],
            "repository_id": repo["id"],
            "archive": borg_routes.restore_archive(repo, archive),
            "paths": args.paths,
            "destination": "",
        },
        timeout=LONG_TIMEOUT,
    )
    lines = [
        line for line in (answer.get("preview") or "").splitlines() if line.strip()
    ]
    what = ", ".join(args.paths)
    text = [
        f"Restoring {what} from *{archive['name']}* would write {len(lines)} "
        f"{'entry' if len(lines) == 1 else 'entries'}."
    ]
    if lines:
        text += ["", "```", *lines[:PREVIEW_SHOWN], "```"]
        if len(lines) > PREVIEW_SHOWN:
            text.append(f"and {len(lines) - PREVIEW_SHOWN} more.")
    text += ["", "Nothing was written."]
    return ToolResult(
        "\n".join(text),
        {"archive": archive["name"], "count": len(lines), "entries": lines[:200]},
    )


class RestoreArgs(RestoreTarget):
    destination: str = Field(
        description="Folder to restore into. It must be empty or not exist yet.",
        examples=["/local/restore/notes"],
    )
    destination_connection: Optional[str] = Field(
        None,
        description="SSH connection (user@host or name) when the folder is on another server.",
    )
    layout: Literal["preserve_path", "contents_only"] = Field(
        "preserve_path",
        description="preserve_path keeps the full path under the folder; contents_only puts the selected folder's contents straight in.",
    )


async def _path_metadata(
    ctx, repo: dict, archive: dict, paths: list[str]
) -> list[dict]:
    """Which selected paths are folders, read from the archive, as the web
    UI's browser sends it: contents_only strips a folder itself only when the
    route knows it is one."""
    from app.mcp.tools.archives import _contents

    meta, listed = [], {}
    for selected in paths:
        parent, _, name = selected.strip("/").rpartition("/")
        if parent not in listed:
            path, params = borg_routes.archive_contents(repo, archive, parent)
            listed[parent] = (await _contents(ctx, path, params)).get("items") or []
        item = next((i for i in listed[parent] if i.get("name") == name), None)
        if item and item.get("type") in ("file", "directory"):
            meta.append({"path": selected, "type": item["type"]})
    return meta


class _Refused(Exception):
    pass


async def _listing(ctx, repo: dict, destination: str, ssh: Optional[dict]):
    """The destination's entries, or None when it does not exist yet."""
    if repo.get("execution_target") == "agent":
        route = f"/api/managed-machines/agents/{repo.get('agent_machine_id')}/filesystem/browse"
        # The agent hides dotfiles unless asked; they count as contents here.
        params = {"path": destination, "include_hidden": True}
    elif ssh is not None:
        route = SERVER_BROWSE
        params = {
            "path": destination,
            "connection_type": "ssh",
            "ssh_key_id": ssh.get("ssh_key_id"),
            "host": ssh.get("host"),
            "username": ssh.get("username"),
            "port": ssh.get("port") or 22,
        }
    else:
        route, params = SERVER_BROWSE, {"path": destination}
    try:
        found = await ctx.api.get(route, **params)
    except ApiError as exc:
        if exc.status == 404:
            return None
        raise _Refused() from exc
    return found.get("items") or []


@tool(
    name="restore_files",
    title="Restore files (new location)",
    description=(
        "Restores paths from an archive into a folder that is empty or does not "
        "exist yet, and answers at once with the job id. A folder that holds "
        "anything is refused. Use preview_restore first to see what it would write."
    ),
    level=Level.OPERATE,
    routes=(
        "GET /api/repositories/",
        "GET /api/repositories/{repo_id}/archives",
        "GET /api/ssh-keys/connections",
        "GET /api/filesystem/browse",
        "GET /api/managed-machines/agents/{agent_machine_id}/filesystem/browse",
        "GET /api/browse/{repository_id}/{archive_name}",
        "GET /api/v2/archives/{archive_id}/contents",
        "GET /api/activity/recent",
        "POST /api/restore/start",
    ),
    read_only=False,
    idempotent=False,
)
async def restore_files(ctx, args: RestoreArgs) -> ToolResult:
    repo, archive = await _target(ctx, args)
    refused = _destination_refusal(repo, args)
    if refused:
        return refused
    ssh = await _ssh(ctx, args)
    ctx.target = f"restore from {repo['name']}"[:200]
    # ponytail: listed once, then started; something writing into the folder
    # in between is not caught. The route's existing_files=refuse still
    # stops Borg 2 from writing into a folder that filled up meanwhile.
    try:
        items = await _listing(ctx, repo, args.destination, ssh)
    except _Refused:
        return _unreadable(args.destination)
    if items:
        return ToolResult(
            f"Restore stopped. {args.destination} already has files in it, and "
            "restoring at operate only goes into an empty or new folder. Pick one, "
            "or ask an admin for a connection with full access to overwrite.",
            is_error=True,
        )
    return await _start(ctx, repo, archive, args, ssh, existing_files="refuse")


def _destination_refusal(repo: dict, args: RestoreArgs) -> Optional[ToolResult]:
    if args.destination_connection and repo.get("execution_target") == "agent":
        return ToolResult(
            f"*{repo['name']}* restores on its agent machine, so the folder must be "
            "on that machine. Leave destination_connection empty and pick a folder "
            "there (browse_agent_folders shows them).",
            is_error=True,
        )
    if args.destination_connection and (args.destination.rstrip("/") or "/") in (
        "/",
        "/local",
    ):
        # The SSH browse route lists the connection's default folder for these,
        # while the restore writes the literal path: the check would look elsewhere.
        return ToolResult(
            f"Restore stopped. Pick a folder inside {args.destination} on the other "
            "server, such as /srv/restore, not the top level.",
            is_error=True,
        )
    return None


async def _ssh(ctx, args: RestoreArgs, *, exact: bool = False) -> Optional[dict]:
    if not args.destination_connection:
        return None
    return await resolve.ssh_connection(ctx, args.destination_connection, exact=exact)


async def _connection_now(ctx, connection_id: int) -> Optional[dict]:
    items = (await ctx.api.get("/api/ssh-keys/connections"))["connections"]
    return next((c for c in items if c.get("id") == connection_id), None)


def _endpoint(ssh: Optional[dict]) -> Optional[list]:
    if not ssh:
        return None
    return [ssh["id"], ssh.get("host"), ssh.get("port"), ssh.get("username")]


def _unreadable(destination: str) -> ToolResult:
    return ToolResult(
        f"Restore stopped. I could not look inside {destination} to make "
        "sure it is empty, so I did not start the restore. Pick a folder you "
        "can browse with browse_server_folders.",
        is_error=True,
    )


async def _start(
    ctx, repo: dict, archive: dict, args: RestoreArgs, ssh, *, existing_files: str
) -> ToolResult:
    metadata = (
        await _path_metadata(ctx, repo, archive, args.paths)
        if args.layout == "contents_only"
        else []
    )
    answer = await ctx.api.post(
        "/api/restore/start",
        json={
            "repository": repo["path"],
            "repository_id": repo["id"],
            "archive": borg_routes.restore_archive(repo, archive),
            "paths": args.paths,
            "destination": args.destination,
            "destination_type": "ssh" if ssh else "local",
            "destination_connection_id": ssh["id"] if ssh else None,
            "restore_layout": args.layout,
            "path_metadata": metadata,
            "existing_files": existing_files,
        },
    )
    took = await estimate(ctx, "restore", repository_id=repo["id"])
    return started(
        f"Restore of *{repo['name']}*", "restore", answer.get("job_id"), took
    )


class RestoreOverwriteArgs(Confirmable, RestoreArgs):
    repository: str = Field(
        description="Repository id or exact name.", examples=["Photos"]
    )
    archive: str = Field(
        description='Archive id or exact name, or "latest".', examples=["latest"]
    )
    destination: str = Field(
        description="Folder to restore into. Files with the same names there are overwritten.",
        examples=["/local/restore/notes"],
    )


@tool(
    name="restore_files_overwrite",
    title="Restore files over existing ones",
    description=(
        "Restores paths from an archive into a folder that may already hold "
        "files, overwriting those with the same names. Always asks first: the "
        "first call shows what would be written and gives a confirmation code. "
        "For an empty or new folder, restore_files needs no confirmation."
    ),
    level=Level.FULL,
    routes=(
        "GET /api/repositories/",
        "GET /api/repositories/{repo_id}/archives",
        "GET /api/ssh-keys/connections",
        "GET /api/filesystem/browse",
        "GET /api/managed-machines/agents/{agent_machine_id}/filesystem/browse",
        "GET /api/browse/{repository_id}/{archive_name}",
        "GET /api/v2/archives/{archive_id}/contents",
        "GET /api/activity/recent",
        "POST /api/restore/preview",
        "POST /api/restore/start",
    ),
    read_only=False,
    destructive=True,
    idempotent=False,
    confirm="always",
)
async def restore_files_overwrite(ctx, args: RestoreOverwriteArgs) -> ToolResult:
    repo = await resolve.repository(ctx, args.repository, exact=True)
    archive = await resolve.archive(ctx, repo, args.archive, exact=True)
    refused = _destination_refusal(repo, args)
    if refused:
        return refused
    ssh = await _ssh(ctx, args, exact=True)
    ctx.target = f"restore over files from {repo['name']}"[:200]
    try:
        items = await _listing(ctx, repo, args.destination, ssh)
    except _Refused:
        return _unreadable(args.destination)
    answer = await ctx.api.post(
        "/api/restore/preview",
        json={
            "repository": repo["path"],
            "repository_id": repo["id"],
            "archive": borg_routes.restore_archive(repo, archive),
            "paths": args.paths,
            "destination": "",
        },
        timeout=LONG_TIMEOUT,
    )
    entries = [
        line for line in (answer.get("preview") or "").splitlines() if line.strip()
    ]
    where = args.destination + (f" on {resolve.ssh_label(ssh)}" if ssh else "")
    lines = [
        f"Restoring {', '.join(args.paths)} from *{archive['name']}* into {where} "
        f"writes {len(entries)} {'entry' if len(entries) == 1 else 'entries'} and "
        "would overwrite files with the same names there. Files that are not in "
        "the archive stay.",
        f"The folder has {len(items or [])} "
        f"{'entry' if len(items or []) == 1 else 'entries'} already at its top level."
        if items
        else "The folder is empty or does not exist yet.",
    ]
    if entries:
        lines += ["", "```", *entries[:PREVIEW_SHOWN], "```"]
        if len(entries) > PREVIEW_SHOWN:
            lines.append(f"and {len(entries) - PREVIEW_SHOWN} more.")
    pending = await confirm.gate(
        ctx,
        tool="restore_files_overwrite",
        args=args,
        binding={
            "repository": repo["id"],
            "execution_target": repo.get("execution_target"),
            "agent_machine_id": repo.get("agent_machine_id"),
            "archive": borg_routes.restore_archive(repo, archive),
            "archive_id": borg_routes.borg_id(archive),
            "destination": args.destination.rstrip("/") or "/",
            "connection": _endpoint(ssh),
        },
        summary="\n".join(lines),
        routine=False,
    )
    if pending:
        return pending
    # The listing and dry run above can take seconds: read the connection
    # again so an edit made meanwhile stops the overwrite.
    if ssh and _endpoint(await _connection_now(ctx, ssh["id"])) != _endpoint(ssh):
        return ToolResult(
            f"Restore stopped. The SSH connection {resolve.ssh_label(ssh)} "
            "changed after the preview, so nothing was written. Preview it again.",
            is_error=True,
        )
    result = await _start(ctx, repo, archive, args, ssh, existing_files="continue")
    return confirm.done(result, ctx)
