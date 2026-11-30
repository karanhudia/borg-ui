"""Full configuration tools (spec 5.5 Full table, 5.6): deleting plans,
schedules, scripts, channels, SSH connections and keys, host keys, agents,
logs and users.

Each previews with reads only; the confirmed call (or a routine one on a
connection that skips confirmations) calls the route the web UI uses.
"""

from __future__ import annotations

from typing import Optional

from pydantic import Field

from app.mcp import confirm, resolve
from app.mcp.confirm import Confirmable
from app.mcp.levels import Level
from app.mcp.registry import tool
from app.mcp.render import ToolResult, human_size, when
from app.mcp.tools._common import plural
from app.mcp.tools.connections import _service
from app.mcp.tools.full_repositories import SYSTEM_WARNING

FULL = dict(
    level=Level.FULL,
    read_only=False,
    destructive=True,
    idempotent=False,
)


async def _run(
    ctx,
    args: Confirmable,
    *,
    tool: str,
    target: dict,
    summary: list[str],
    path: str,
    done_text: str,
    routine: bool = True,
    params: Optional[dict] = None,
    binding: Optional[dict] = None,
) -> ToolResult:
    """Preview, or delete once allowed. The code binds the target's id and
    anything else the preview showed that could change."""
    pending = await confirm.gate(
        ctx,
        tool=tool,
        args=args,
        binding={"id": target.get("id"), **(binding or {})},
        summary="\n".join(summary),
        routine=routine,
    )
    if pending:
        return pending
    await ctx.api.delete(path, **(params or {}))
    return confirm.done(ToolResult(done_text, {"id": target.get("id")}), ctx)


class PlanTarget(Confirmable):
    backup_plan: str = Field(description="Backup plan id or exact name.")


@tool(
    name="delete_backup_plan",
    title="Delete a backup plan",
    description=(
        "Deletes a backup plan. Archives it already made stay in their "
        "repositories. The first call shows what would go and gives a "
        "confirmation code."
    ),
    routes=("GET /api/backup-plans/", "DELETE /api/backup-plans/{plan_id}"),
    confirm="routine",
    **FULL,
)
async def delete_backup_plan(ctx, args: PlanTarget) -> ToolResult:
    plan = await resolve.backup_plan(ctx, args.backup_plan, exact=True)
    sources = plan.get("source_directories") or []
    repos = plan.get("repositories") or []
    summary = [
        f"Deleting the backup plan *{plan['name']}* "
        f"({plural(len(sources), 'source')}, "
        f"{plural(len(repos), 'repository', 'repositories')}, next run "
        f"{when(plan.get('next_run'))}). Archives it already made stay."
    ]
    system = bool(plan.get("system_role"))
    if system:
        summary.append(SYSTEM_WARNING.replace("this repository", "this plan"))
    return await _run(
        ctx,
        args,
        tool="delete_backup_plan",
        target=plan,
        summary=summary,
        path=f"/api/backup-plans/{plan['id']}",
        done_text=f"✓ Deleted the backup plan *{plan['name']}*.",
        # A system plan always confirms (phase 5 plan, open question 3).
        routine=not system,
        params={"confirm_system": True} if system else None,
        binding={
            "sources": sources,
            "repositories": [r.get("repository_id") for r in repos],
        },
    )


class ScheduleTarget(Confirmable):
    schedule: str = Field(description="Schedule id or exact name.")


@tool(
    name="delete_schedule",
    title="Delete a schedule",
    description=(
        "Deletes a schedule; what it ran stays. The first call shows it and "
        "gives a confirmation code."
    ),
    routes=("GET /api/schedule/", "DELETE /api/schedule/{job_id}"),
    confirm="routine",
    **FULL,
)
async def delete_schedule(ctx, args: ScheduleTarget) -> ToolResult:
    job = await resolve.schedule(ctx, args.schedule, exact=True)
    return await _run(
        ctx,
        args,
        tool="delete_schedule",
        target=job,
        summary=[
            f"Deleting the schedule *{job['name']}* (next run "
            f"{when(job.get('next_run'))}). What it runs stays."
        ],
        path=f"/api/schedule/{job['id']}",
        done_text=f"✓ Deleted the schedule *{job['name']}*.",
    )


class ScriptTarget(Confirmable):
    script: str = Field(description="Script id or exact name.")


@tool(
    name="delete_script",
    title="Delete a script",
    description=(
        "Deletes a script from the library. Borg UI refuses while a repository "
        "or plan still uses it. The first call gives a confirmation code."
    ),
    routes=("GET /api/scripts", "DELETE /api/scripts/{script_id}"),
    confirm="routine",
    **FULL,
)
async def delete_script(ctx, args: ScriptTarget) -> ToolResult:
    script = resolve.pick(
        "script", args.script, await ctx.api.get("/api/scripts"), exact=True
    )
    ctx.target = f"script {script['name']}"
    about = f": {script['description']}" if script.get("description") else ""
    return await _run(
        ctx,
        args,
        tool="delete_script",
        target=script,
        summary=[f"Deleting the script *{script['name']}*{about}."],
        path=f"/api/scripts/{script['id']}",
        done_text=f"✓ Deleted the script *{script['name']}*.",
    )


