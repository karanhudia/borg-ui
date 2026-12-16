"""Personal notification services (spec 2026-12-15-user-notification-channels)."""

from unittest.mock import AsyncMock, patch

import pytest

from app.core.security import create_access_token
from app.database.models import (
    NotificationSettings,
    Repository,
    SystemSettings,
    User,
    UserRepositoryPermission,
)
from app.services.notification_service import notification_service

API = "/api/personal-notifications"


def _switch(db, on: bool):
    settings = db.query(SystemSettings).first()
    if settings is None:
        settings = SystemSettings()
        db.add(settings)
    settings.personal_notifications_enabled = on
    db.commit()


def _repo(db, name):
    repo = Repository(name=name, path=f"/tmp/{name}")
    db.add(repo)
    db.commit()
    return repo


def _grant(db, user, repo, role="viewer"):
    db.add(UserRepositoryPermission(user_id=user.id, repository_id=repo.id, role=role))
    db.commit()


def _personal(db, owner, **kwargs):
    setting = NotificationSettings(
        name=kwargs.pop("name", "Mine"),
        service_url=kwargs.pop("service_url", "slack://token/"),
        enabled=True,
        owner_user_id=owner.id,
        **kwargs,
    )
    db.add(setting)
    db.commit()
    return setting


@pytest.fixture
def other_user(test_db, fixture_password_hashes):
    user = User(
        username="other",
        password_hash=fixture_password_hashes["testpass123"],
        is_active=True,
        role="viewer",
    )
    test_db.add(user)
    test_db.commit()
    return user


@pytest.fixture
def other_headers(other_user):
    token = create_access_token(data={"sub": other_user.username})
    return {"X-Borg-Authorization": f"Bearer {token}"}


@pytest.mark.unit
class TestPersonalNotificationsAPI:
    def test_create_refused_while_switch_off(self, test_client, test_db, auth_headers):
        _switch(test_db, False)
        response = test_client.post(
            API,
            json={"name": "Mine", "service_url": "slack://t/"},
            headers=auth_headers,
        )
        assert response.status_code == 403

    def test_viewer_creates_and_lists_own_only(
        self, test_client, test_db, test_user, other_user, auth_headers
    ):
        _switch(test_db, True)
        _personal(test_db, other_user, name="Theirs")
        response = test_client.post(
            API,
            json={
                "name": "Mine",
                "service_url": "slack://t/",
                "notify_on_backup_report": True,
                "notify_on_stale_backup": True,
            },
            headers=auth_headers,
        )
        assert response.status_code == 201
        created = test_db.get(NotificationSettings, response.json()["id"])
        assert created.owner_user_id == test_user.id
        # multi-repository messages are not built per user yet (phase 3)
        assert created.notify_on_backup_report is False
        assert created.notify_on_stale_backup is False

        names = [s["name"] for s in test_client.get(API, headers=auth_headers).json()]
        assert names == ["Mine"]

    def test_other_users_service_is_not_found(
        self, test_client, test_db, other_user, auth_headers
    ):
        _switch(test_db, True)
        theirs = _personal(test_db, other_user)
        assert (
            test_client.put(
                f"{API}/{theirs.id}", json={"name": "x"}, headers=auth_headers
            ).status_code
            == 404
        )
        assert (
            test_client.delete(f"{API}/{theirs.id}", headers=auth_headers).status_code
            == 404
        )

    def test_instance_service_is_not_reachable(
        self, test_client, test_db, auth_headers
    ):
        _switch(test_db, True)
        instance = NotificationSettings(name="Ops", service_url="slack://ops/")
        test_db.add(instance)
        test_db.commit()
        assert (
            test_client.delete(f"{API}/{instance.id}", headers=auth_headers).status_code
            == 404
        )

    def test_repository_filter_limited_to_viewable(
        self, test_client, test_db, test_user, auth_headers
    ):
        _switch(test_db, True)
        mine = _repo(test_db, "mine")
        hidden = _repo(test_db, "hidden")
        _grant(test_db, test_user, mine)
        body = {
            "name": "Mine",
            "service_url": "slack://t/",
            "monitor_all_repositories": False,
        }
        refused = test_client.post(
            API,
            json={**body, "repository_ids": [mine.id, hidden.id]},
            headers=auth_headers,
        )
        assert refused.status_code == 400
        ok = test_client.post(
            API, json={**body, "repository_ids": [mine.id]}, headers=auth_headers
        )
        assert ok.status_code == 201
        assert [r["id"] for r in ok.json()["repositories"]] == [mine.id]

    def test_delete_works_with_switch_off(
        self, test_client, test_db, test_user, auth_headers
    ):
        _switch(test_db, False)
        mine = _personal(test_db, test_user)
        assert test_client.get(API, headers=auth_headers).status_code == 200
        assert (
            test_client.delete(f"{API}/{mine.id}", headers=auth_headers).status_code
            == 204
        )

    def test_test_endpoint_needs_switch(self, test_client, test_db, auth_headers):
        _switch(test_db, False)
        body = {"service_url": "slack://t/"}
        assert (
            test_client.post(f"{API}/test", json=body, headers=auth_headers).status_code
            == 403
        )
        _switch(test_db, True)
        with patch(
            "app.api.personal_notifications.notification_service.test_notification",
            new=AsyncMock(return_value={"success": True}),
        ):
            response = test_client.post(f"{API}/test", json=body, headers=auth_headers)
        assert response.status_code == 200

    def test_instance_api_hides_personal_services(
        self, test_client, test_db, test_user, admin_headers
    ):
        mine = _personal(test_db, test_user)
        assert test_client.get("/api/notifications", headers=admin_headers).json() == []
        assert (
            test_client.get(
                f"/api/notifications/{mine.id}", headers=admin_headers
            ).status_code
            == 404
        )

    def test_deleting_user_deletes_their_services(self, test_db, test_user):
        mine_id = _personal(test_db, test_user).id
        test_db.delete(test_user)
        test_db.commit()
        test_db.expunge_all()
        assert test_db.get(NotificationSettings, mine_id) is None


