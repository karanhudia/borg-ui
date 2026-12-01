"""Shared fixtures for the MCP tests."""

import pytest

from app.database.models import LicensingState


@pytest.fixture(autouse=True)
def _fresh_client_dedupe(monkeypatch):
    """ClientConnected is sent once per connection, client and day per
    process; ids repeat across test databases."""
    monkeypatch.setattr("app.mcp.usage._clients_seen", set())


@pytest.fixture
def events(monkeypatch):
    """Analytics events sent through the sender, as (name, props)."""
    recorded = []
    monkeypatch.setattr(
        "app.services.analytics_sender.send",
        lambda name, props, hourly_cap=None: recorded.append((name, props)),
    )
    return recorded


@pytest.fixture
def pro_plan(test_db):
    """An active Pro licence, the way the real gate reads it."""
    state = test_db.query(LicensingState).first()
    if state is None:
        state = LicensingState(instance_id="t-mcp", plan="pro", status="active")
        test_db.add(state)
    else:
        state.plan, state.status = "pro", "active"
    test_db.commit()
    return state


@pytest.fixture(autouse=True)
def every_level_has_tools(monkeypatch):
    """Tests create connections at every level; production refuses levels
    with no tools yet (phase 2), so pretend they all have some."""
    from app.mcp.levels import Level

    monkeypatch.setattr("app.api.mcp_connections.top_level", lambda: Level.FULL)


@pytest.fixture(autouse=True)
def mcp_beta_on(test_db):
    """MCP ships behind a beta switch, off by default; these tests need it on."""
    from app.api.mcp_connections import mcp_settings

    settings = mcp_settings(test_db)
    settings.mcp_beta_enabled = True
    test_db.commit()
    return settings


@pytest.fixture
def create_connection(test_client, test_db, pro_plan):
    """Create an MCP connection over REST; returns (row dict, token)."""
    # Turned on here too: integration tests import this fixture without the
    # autouse one above.
    from app.api.mcp_connections import mcp_settings

    mcp_settings(test_db).mcp_beta_enabled = True
    test_db.commit()

    def create(headers, *, name="Claude on my laptop", level="read", **extra):
        response = test_client.post(
            "/api/settings/mcp/connections",
            json={"name": name, "access_level": level, **extra},
            headers=headers,
        )
        assert response.status_code == 201, response.text
        body = response.json()
        return body, body["token"]

    return create


ACCEPT = "application/json, text/event-stream"


class McpSession:
    """JSON-RPC over POST /mcp, the way a Streamable HTTP client talks."""

    def __init__(self, client, token, path="/mcp"):
        self.client, self.token, self.path, self._id = client, token, path, 0

    def post(self, method, params=None, headers=None):
        self._id += 1
        return self.client.post(
            self.path,
            json={
                "jsonrpc": "2.0",
                "id": self._id,
                "method": method,
                "params": params or {},
            },
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": ACCEPT,
                "MCP-Protocol-Version": "2025-06-18",
                **(headers or {}),
            },
        )

    @staticmethod
    def messages(response):
        """Every JSON-RPC message in an answer, JSON or an event stream."""
        import json

        if response.headers.get("content-type", "").startswith("text/event-stream"):
            return [
                json.loads(line[5:])
                for line in response.text.splitlines()
                if line.startswith("data:") and line[5:].strip()
            ]
        return [response.json()]

    def result(self, response):
        return next(m for m in self.messages(response) if "id" in m)["result"]

    def initialize(self, client_name="claude-code", version="1.2.3"):
        response = self.post(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": client_name, "version": version},
            },
        )
        assert response.status_code == 200, response.text
        return self.result(response)

    def list_tools(self):
        response = self.post("tools/list")
        assert response.status_code == 200, response.text
        return self.result(response)["tools"]

    def list_prompts(self):
        response = self.post("prompts/list")
        assert response.status_code == 200, response.text
        return self.result(response)["prompts"]

    def get_prompt(self, name, /, **arguments):
        """The prompt's text, or {"error": message} when refused."""
        response = self.post("prompts/get", {"name": name, "arguments": arguments})
        assert response.status_code == 200, response.text
        message = next(m for m in self.messages(response) if "id" in m)
        if "error" in message:
            return {"error": message["error"]["message"]}
        result = message["result"]
        return {
            "text": "".join(m["content"]["text"] for m in result["messages"]),
            "description": result.get("description"),
        }

    def call(self, name, /, **arguments):
        response = self.post("tools/call", {"name": name, "arguments": arguments})
        assert response.status_code == 200, response.text
        result = self.result(response)
        return {
            "text": "".join(c.get("text", "") for c in result["content"]),
            "data": result.get("structuredContent"),
            "is_error": result.get("isError", False),
        }


@pytest.fixture
def mcp(test_client):
    def connect(token, path="/mcp"):
        return McpSession(test_client, token, path)

    return connect


@pytest.fixture(autouse=True)
def _fresh_auth_cache():
    from app.mcp import auth

    auth.clear_cache()
    yield
    auth.clear_cache()


@pytest.fixture
def scratch_tools():
    """Register throwaway tools for one test, removed afterwards."""
    # The real tools register when their modules are first imported. If that
    # happened during the test, they would count as throwaway and be removed,
    # and the cached modules would never register them again in this process.
    import app.mcp.tools  # noqa: F401
    from app.mcp.registry import REGISTRY

    before = set(REGISTRY)
    yield REGISTRY
    for name in set(REGISTRY) - before:
        del REGISTRY[name]