class ChannelTarget(Confirmable):
    channel: str = Field(description="Notification channel id or exact name.")


@tool(
    name="delete_notification_channel",
    title="Delete a notification channel",
    description=(
        "Deletes a notification channel. The first call gives a confirmation code."
    ),
    routes=("GET /api/notifications", "DELETE /api/notifications/{setting_id}"),
    confirm="routine",
    **FULL,
)
async def delete_notification_channel(ctx, args: ChannelTarget) -> ToolResult:
    channel = resolve.pick(
        "notification channel",
        args.channel,
        await ctx.api.get("/api/notifications"),
        exact=True,
    )
    ctx.target = f"notification channel {channel['name']}"
    return await _run(
        ctx,
        args,
        tool="delete_notification_channel",
        target=channel,
        summary=[
            f"Deleting the notification channel *{channel['name']}* "
            f"(via {_service(channel.get('service_url'))}). Its alerts stop."
        ],
        path=f"/api/notifications/{channel['id']}",
        done_text=f"✓ Deleted the notification channel *{channel['name']}*.",
    )


class ConnectionTarget(Confirmable):
    ssh_connection: str = Field(
        description="SSH connection id or exact user@host.",
        examples=["borg@backups.example.com"],
    )


@tool(
    name="delete_ssh_connection",
    title="Delete an SSH connection",
    description=(
        "Deletes an SSH connection. Borg UI refuses while a backup plan uses "
        "it. The first call gives a confirmation code."
    ),
    routes=(
        "GET /api/ssh-keys/connections",
        "DELETE /api/ssh-keys/connections/{connection_id}",
    ),
    confirm="routine",
    **FULL,
)
async def delete_ssh_connection(ctx, args: ConnectionTarget) -> ToolResult:
    found = await resolve.ssh_connection(ctx, args.ssh_connection, exact=True)
    label = resolve.ssh_label(found)
    return await _run(
        ctx,
        args,
        tool="delete_ssh_connection",
        target=found,
        summary=[f"Deleting the SSH connection *{label}*."],
        path=f"/api/ssh-keys/connections/{found['id']}",
        done_text=f"✓ Deleted the SSH connection *{label}*.",
    )


class KeyTarget(Confirmable):
    ssh_key: str = Field(description="SSH key id or exact name.")


@tool(
    name="delete_ssh_key",
    title="Delete an SSH key",
    description=(
        "Deletes an SSH key Borg UI holds. Borg UI refuses while a connection "
        "uses it, except for the system key: its connections lose the key and "
        "stop working. The first call gives a confirmation code."
    ),
    routes=("GET /api/ssh-keys/", "DELETE /api/ssh-keys/{key_id}"),
    confirm="routine",
    **FULL,
)
async def delete_ssh_key(ctx, args: KeyTarget) -> ToolResult:
    keys = (await ctx.api.get("/api/ssh-keys/"))["ssh_keys"]
    key = resolve.pick("SSH key", args.ssh_key, keys, exact=True)
    ctx.target = f"SSH key {key['name']}"
    used = key.get("connection_count") or 0
    lose = (
        f" They lose the key and stop working until given another one."
        if key.get("is_system_key") and used
        else ""
    )
    return await _run(
        ctx,
        args,
        tool="delete_ssh_key",
        target=key,
        summary=[
            f"Deleting the SSH key *{key['name']}* ({key.get('fingerprint')}), "
            f"used by {plural(used, 'connection')}.{lose}"
        ],
        path=f"/api/ssh-keys/{key['id']}",
        done_text=f"✓ Deleted the SSH key *{key['name']}*.",
    )


@tool(
    name="forget_host_key",
    title="Forget a host key",
    description=(
        "Forgets the host key Borg UI trusts for an SSH connection, for when "
        "the server's key changed for a known reason. The next connection asks "
        "to trust the key again. The first call gives a confirmation code."
    ),
    routes=(
        "GET /api/ssh-keys/connections",
        "DELETE /api/ssh-keys/connections/{connection_id}/host-key",
    ),
    confirm="routine",
    **FULL,
)
async def forget_host_key(ctx, args: ConnectionTarget) -> ToolResult:
    found = await resolve.ssh_connection(ctx, args.ssh_connection, exact=True)
    label = resolve.ssh_label(found)
    trusted = found.get("host_key_fingerprint") or "none stored"
    return await _run(
        ctx,
        args,
        tool="forget_host_key",
        target=found,
        summary=[
            f"Forgetting the trusted host key of *{label}* ({trusted}). The next "
            "connection will ask you to trust the server's key again."
        ],
        path=f"/api/ssh-keys/connections/{found['id']}/host-key",
        binding={"fingerprint": found.get("host_key_fingerprint")},
        done_text=f"✓ Forgot the host key of *{label}*.",
    )