@pytest.fixture
def mock_apprise():
    with patch("app.services.notification_service.apprise.Apprise") as mock:
        mock.return_value.notify.return_value = True
        yield mock


@pytest.mark.unit
class TestPersonalDelivery:
    async def _fail(self, db, repo):
        await notification_service.send_backup_failure(db, repo.name, "boom")

    @pytest.mark.asyncio
    async def test_sent_when_owner_can_view(self, test_db, test_user, mock_apprise):
        _switch(test_db, True)
        repo = _repo(test_db, "seen")
        _grant(test_db, test_user, repo)
        _personal(test_db, test_user, notify_on_backup_failure=True)
        await self._fail(test_db, repo)
        assert mock_apprise.return_value.notify.call_count == 1

    @pytest.mark.asyncio
    async def test_not_sent_for_repository_owner_cannot_view(
        self, test_db, test_user, mock_apprise
    ):
        _switch(test_db, True)
        repo = _repo(test_db, "unseen")
        _personal(test_db, test_user, notify_on_backup_failure=True)
        await self._fail(test_db, repo)
        mock_apprise.return_value.notify.assert_not_called()

    @pytest.mark.asyncio
    async def test_not_sent_while_switch_off(self, test_db, test_user, mock_apprise):
        _switch(test_db, False)
        repo = _repo(test_db, "seen")
        _grant(test_db, test_user, repo)
        _personal(test_db, test_user, notify_on_backup_failure=True)
        await self._fail(test_db, repo)
        mock_apprise.return_value.notify.assert_not_called()

    @pytest.mark.asyncio
    async def test_not_sent_to_inactive_owner(self, test_db, test_user, mock_apprise):
        _switch(test_db, True)
        repo = _repo(test_db, "seen")
        _grant(test_db, test_user, repo)
        _personal(test_db, test_user, notify_on_backup_failure=True)
        test_user.is_active = False
        test_db.commit()
        await self._fail(test_db, repo)
        mock_apprise.return_value.notify.assert_not_called()

    @pytest.mark.asyncio
    async def test_admin_owner_sees_every_repository(
        self, test_db, admin_user, mock_apprise
    ):
        _switch(test_db, True)
        repo = _repo(test_db, "any")
        _personal(test_db, admin_user, notify_on_backup_failure=True)
        await self._fail(test_db, repo)
        assert mock_apprise.return_value.notify.call_count == 1

    @pytest.mark.asyncio
    async def test_multi_repository_messages_skip_personal(
        self, test_db, admin_user, mock_apprise
    ):
        _switch(test_db, True)
        _personal(test_db, admin_user, notify_on_backup_report=True)
        await notification_service.send_backup_report(test_db, "Report", "body")
        mock_apprise.return_value.notify.assert_not_called()


