"""Preview and confirm (spec 5.6, phase 5 plan Task 1)."""

import asyncio
from datetime import datetime, timedelta
from typing import Optional

import pytest

from app.database.models import McpConfirmation
from app.mcp import confirm
from app.mcp.confirm import Confirmable
from app.mcp.context import ConnectionContext, ToolContext
from app.mcp.levels import Level
from app.mcp.render import SHORTENED, finish


class Args(Confirmable):
    repository: str
    keep_daily: Optional[int] = None


class FakeApi:
    def __init__(self, app):
        self.app = app


@pytest.fixture
def connections(test_client, create_connection, auth_headers):
    first, _ = create_connection(auth_headers, name="one", level="full")
    second, _ = create_connection(auth_headers, name="two", level="full")
    return first["id"], second["id"]


@pytest.fixture
def make_ctx(test_client, connections):
    def make(connection=0, *, skip=False):
        conn = ConnectionContext(
            connections[connection], "c", 1, "admin", Level.FULL, skip_routine=skip
        )
        return ToolContext(conn=conn, api=FakeApi(test_client.app))

    return make


def gate(ctx, args, *, tool="prune_repository", binding=None, routine=True):
    return asyncio.run(
        confirm.gate(
            ctx,
            tool=tool,
            args=args,
            binding={"repository": 1} if binding is None else binding,
            summary="Pruning *Photos* would delete 3 archives.",
            routine=routine,
        )
    )


def code_of(result) -> str:
    return result.data["confirmation_code"]


def rows(test_db):
    test_db.expire_all()
    return test_db.query(McpConfirmation).all()


@pytest.mark.unit
def test_first_call_previews_and_changes_nothing(make_ctx, test_db):
    result = gate(make_ctx(), Args(repository="Photos"))

    assert result.outcome == "needs_confirmation"
    assert not result.is_error
    assert "Pruning *Photos* would delete 3 archives." in result.text
    assert "confirm-" in result.text and "ask" in result.text
    assert "Nothing was changed yet." in result.text
    assert len(rows(test_db)) == 1


@pytest.mark.unit
def test_preview_structured_data_carries_the_summary(make_ctx):
    # Clients that show only structuredContent must still see what would change.
    result = gate(make_ctx(), Args(repository="Photos"))

    assert result.data["needs_confirmation"] is True
    preview = result.data["preview"]
    assert "Pruning *Photos* would delete 3 archives." in preview
    assert "Nothing was changed yet." in preview
    assert code_of(result) in preview


@pytest.mark.unit
def test_matching_code_runs_once(make_ctx, test_db):
    ctx = make_ctx()
    code = code_of(gate(ctx, Args(repository="Photos")))

    assert gate(ctx, Args(repository="Photos", confirmation_code=code)) is None
    assert ctx.confirm_note == ""
    assert rows(test_db)[0].used_at is not None

    again = gate(ctx, Args(repository="Photos", confirmation_code=code))
    assert again.outcome == "needs_confirmation"
    assert code_of(again) != code


@pytest.mark.unit
def test_args_mismatch_refuses(make_ctx, test_db):
    ctx = make_ctx()
    code = code_of(gate(ctx, Args(repository="Photos", keep_daily=7)))

    result = gate(ctx, Args(repository="Photos", keep_daily=3, confirmation_code=code))

    assert result.text.startswith("That confirmation was for something else")
    assert code_of(result) != code
    assert all(row.used_at is None for row in rows(test_db))


@pytest.mark.unit
def test_binding_mismatch_refuses(make_ctx):
    ctx = make_ctx()
    code = code_of(gate(ctx, Args(repository="Photos"), binding={"archives": ["a1"]}))

    result = gate(
        ctx,
        Args(repository="Photos", confirmation_code=code),
        binding={"archives": ["a1", "a2"]},
    )

    assert result.outcome == "needs_confirmation"
    assert result.text.startswith("That confirmation was for something else")


@pytest.mark.unit
def test_other_tool_or_connection_refuses(make_ctx):
    code = code_of(gate(make_ctx(0), Args(repository="x"), tool="delete_schedule"))

    other_tool = gate(
        make_ctx(0),
        Args(repository="x", confirmation_code=code),
        tool="delete_backup_plan",
    )
    other_conn = gate(
        make_ctx(1),
        Args(repository="x", confirmation_code=code),
        tool="delete_schedule",
    )

    assert other_tool.outcome == "needs_confirmation"
    assert other_conn.outcome == "needs_confirmation"
    # Still good where it was made.
    assert (
        gate(
            make_ctx(0),
            Args(repository="x", confirmation_code=code),
            tool="delete_schedule",
        )
        is None
    )


@pytest.mark.unit
def test_expired_code_refuses(make_ctx, test_db):
    ctx = make_ctx()
    code = code_of(gate(ctx, Args(repository="Photos")))
    row = rows(test_db)[0]
    row.expires_at = datetime.utcnow() - timedelta(seconds=1)
    test_db.commit()

    result = gate(ctx, Args(repository="Photos", confirmation_code=code))

    assert result.text.startswith("That confirmation expired")
    assert code_of(result) != code


@pytest.mark.unit
def test_routine_skip_runs_at_once(make_ctx, test_db):
    ctx = make_ctx(skip=True)

    assert gate(ctx, Args(repository="Photos")) is None
    assert "skips confirmations for routine deletes" in ctx.confirm_note
    assert rows(test_db) == []


@pytest.mark.unit
def test_skip_ignored_for_always(make_ctx):
    result = gate(make_ctx(skip=True), Args(repository="Photos"), routine=False)

    assert result.outcome == "needs_confirmation"