@pytest.fixture
def seeded(test_db):
    """Two repositories, archives and one failed backup, with no real paths."""
    import uuid
    from datetime import datetime, timedelta

    from app.database.models import Archive, Operation, Repository

    now = datetime.utcnow()
    photos = Repository(
        name="Photos",
        path="/srv/backups/photos",
        borg_version=1,
        last_backup=now - timedelta(hours=3),
        last_check=now - timedelta(days=1),
        last_compact=now - timedelta(days=1),
        total_size="412.6 GB",
        archive_count=2,
        encryption="repokey",
        passphrase="hunter2-passphrase",
    )
    laptop = Repository(
        name="Laptop",
        path="/srv/backups/laptop",
        borg_version=1,
        last_backup=now - timedelta(days=9),
        last_check=now - timedelta(days=1),
        last_compact=now - timedelta(days=1),
        total_size="18.1 GB",
        archive_count=0,
    )
    test_db.add_all([photos, laptop])
    test_db.commit()
    for i in range(2):
        test_db.add(
            Archive(
                repository_id=photos.id,
                borg_id=f"ab{i}",
                name=f"photos-2026-11-1{i}",
                series="photos",
                start=now - timedelta(days=i),
                end=now - timedelta(days=i) + timedelta(minutes=6),
                nfiles=100 + i,
                original_size=10**9,
                deduplicated_size=10**6,
            )
        )
    failed = Operation(
        repository_id=laptop.id,
        kind="backup",
        category="backup",
        run_id=str(uuid.uuid4()),
        status="failed",
        error_message="Failed to create/acquire the lock",
        created_at=now - timedelta(hours=2),
        started_at=now - timedelta(hours=2),
        completed_at=now - timedelta(hours=2) + timedelta(minutes=2),
    )
    test_db.add(failed)
    test_db.commit()
    return {"photos": photos, "laptop": laptop, "failed": failed}


@pytest.fixture
def admin_mcp(mcp, create_connection, admin_headers):
    _, token = create_connection(admin_headers, name="admin laptop", level="read")
    return mcp(token)


@pytest.fixture
def viewer_mcp(mcp, create_connection, auth_headers):
    _, token = create_connection(auth_headers, name="viewer laptop", level="read")
    return mcp(token)


SECRET_VALUES = (
    "hunter2-passphrase",
    "PRIVATE-KEY-BODY-7f3a",
    "tgram://123456:SECRET-BOT-TOKEN/987",
    "SECRET-BOT-TOKEN",
    "SCRIPT-BODY-PASSWORD",
)


@pytest.fixture
def secrets_seeded(seeded, test_db, tmp_path):
    """Rows whose secrets must never reach a tool result."""
    import json as _json

    from app.database.models import (
        BackupPlan,
        NotificationSettings,
        RcloneRemote,
        ScheduledJob,
        Script,
        SSHKey,
    )

    script_file = tmp_path / "notify.sh"
    script_file.write_text(
        "curl -u admin:SCRIPT-BODY-PASSWORD https://example.invalid\n"
    )
    test_db.add_all(
        [
            SSHKey(
                name="nas key",
                key_type="ed25519",
                fingerprint="SHA256:abc",
                public_key="ssh-ed25519 AAAA nas",
                private_key="PRIVATE-KEY-BODY-7f3a",
                is_active=True,
                is_system_key=False,
            ),
            NotificationSettings(
                name="Phone",
                service_url="tgram://123456:SECRET-BOT-TOKEN/987",
                enabled=True,
                notify_on_backup_failure=True,
            ),
            RcloneRemote(
                name="b2",
                provider="b2",
                config_source="managed",
                redacted_config={"account": "***"},
                last_test_status="success",
            ),
            Script(
                name="notify", file_path=str(script_file), description="Ping when done"
            ),
            BackupPlan(
                name="Nightly photos",
                source_directories=_json.dumps(["/local/photos"]),
                cron_expression="0 2 * * *",
                timezone="UTC",
                schedule_enabled=True,
            ),
            ScheduledJob(
                name="Nightly",
                cron_expression="0 3 * * *",
                timezone="UTC",
                repository_id=seeded["photos"].id,
                repository=seeded["photos"].path,
                enabled=True,
            ),
        ]
    )
    test_db.commit()
    return seeded


@pytest.fixture
def full(test_client, create_connection, auth_headers):
    """Run a Full tool against stubbed routes and the real confirmation
    table: call(name, routes, *, skip=False, **args) -> (result, stub api)."""
    import asyncio

    from app.mcp import tools  # noqa: F401  registers the tools
    from app.mcp.context import ConnectionContext, ToolContext
    from app.mcp.levels import Level
    from app.mcp.registry import REGISTRY
    from tests.unit.mcp.test_tools_stubbed import StubApi

    row, _ = create_connection(auth_headers, name="full laptop", level="full")

    def call(name, routes, *, skip=False, api=None, **args):
        spec = REGISTRY[name]
        conn = ConnectionContext(
            row["id"], "full laptop", 1, "admin", Level.FULL, skip_routine=skip
        )
        api = api or StubApi(routes)
        api.app = test_client.app
        ctx = ToolContext(conn=conn, api=api)
        result = asyncio.run(spec.handler(ctx, spec.input_model(**args)))
        return result, api

    return call