@pytest.mark.unit
def test_admin_turns_switch_on_through_system_settings(
    test_client, test_db, admin_headers
):
    _switch(test_db, False)
    response = test_client.put(
        "/api/settings/system",
        json={"personal_notifications_enabled": True},
        headers=admin_headers,
    )
    assert response.status_code == 200
    body = test_client.get("/api/settings/system", headers=admin_headers).json()
    assert body["settings"]["personal_notifications_enabled"] is True


@pytest.mark.unit
def test_update_rejects_null_for_required_fields(
    test_client, test_db, test_user, auth_headers
):
    _switch(test_db, True)
    mine = _personal(test_db, test_user, title_prefix="[x]")
    refused = test_client.put(
        f"{API}/{mine.id}", json={"enabled": None}, headers=auth_headers
    )
    assert refused.status_code == 422
    cleared = test_client.put(
        f"{API}/{mine.id}", json={"title_prefix": None}, headers=auth_headers
    )
    assert cleared.status_code == 200
    assert cleared.json()["title_prefix"] is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_not_sent_when_event_names_two_repositories(
    test_db, test_user, mock_apprise
):
    """A name equal to another repository's path cannot borrow its access."""
    _switch(test_db, True)
    seen = Repository(name="/srv/shared", path="/srv/seen")
    hidden = Repository(name="hidden", path="/srv/shared")
    test_db.add_all([seen, hidden])
    test_db.commit()
    _grant(test_db, test_user, seen)
    _personal(test_db, test_user, notify_on_backup_failure=True)
    await notification_service.send_backup_failure(test_db, "/srv/shared", "boom")
    mock_apprise.return_value.notify.assert_not_called()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_queued_delivery_rechecks_access(test_db, test_user, mock_apprise):
    """Access revoked while an earlier delivery runs stops the queued one."""
    _switch(test_db, True)
    repo = _repo(test_db, "seen")
    _grant(test_db, test_user, repo)
    instance = NotificationSettings(
        name="Ops", service_url="slack://ops/", notify_on_backup_failure=True
    )
    test_db.add(instance)
    test_db.commit()
    _personal(test_db, test_user, notify_on_backup_failure=True)

    def revoke(**kwargs):
        test_db.query(UserRepositoryPermission).delete()
        test_db.commit()
        return True

    mock_apprise.return_value.notify.side_effect = revoke
    await notification_service.send_backup_failure(test_db, repo.name, "boom")
    assert mock_apprise.return_value.notify.call_count == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_queued_delivery_rechecks_the_event_repository_not_its_name(
    test_db, test_user, mock_apprise
):
    """A rename while delivery waits cannot move the recheck to another repo."""
    _switch(test_db, True)
    event_repo = _repo(test_db, "b")
    other = _repo(test_db, "a")
    _grant(test_db, test_user, event_repo)
    _grant(test_db, test_user, other)
    instance = NotificationSettings(
        name="Ops", service_url="slack://ops/", notify_on_backup_failure=True
    )
    test_db.add(instance)
    test_db.commit()
    _personal(test_db, test_user, notify_on_backup_failure=True)

    def swap_names_and_revoke(**kwargs):
        test_db.get(Repository, event_repo.id).name = "b-old"
        test_db.flush()
        test_db.get(Repository, other.id).name = "b"
        test_db.query(UserRepositoryPermission).filter_by(
            repository_id=event_repo.id
        ).delete()
        test_db.commit()
        return True

    mock_apprise.return_value.notify.side_effect = swap_names_and_revoke
    await notification_service.send_backup_failure(test_db, "b", "boom")
    assert mock_apprise.return_value.notify.call_count == 1
