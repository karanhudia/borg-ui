"""Stale alerts and backup reports per personal service (spec
2026-12-15-user-notification-channels, phase 3)."""

from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from app.database.models import (
    NotificationSettings,
    SystemSettings,
    UserRepositoryPermission,
)
from app.services import backup_monitoring_service
from app.services.backup_monitoring_service import find_stale_repositories
from app.services.notification_service import notification_service
from tests.unit.test_personal_notifications import _grant, _personal, _repo, _switch

NOW = datetime(2026, 12, 16, 12, 0, 0)


@pytest.fixture
def sent():
    """Every delivery as {service_url: body}."""
    deliveries = {}
    with patch("app.services.notification_service.apprise.Apprise") as apprise_cls:

        def make():
            target = {}
            apobj = MagicMock()
            apobj.add.side_effect = lambda url: target.update(url=url)

            def notify(title, body, body_format):
                deliveries[target["url"]] = body
                return True

            apobj.notify.side_effect = notify
            return apobj

        apprise_cls.side_effect = make
        yield deliveries


def _instance(db, **kwargs):
    setting = NotificationSettings(
        name="Ops", service_url="json://ops", enabled=True, **kwargs
    )
    db.add(setting)
    db.commit()
    return setting


def _stale(db):
    return find_stale_repositories(
        db, NOW, stale_after_days=3, include_observe_repos=True
    )


@pytest.mark.unit
class TestPersonalStaleAlert:
    @pytest.mark.asyncio
    async def test_lists_only_repositories_the_owner_can_view(
        self, test_db, test_user, sent
    ):
        _switch(test_db, True)
        alpha = _repo(test_db, "alpha")
        _repo(test_db, "bravo")
        _grant(test_db, test_user, alpha)
        _personal(
            test_db, test_user, service_url="json://mine", notify_on_stale_backup=True
        )
        _instance(test_db, notify_on_stale_backup=True)

        await notification_service.send_stale_backup_alert(test_db, _stale(test_db), 3)

        assert "alpha" in sent["json://mine"] and "bravo" not in sent["json://mine"]
        assert "bravo" in sent["json://ops"]

    @pytest.mark.asyncio
    async def test_follows_the_service_filter(self, test_db, test_user, sent):
        _switch(test_db, True)
        first, second = _repo(test_db, "first"), _repo(test_db, "second")
        _grant(test_db, test_user, first)
        _grant(test_db, test_user, second)
        setting = _personal(
            test_db,
            test_user,
            service_url="json://mine",
            notify_on_stale_backup=True,
            monitor_all_repositories=False,
        )
        setting.repositories = [second]
        test_db.commit()

        await notification_service.send_stale_backup_alert(test_db, _stale(test_db), 3)

        assert "second" in sent["json://mine"] and "first" not in sent["json://mine"]

    @pytest.mark.asyncio
    async def test_not_sent_when_none_of_its_repositories_is_stale(
        self, test_db, test_user, sent
    ):
        _switch(test_db, True)
        _repo(test_db, "bravo")
        _personal(
            test_db, test_user, service_url="json://mine", notify_on_stale_backup=True
        )

        await notification_service.send_stale_backup_alert(test_db, _stale(test_db), 3)

        assert "json://mine" not in sent

    @pytest.mark.asyncio
    async def test_not_sent_while_switch_off(self, test_db, test_user, sent):
        _switch(test_db, False)
        alpha = _repo(test_db, "alpha")
        _grant(test_db, test_user, alpha)
        _personal(
            test_db, test_user, service_url="json://mine", notify_on_stale_backup=True
        )

        await notification_service.send_stale_backup_alert(test_db, _stale(test_db), 3)

        assert sent == {}


@pytest.mark.unit
class TestPersonalBackupReport:
    @pytest.mark.asyncio
    async def test_report_covers_only_viewable_repositories(
        self, test_db, test_user, sent
    ):
        _switch(test_db, True)
        alpha = _repo(test_db, "alpha")
        _repo(test_db, "bravo")
        _grant(test_db, test_user, alpha)
        _personal(
            test_db, test_user, service_url="json://mine", notify_on_backup_report=True
        )
        _instance(test_db, notify_on_backup_report=True)

        await backup_monitoring_service.send_backup_report_now(test_db, NOW)

        mine = sent["json://mine"]
        assert "- Repositories: 1" in mine
        assert "alpha" in mine and "bravo" not in mine
        assert "- Repositories: 2" in sent["json://ops"]

    @pytest.mark.asyncio
    async def test_no_report_for_owner_without_repositories(
        self, test_db, test_user, sent
    ):
        _switch(test_db, True)
        _repo(test_db, "bravo")
        _personal(
            test_db, test_user, service_url="json://mine", notify_on_backup_report=True
        )

        await backup_monitoring_service.send_backup_report_now(test_db, NOW)

        assert "json://mine" not in sent

    @pytest.mark.asyncio
    async def test_no_report_while_switch_off(self, test_db, test_user, sent):
        _switch(test_db, False)
        alpha = _repo(test_db, "alpha")
        _grant(test_db, test_user, alpha)
        _personal(
            test_db, test_user, service_url="json://mine", notify_on_backup_report=True
        )

        await backup_monitoring_service.send_backup_report_now(test_db, NOW)

        assert sent == {}
        assert test_db.query(SystemSettings).first() is not None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_report_after_an_event_ignores_that_events_repository(
    test_db, test_user, sent
):
    """A per repository event leaves its repository id on the setting object;
    a report built later in the same session must not be rechecked against
    it."""
    _switch(test_db, True)
    alpha, bravo = _repo(test_db, "alpha"), _repo(test_db, "bravo")
    _grant(test_db, test_user, alpha)
    _grant(test_db, test_user, bravo)
    # held, as a long-lived session's caller may: the identity map keeps it
    mine = _personal(
        test_db,
        test_user,
        service_url="json://mine",
        notify_on_backup_failure=True,
        notify_on_backup_report=True,
    )
    await notification_service.send_backup_failure(test_db, "bravo", "boom")
    # access to the event's repository goes; the report still covers alpha
    test_db.query(UserRepositoryPermission).filter_by(repository_id=bravo.id).delete()
    test_db.commit()

    await backup_monitoring_service.send_backup_report_now(test_db, NOW)

    assert "alpha" in sent["json://mine"]
    assert mine.id
