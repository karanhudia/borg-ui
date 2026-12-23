"""Released pending grants retain login purpose during the OIDC upgrade."""

import pytest
from sqlalchemy.orm import Session

from app.database.models import OidcExchangeGrant
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "e8c3a5d7b9f1"


@pytest.mark.parametrize("dialect", DIALECTS)
def test_pending_login_grant_survives_security_upgrade(dialect, upgraded_from):
    require_releases()
    db = upgraded_from(
        "v2.4.13",
        dialect=dialect,
        rows={
            "oidc_exchange_grants": [
                {
                    "id": 7394,
                    "grant_id": "pending-release-grant",
                    "username": "release-user",
                }
            ]
        },
    )
    with Session(db.engine) as session:
        grant = session.get(OidcExchangeGrant, 7394)
        assert grant.grant_id == "pending-release-grant"
        assert grant.purpose == "login"
        assert grant.user_id is None