class AgentTarget(Confirmable):
    agent: str = Field(description="Agent machine id or exact name.")


@tool(
    name="remove_agent",
    title="Remove an agent machine",
    description=(
        "Removes an agent machine from Borg UI. Its jobs stop and repositories "
        "that run on it cannot back up until moved. The first call gives a "
        "confirmation code."
    ),
    routes=(
        "GET /api/managed-machines/agents",
        "GET /api/repositories/",
        "DELETE /api/managed-machines/agents/{agent_machine_id}",
    ),
    confirm="routine",
    **FULL,
)
async def remove_agent(ctx, args: AgentTarget) -> ToolResult:
    agent = await resolve.agent(ctx, args.agent, exact=True)
    repos = (await ctx.api.get("/api/repositories/"))["repositories"]
    on_it = [r["name"] for r in repos if r.get("agent_machine_id") == agent["id"]]
    summary = [f"Removing the agent machine *{agent['name']}*. Its running jobs stop."]
    if on_it:
        names = ", ".join(f"*{name}*" for name in on_it)
        summary.append(f"These repositories run on it and stop backing up: {names}.")
    return await _run(
        ctx,
        args,
        tool="remove_agent",
        target=agent,
        summary=summary,
        path=f"/api/managed-machines/agents/{agent['id']}",
        done_text=f"✓ Removed the agent machine *{agent['name']}*.",
    )


class LogsArgs(Confirmable):
    pass


@tool(
    name="clean_up_logs",
    title="Clean up old logs",
    description=(
        "Deletes job logs past the retention days and size limit set under "
        "Settings. Admins only. The first call shows the current size and "
        "gives a confirmation code."
    ),
    routes=(
        "GET /api/settings/system/logs/storage",
        "POST /api/settings/system/logs/cleanup",
    ),
    confirm="routine",
    **FULL,
)
async def clean_up_logs(ctx, args: LogsArgs) -> ToolResult:
    storage = (await ctx.api.get("/api/settings/system/logs/storage")).get(
        "storage"
    ) or {}
    ctx.target = "job logs"
    pending = await confirm.gate(
        ctx,
        tool="clean_up_logs",
        args=args,
        binding={
            "retention_days": storage.get("retention_days"),
            "limit_mb": storage.get("limit_mb"),
        },
        summary=(
            f"Cleaning up job logs: {plural(storage.get('file_count') or 0, 'file')}, "
            f"{human_size(storage.get('total_size_bytes'))} now. Logs older than "
            f"{storage.get('retention_days')} days go, then the oldest until the "
            f"total is under {storage.get('limit_mb')} MB."
        ),
        routine=True,
    )
    if pending:
        return pending
    answer = await ctx.api.post("/api/settings/system/logs/cleanup") or {}
    if answer.get("success") is False:
        results = answer.get("cleanup_results") or {}
        failed = len(results.get("errors") or [])
        return confirm.done(
            ToolResult(
                f"Cleanup stopped part way: deleted "
                f"{plural(results.get('total_deleted_count') or 0, 'file')}, "
                f"{failed} could not be deleted. See the server log.",
                {"result": answer},
                is_error=True,
            ),
            ctx,
        )
    return confirm.done(
        ToolResult("✓ Cleaned up old job logs.", {"result": answer}), ctx
    )


class UserTarget(Confirmable):
    user: str = Field(description="Username or user id, exactly.")


@tool(
    name="delete_user",
    title="Delete a user (admins)",
    description=(
        "Deletes a Borg UI user account. Admins only; never your own account. "
        "Always asks first."
    ),
    routes=("GET /api/settings/users", "DELETE /api/settings/users/{user_id}"),
    confirm="always",
    **FULL,
)
async def delete_user(ctx, args: UserTarget) -> ToolResult:
    users = (await ctx.api.get("/api/settings/users"))["users"]
    user = resolve.pick(
        "user", args.user, users, name_of=lambda u: str(u.get("username")), exact=True
    )
    ctx.target = f"user {user['username']}"
    if user["id"] == ctx.conn.user_id:
        return ToolResult("You cannot delete your own account over MCP.", is_error=True)
    return await _run(
        ctx,
        args,
        tool="delete_user",
        target=user,
        summary=[
            f"Deleting the user *{user['username']}* ({user.get('role') or 'user'}). "
            "Their MCP connections and tokens go with them."
        ],
        path=f"/api/settings/users/{user['id']}",
        done_text=f"✓ Deleted the user *{user['username']}*.",
        routine=False,
    )
