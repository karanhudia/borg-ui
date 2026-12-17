"""The secret migration protects pending jobs and removes completed secrets."""

import pytest
from sqlalchemy.orm import Session

from app.database.models import AgentJob
from app.services.agent_job_secrets import unseal_job_payload
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "f2d4b6a8c0e1"


@pytest.mark.parametrize("dialect", DIALECTS)
def test_released_job_secrets_are_migrated_without_losing_queued_credentials(
    dialect, upgraded_from
):
    require_releases()
    secret = "synthetic-release-upgrade-passphrase"
    payload = {"secrets": {"BORG_PASSPHRASE": {"value": secret}}}
    db = upgraded_from(
        "v2.4.13",
        dialect=dialect,
        rows={
            "agent_jobs": [
                {"id": 7395, "status": "queued", "payload": payload},
                {"id": 7396, "status": "completed", "payload": payload},
            ]
        },
    )
    with Session(db.engine) as session:
        pending = session.get(AgentJob, 7395).payload
        assert "value" not in pending["secrets"]["BORG_PASSPHRASE"]
        assert (
            unseal_job_payload(pending)["secrets"]["BORG_PASSPHRASE"]["value"] == secret
        )
        assert "secrets" not in session.get(AgentJob, 7396).payload