@pytest.mark.unit
def test_code_is_single_use_under_race(make_ctx, test_db):
    # Two confirms that both read the row unused: only one claim lands.
    gate(make_ctx(), Args(repository="Photos"))
    row_id = rows(test_db)[0].id
    now = datetime.utcnow()

    assert confirm._take(test_db, row_id, now) is True
    assert confirm._take(test_db, row_id, now) is False


@pytest.mark.unit
def test_take_refuses_a_code_that_expired_before_the_claim(make_ctx, test_db):
    gate(make_ctx(), Args(repository="Photos"))
    row = rows(test_db)[0]

    assert confirm._take(test_db, row.id, row.expires_at) is False
    assert confirm._take(test_db, row.id, row.expires_at - timedelta(seconds=1))


@pytest.mark.unit
def test_args_hash_ignores_key_order_and_code():
    plain = confirm.args_hash(Args(repository="a", keep_daily=1), {"b": 1, "a": 2})
    with_code = confirm.args_hash(
        Args(keep_daily=1, repository="a", confirmation_code="confirm-AAAA"),
        {"a": 2, "b": 1},
    )

    assert plain == with_code
    assert plain != confirm.args_hash(Args(repository="a", keep_daily=2), {"a": 2})


@pytest.mark.unit
def test_expired_rows_pruned_on_write(make_ctx, test_db, monkeypatch):
    ctx = make_ctx()
    gate(ctx, Args(repository="old"))
    row = rows(test_db)[0]
    row.expires_at = datetime.utcnow() - timedelta(days=2)
    test_db.commit()
    monkeypatch.setattr(confirm, "_last_prune", None)
    # time.monotonic() counts from boot: on a host up for under an hour the
    # first prune must still run.
    monkeypatch.setattr(confirm.time, "monotonic", lambda: 60.0)

    gate(ctx, Args(repository="new"))

    left = rows(test_db)
    assert len(left) == 1 and left[0].expires_at > datetime.utcnow()


@pytest.mark.unit
def test_code_never_stored_plain(make_ctx, test_db):
    code = code_of(gate(make_ctx(), Args(repository="Photos")))
    row = rows(test_db)[0]

    stored = [str(getattr(row, column.name)) for column in row.__table__.columns]
    assert all(code not in value for value in stored)


@pytest.mark.unit
def test_a_repeated_code_still_previews_and_confirms_its_own_call(
    make_ctx, monkeypatch
):
    # Codes are short, so two pending previews can draw the same one.
    monkeypatch.setattr(confirm, "_new_code", lambda: "confirm-SAME")
    ctx = make_ctx()
    gate(ctx, Args(repository="Photos"))
    second = gate(ctx, Args(repository="Documents"))

    assert code_of(second) == "confirm-SAME"
    assert (
        gate(ctx, Args(repository="Documents", confirmation_code="confirm-SAME"))
        is None
    )


@pytest.mark.unit
def test_done_keeps_a_failed_call_an_error(make_ctx):
    from app.mcp.render import ToolResult

    ctx = make_ctx()
    ctx.confirm_note = ""

    failed = confirm.done(ToolResult("Nothing was deleted.", is_error=True), ctx)

    assert failed.outcome is None and failed.is_error


@pytest.mark.unit
def test_gate_sends_confirmation_steps(make_ctx, test_db, events):
    def steps():
        found = [p["step"] for n, p in events if n == "MCP - Confirmation"]
        events.clear()
        return found

    ctx = make_ctx()
    code = code_of(gate(ctx, Args(repository="Photos")))
    assert steps() == ["previewed"]

    assert gate(ctx, Args(repository="Photos", confirmation_code=code)) is None
    assert steps() == ["confirmed"]

    gate(ctx, Args(repository="Photos", confirmation_code=code))
    assert steps() == ["mismatched", "previewed"]

    fresh = code_of(gate(ctx, Args(repository="Photos")))
    steps()
    row = max(rows(test_db), key=lambda r: r.id)
    row.expires_at = datetime.utcnow() - timedelta(seconds=1)
    test_db.commit()
    gate(ctx, Args(repository="Photos", confirmation_code=fresh))
    assert steps() == ["expired", "previewed"]

    assert gate(make_ctx(skip=True), Args(repository="Photos")) is None
    assert steps() == ["skipped_by_setting"]
    assert all(p["tool"] == "prune_repository" for n, p in events)


@pytest.mark.unit
def test_long_preview_keeps_the_code_in_structured_data(make_ctx):
    # CJK escapes to six chars each in JSON; the data cap would drop it all.
    summary = "\n".join("- /照片/" + "写真" * 10 for _ in range(2000))
    result = asyncio.run(
        confirm.gate(
            make_ctx(),
            tool="restore_files",
            args=Args(repository="Photos"),
            binding={"repository": 1},
            summary=summary,
            routine=False,
        )
    )
    data = finish(result).structured_content

    assert data["needs_confirmation"] is True
    assert data["confirmation_code"] == code_of(result)
    assert data["preview"].endswith(f'"{code_of(result)}" (valid 5 minutes).')
    assert SHORTENED in data["preview"]


@pytest.mark.unit
def test_long_preview_is_redacted_before_it_is_cut(make_ctx):
    # Redaction grows "password=a" to "password=***"; measured after, it fits.
    line = "- /data/" + ",".join(["password=a"] * 12)
    summary = "\n".join([line] * 450)
    result = asyncio.run(
        confirm.gate(
            make_ctx(),
            tool="restore_files",
            args=Args(repository="Photos"),
            binding={"repository": 1},
            summary=summary,
            routine=False,
        )
    )
    data = finish(result).structured_content

    assert data["confirmation_code"] == code_of(result)
    assert "password=a" not in data["preview"]
