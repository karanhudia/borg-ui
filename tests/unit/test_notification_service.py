from html import escape

import pytest
from types import SimpleNamespace
from unittest.mock import patch
from app.services.notification_service import notification_service
from app.database.models import (
    NotificationSettings,
    Repository,
    SystemSettings,
    User,
)


@pytest.fixture
def mock_apprise():
    with patch("app.services.notification_service.apprise.Apprise") as mock:
        yield mock


@pytest.fixture
def mock_repository(test_db):
    repo = Repository(name="Test Repo", path="/tmp/test-repo")
    test_db.add(repo)
    test_db.commit()
    test_db.refresh(repo)
    return repo


@pytest.fixture
def email_notification_setting(test_db, mock_repository):
    setting = NotificationSettings(
        name="Email Alert",
        service_url="mailto://user:pass@smtp.example.com",
        enabled=True,
        notify_on_backup_success=True,
        notify_on_backup_failure=True,
        title_prefix="[Borg]",
        monitor_all_repositories=False,  # Important for filtering tests
    )
    setting.repositories.append(mock_repository)
    test_db.add(setting)
    test_db.commit()
    test_db.refresh(setting)
    return setting


@pytest.fixture
def discord_notification_setting(test_db, mock_repository):
    setting = NotificationSettings(
        name="Discord Alert",
        service_url="discord://webhook_id/token",
        enabled=True,
        notify_on_backup_success=True,
        notify_on_backup_failure=True,
    )
    setting.repositories.append(mock_repository)
    test_db.add(setting)
    test_db.commit()
    test_db.refresh(setting)
    return setting


@pytest.mark.asyncio
async def test_send_backup_success_email(
    test_db, mock_apprise, mock_repository, email_notification_setting
):
    """Test sending success notification via Email (HTML format)"""
    # Setup mock
    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    # Action
    stats = {
        "original_size": 1024 * 1024,
        "compressed_size": 512 * 1024,
        "deduplicated_size": 100,
    }
    await notification_service.send_backup_success(
        test_db, mock_repository.name, "archive-2024", stats=stats
    )

    # Assert
    assert apprise_instance.add.call_count == 1
    # Verify mock was called with HTML format
    call_args = apprise_instance.notify.call_args[1]
    assert call_args["title"] == "[Borg] [SUCCESS] Backup Successful"
    assert "1.00 MB" in call_args["body"]  # Formatted original size
    assert "512.00 KB" in call_args["body"]  # Formatted compressed size
    assert "<html>" in call_args["body"]


@pytest.mark.asyncio
async def test_send_backup_failure_discord(
    test_db, mock_apprise, mock_repository, discord_notification_setting
):
    """Test sending failure notification via Discord (Markdown format)"""
    # Setup mock
    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    # Action
    job_id = 123
    error_msg = "Connection timed out"
    await notification_service.send_backup_failure(
        test_db, mock_repository.name, error_msg, job_id=job_id
    )

    # Assert
    assert apprise_instance.add.call_count == 1
    # Verify mock was called with Markdown format (implicit for non-email)
    call_args = apprise_instance.notify.call_args[1]
    assert call_args["title"] == "[FAILED] Backup Failed"
    assert error_msg in call_args["body"]
    assert str(job_id) in call_args["body"]
    assert "```" in call_args["body"]  # Markdown code block


@pytest.mark.asyncio
async def test_send_backup_warning_uses_warning_toggle_only(
    test_db, mock_apprise, mock_repository
):
    setting = NotificationSettings(
        name="Warning Alert",
        service_url="slack://token/channel",
        enabled=True,
        notify_on_backup_success=False,
        notify_on_backup_warning=True,
        monitor_all_repositories=True,
    )
    test_db.add(setting)
    test_db.commit()

    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    await notification_service.send_backup_warning(
        test_db,
        mock_repository.name,
        "archive-warning",
        "File changed while reading",
    )

    assert apprise_instance.notify.call_count == 1
    call_args = apprise_instance.notify.call_args[1]
    assert call_args["title"] == "[WARNING] Backup Completed with Warnings"
    assert "File changed while reading" in call_args["body"]


@pytest.mark.asyncio
async def test_send_backup_warning_not_sent_without_warning_toggle(
    test_db, mock_apprise, mock_repository
):
    setting = NotificationSettings(
        name="Success Only Alert",
        service_url="slack://token/channel",
        enabled=True,
        notify_on_backup_success=True,
        notify_on_backup_warning=False,
        monitor_all_repositories=True,
    )
    test_db.add(setting)
    test_db.commit()

    apprise_instance = mock_apprise.return_value

    await notification_service.send_backup_warning(
        test_db,
        mock_repository.name,
        "archive-warning",
        "File changed while reading",
    )

    apprise_instance.notify.assert_not_called()


@pytest.mark.asyncio
async def test_send_stale_backup_alert_dispatches_plain_body_to_apprise(
    test_db, mock_apprise
):
    setting = NotificationSettings(
        name="Stale Backup Alert",
        service_url="slack://token/channel",
        enabled=True,
        notify_on_stale_backup=True,
    )
    test_db.add(setting)
    test_db.commit()

    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    stale_repository = SimpleNamespace(
        name="Stale Repo",
        mode="full",
        path="/repos/stale",
        reason="stale",
        days_since_backup=5,
    )

    await notification_service.send_stale_backup_alert(
        test_db, [stale_repository], stale_after_days=3
    )

    call_args = apprise_instance.notify.call_args[1]
    assert call_args["title"] == "Backup monitoring alert: 1 stale repository"
    assert "Stale Repo" in call_args["body"]
    assert "/repos/stale" in call_args["body"]


@pytest.mark.asyncio
async def test_send_backup_report_dispatches_plain_body_to_apprise(
    test_db, mock_apprise
):
    setting = NotificationSettings(
        name="Backup Report",
        service_url="slack://token/channel",
        enabled=True,
        notify_on_backup_report=True,
    )
    test_db.add(setting)
    test_db.commit()

    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    await notification_service.send_backup_report(
        test_db, "Borg UI backup report", "Plain report body"
    )

    call_args = apprise_instance.notify.call_args[1]
    assert call_args["title"] == "Borg UI backup report"
    assert call_args["body"] == "Plain report body"


@pytest.mark.asyncio
async def test_repo_filtering(
    test_db, mock_apprise, mock_repository, email_notification_setting
):
    """Test that notifications are NOT sent for excluded repositories"""
    # Setup mock
    apprise_instance = mock_apprise.return_value

    # Create another repo NOT linked to the setting
    other_repo = Repository(name="Other Repo", path="/tmp/other")
    test_db.add(other_repo)
    test_db.commit()

    # Action: Trigge notification for the OTHER repo
    await notification_service.send_backup_success(
        test_db, other_repo.name, "archive-other"
    )

    # Assert: Should NOT call notify because the setting filters to "Test Repo" only
    apprise_instance.notify.assert_not_called()


@pytest.mark.asyncio
async def test_global_repo_setting(
    test_db, mock_apprise, mock_repository, email_notification_setting
):
    """Test that monitor_all_repositories=True ignores filters"""
    # Setup mock
    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    # Enable global monitoring
    email_notification_setting.monitor_all_repositories = True
    email_notification_setting.repositories = []  # Clear specific list
    test_db.commit()

    # Create another repo
    other_repo = Repository(name="New Repo", path="/tmp/new")
    test_db.add(other_repo)
    test_db.commit()

    # Action
    await notification_service.send_backup_success(
        test_db, other_repo.name, "archive-new"
    )

    # Assert: Should call notify because monitor_all_repositories is True
    assert apprise_instance.notify.call_count == 1


# ============================================================================
# Tests for notification enhancements (job name + JSON data)
# ============================================================================

from app.services.notification_service import (
    _is_webhook_service,
    _is_email_service,
    _build_test_notification_failure_message,
    _should_include_json,
    _build_json_data,
    _append_json_to_body,
    _is_json_webhook,
    _sanitize_ssh_url,
)
import json as json_module


class TestHelperFunctions:
    """Tests for notification service helper functions"""

    def test_is_email_service(self):
        """Test email service detection"""
        assert _is_email_service("mailto://user:pass@smtp.gmail.com")
        assert _is_email_service("mailtos://user:pass@smtp.gmail.com")
        assert _is_email_service("smtp://smtp.example.com")
        assert _is_email_service("smtps://smtp.example.com")
        assert not _is_email_service("slack://token/channel")
        assert not _is_email_service("discord://webhook")
        assert not _is_email_service("https://webhook.site/abc123")

    def test_build_test_notification_failure_message_for_ntfys(self):
        message = _build_test_notification_failure_message(
            "ntfys://user:pass@example.com/topic"
        )

        assert "ntfy" in message
        assert "URL format was accepted" in message
        assert "percent-encoded" in message

    def test_build_test_notification_failure_message_for_email(self):
        message = _build_test_notification_failure_message(
            "mailtos://user:pass@smtp.example.com"
        )

        assert "Gmail" in message
        assert "SMTP server is reachable" in message

    def test_is_webhook_service(self):
        """Test webhook service detection"""
        assert _is_webhook_service("http://webhook.site/abc123")
        assert _is_webhook_service("https://webhook.site/abc123")
        assert _is_webhook_service("json://webhook.site/abc123")
        assert _is_webhook_service("jsons://webhook.site/abc123")
        assert _is_webhook_service("form://webhook.site/abc123")
        assert not _is_webhook_service("mailto://user@example.com")
        assert not _is_webhook_service("slack://token")
        assert not _is_webhook_service("discord://webhook")

    def test_should_include_json_for_json_webhooks(self, test_db):
        """Test JSON inclusion for json:// and jsons:// webhooks"""
        setting_jsons = NotificationSettings(
            name="Test", service_url="jsons://webhook.site/abc123", enabled=True
        )
        assert _should_include_json(setting_jsons) is True

        setting_json = NotificationSettings(
            name="Test", service_url="json://myserver.com/webhook", enabled=True
        )
        assert _should_include_json(setting_json) is True

    def test_should_not_include_json_for_other_services(self, test_db):
        """Test JSON exclusion for non-JSON webhook services"""
        setting_slack = NotificationSettings(
            name="Test", service_url="slack://token", enabled=True
        )
        assert _should_include_json(setting_slack) is False

        setting_email = NotificationSettings(
            name="Test", service_url="mailto://user@example.com", enabled=True
        )
        assert _should_include_json(setting_email) is False

    def test_build_json_data(self):
        """Test JSON data building with pretty-print (default)"""
        data = {
            "repository_name": "my-repo",
            "archive_name": "backup-2024-01-30",
            "stats": {"original_size": 1024, "compressed_size": 512},
        }

        result = _build_json_data("backup_success", data)
        parsed = json_module.loads(result)

        assert parsed["event_type"] == "backup_success"
        assert "timestamp" in parsed
        assert parsed["repository_name"] == "my-repo"
        assert parsed["archive_name"] == "backup-2024-01-30"
        assert parsed["stats"]["original_size"] == 1024

        # Default should be pretty-printed with newlines
        assert "\n" in result

    def test_build_json_data_compact(self):
        """Test JSON data building with compact format"""
        data = {"repository_name": "my-repo", "archive_name": "backup-2024-01-30"}

        result = _build_json_data("backup_success", data, compact=True)
        parsed = json_module.loads(result)

        assert parsed["event_type"] == "backup_success"
        assert "timestamp" in parsed
        assert parsed["repository_name"] == "my-repo"

        # Compact format should have no newlines or extra spaces
        assert "\n" not in result
        assert "  " not in result  # No double spaces from indentation

    def test_append_json_to_html_body(self):
        """Test JSON appending to HTML body"""
        # Use the actual structure that _create_html_email generates
        html_body = """<html><body><div>Test content</div>
</body>
</html>"""
        json_data = '{"event": "test", "data": "value"}'

        result = _append_json_to_body(
            html_body, json_data, is_html=True, service_url="mailto://user@example.com"
        )

        assert "<details>" in result
        assert "<summary" in result
        assert "JSON Data" in result
        assert json_data in result
        assert "<pre" in result

    def test_append_json_to_markdown_body(self):
        """Test JSON appending to Markdown body"""
        markdown_body = "**Title**\n\nSome content here"
        json_data = '{"event": "test", "data": "value"}'

        result = _append_json_to_body(
            markdown_body, json_data, is_html=False, service_url="slack://token/channel"
        )

        assert "**JSON Data" in result
        assert "```json" in result
        assert json_data in result
        assert "```" in result

    def test_is_json_webhook(self):
        """Test JSON webhook detection"""
        assert _is_json_webhook("json://webhook.site/abc123")
        assert _is_json_webhook("jsons://webhook.site/abc123")
        assert _is_json_webhook("JSON://WEBHOOK.SITE/ABC")  # Case insensitive
        assert _is_json_webhook("JSONS://example.com")
        assert not _is_json_webhook("https://webhook.site/abc123")
        assert not _is_json_webhook("slack://token/channel")
        assert not _is_json_webhook("mailto://user@example.com")

    def test_append_json_for_json_webhook(self):
        """Test that JSON webhooks receive pure JSON string"""
        body = "Some notification body with details"
        json_data = '{"event": "test", "status": "success", "data": {"key": "value"}}'

        # Test with jsons:// webhook (secure)
        result = _append_json_to_body(
            body, json_data, is_html=False, service_url="jsons://webhook.site/abc123"
        )
        assert result == json_data
        assert "```json" not in result
        assert "**JSON Data" not in result

        # Test with json:// webhook (insecure)
        result = _append_json_to_body(
            body, json_data, is_html=False, service_url="json://myserver.com/webhook"
        )
        assert result == json_data
        assert "```json" not in result

        # Test with HTML format (should still return pure JSON for json webhooks)
        result = _append_json_to_body(
            body, json_data, is_html=True, service_url="jsons://webhook.site/abc123"
        )
        assert result == json_data
        assert "<details>" not in result
        assert "<pre" not in result

    def test_non_json_webhooks_still_get_formatted_json(self):
        """Test that non-JSON webhooks still get markdown/HTML formatted JSON"""
        body = "Some notification body"
        json_data = '{"event": "test"}'

        # Test https:// webhook - should get markdown formatting
        result = _append_json_to_body(
            body, json_data, is_html=False, service_url="https://webhook.site/abc123"
        )
        assert result != json_data
        assert "```json" in result
        assert "**JSON Data" in result

        # Test form:// webhook - should get markdown formatting
        result = _append_json_to_body(
            body, json_data, is_html=False, service_url="form://webhook.site/abc123"
        )
        assert result != json_data
        assert "```json" in result

    def test_sanitize_ssh_url_removes_username(self):
        """Test that SSH URL sanitization removes username to prevent @ mentions"""
        # SSH URL with username
        url = "ssh://u331525-sub1@u331525-sub1.your-storagebox.de:23/home/BorgTestRepoKaran"
        result = _sanitize_ssh_url(url)
        assert (
            result == "ssh://u331525-sub1.your-storagebox.de:23/home/BorgTestRepoKaran"
        )
        assert "@" not in result

        # Another SSH URL
        url = "ssh://user@example.com/path/to/repo"
        result = _sanitize_ssh_url(url)
        assert result == "ssh://example.com/path/to/repo"
        assert "@" not in result

    def test_sanitize_ssh_url_preserves_non_ssh_urls(self):
        """Test that non-SSH URLs are unchanged by sanitization"""
        # Local path
        url = "/local/path/to/repo"
        result = _sanitize_ssh_url(url)
        assert result == "/local/path/to/repo"

        # File URL
        url = "file:///local/path"
        result = _sanitize_ssh_url(url)
        assert result == "file:///local/path"

        # HTTP URL (should not be affected)
        url = "http://example.com/path"
        result = _sanitize_ssh_url(url)
        assert result == "http://example.com/path"

    def test_sanitize_ssh_url_handles_edge_cases(self):
        """Test edge cases for SSH URL sanitization"""
        # URL without username (already clean)
        url = "ssh://host.com:22/path"
        result = _sanitize_ssh_url(url)
        assert result == "ssh://host.com:22/path"

        # SFTP URL with username
        url = "sftp://user@host.com/path"
        result = _sanitize_ssh_url(url)
        assert result == "sftp://host.com/path"

        # Empty string
        url = ""
        result = _sanitize_ssh_url(url)
        assert result == ""


@pytest.mark.asyncio
async def test_job_name_in_title_when_enabled(test_db, mock_apprise, mock_repository):
    """Test that job name appears in title when enabled"""
    # Setup notification setting with job name enabled
    setting = NotificationSettings(
        name="Slack Alert",
        service_url="slack://token/channel",
        enabled=True,
        notify_on_backup_success=True,
        include_job_name_in_title=True,
        monitor_all_repositories=True,
    )
    test_db.add(setting)
    test_db.commit()

    # Setup mock
    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    # Action
    await notification_service.send_backup_success(
        test_db,
        mock_repository.name,
        "archive-2024",
        stats=None,
        completion_time=None,
        job_name="Daily Backup",
    )

    # Assert
    call_args = apprise_instance.notify.call_args[1]
    assert call_args["title"] == "[SUCCESS] Backup Successful - Daily Backup"


@pytest.mark.asyncio
async def test_job_name_not_in_title_when_disabled(
    test_db, mock_apprise, mock_repository
):
    """Test that job name does NOT appear in title when disabled"""
    # Setup notification setting with job name disabled
    setting = NotificationSettings(
        name="Slack Alert",
        service_url="slack://token/channel",
        enabled=True,
        notify_on_backup_success=True,
        include_job_name_in_title=False,
        monitor_all_repositories=True,
    )
    test_db.add(setting)
    test_db.commit()

    # Setup mock
    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    # Action
    await notification_service.send_backup_success(
        test_db,
        mock_repository.name,
        "archive-2024",
        stats=None,
        completion_time=None,
        job_name="Daily Backup",
    )

    # Assert
    call_args = apprise_instance.notify.call_args[1]
    assert call_args["title"] == "[SUCCESS] Backup Successful"
    assert "Daily Backup" not in call_args["title"]


@pytest.mark.asyncio
async def test_json_data_in_body_for_json_webhook(
    test_db, mock_apprise, mock_repository
):
    """Test that JSON data is included in body for JSON webhooks"""
    # Setup notification setting with JSON webhook URL
    setting = NotificationSettings(
        name="JSON Webhook Alert",
        service_url="jsons://webhook.site/test",
        enabled=True,
        notify_on_backup_success=True,
        monitor_all_repositories=True,
    )
    test_db.add(setting)
    test_db.commit()

    # Setup mock
    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    # Action
    stats = {"original_size": 1024, "compressed_size": 512}
    await notification_service.send_backup_success(
        test_db,
        mock_repository.name,
        "archive-2024",
        stats=stats,
        completion_time=None,
        job_name="Daily Backup",
    )

    # Assert
    call_args = apprise_instance.notify.call_args[1]
    body = call_args["body"]

    # Body should be pure compact JSON
    import json as json_module

    parsed = json_module.loads(body)
    assert parsed["event_type"] == "backup_success"
    assert parsed["repository_name"] == mock_repository.name
    assert parsed["archive_name"] == "archive-2024"
    assert parsed["job_name"] == "Daily Backup"
    assert parsed["stats"]["original_size"] == 1024

    # Should NOT contain markdown formatting
    assert "JSON Data" not in body
    assert "```json" not in body


@pytest.mark.asyncio
async def test_json_data_not_in_body_for_non_json_services(
    test_db, mock_apprise, mock_repository
):
    """Test that JSON data is NOT included for non-JSON webhook services"""
    # Setup notification setting with non-JSON service
    setting = NotificationSettings(
        name="Slack Alert",
        service_url="slack://token/channel",
        enabled=True,
        notify_on_backup_success=True,
        monitor_all_repositories=True,
    )
    test_db.add(setting)
    test_db.commit()

    # Setup mock
    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    # Action
    await notification_service.send_backup_success(
        test_db,
        mock_repository.name,
        "archive-2024",
        stats=None,
        completion_time=None,
        job_name="Daily Backup",
    )

    # Assert
    call_args = apprise_instance.notify.call_args[1]
    body = call_args["body"]

    # Check JSON is NOT present
    assert "JSON Data" not in body
    assert "```json" not in body
    assert '"event_type"' not in body


@pytest.mark.asyncio
async def test_json_format_for_json_webhook_uses_compact_format(
    test_db, mock_apprise, mock_repository
):
    """Test that JSON webhooks get compact JSON (not HTML formatted)"""
    # Setup JSON webhook notification
    setting = NotificationSettings(
        name="JSON Webhook Alert",
        service_url="jsons://webhook.site/test",
        enabled=True,
        notify_on_backup_failure=True,
        monitor_all_repositories=True,
    )
    test_db.add(setting)
    test_db.commit()

    # Setup mock
    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    # Action
    await notification_service.send_backup_failure(
        test_db,
        mock_repository.name,
        "Connection error",
        job_id=123,
        job_name="Nightly Backup",
    )

    # Assert
    call_args = apprise_instance.notify.call_args[1]
    body = call_args["body"]

    # Body should be pure compact JSON (no HTML, no markdown)
    import json as json_module

    parsed = json_module.loads(body)
    assert parsed["event_type"] == "backup_failure"
    assert parsed["error_message"] == "Connection error"
    assert parsed["job_name"] == "Nightly Backup"

    # Should NOT contain HTML or markdown formatting
    assert "<details>" not in body
    assert "```json" not in body
    assert "JSON Data" not in body


@pytest.mark.asyncio
async def test_all_notification_methods_support_job_name(
    test_db, mock_apprise, mock_repository
):
    """Test that all notification methods accept job_name parameter"""
    # Setup notification setting
    setting = NotificationSettings(
        name="Test Alert",
        service_url="slack://token/channel",
        enabled=True,
        notify_on_backup_start=True,
        notify_on_backup_success=True,
        notify_on_backup_failure=True,
        notify_on_restore_success=True,
        notify_on_restore_failure=True,
        notify_on_schedule_failure=True,
        notify_on_check_success=True,
        notify_on_check_failure=True,
        notify_on_restore_check_success=True,
        notify_on_restore_check_failure=True,
        include_job_name_in_title=True,
        monitor_all_repositories=True,
    )
    test_db.add(setting)
    test_db.commit()

    # Setup mock
    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    job_name = "Test Job"

    # Test all methods
    await notification_service.send_backup_start(
        test_db, mock_repository.name, "archive", None, None, job_name
    )
    assert "Test Job" in apprise_instance.notify.call_args[1]["title"]

    await notification_service.send_backup_success(
        test_db, mock_repository.name, "archive", None, None, job_name
    )
    assert "Test Job" in apprise_instance.notify.call_args[1]["title"]

    await notification_service.send_backup_failure(
        test_db, mock_repository.name, "error", None, job_name
    )
    assert "Test Job" in apprise_instance.notify.call_args[1]["title"]

    await notification_service.send_restore_success(
        test_db, mock_repository.name, "archive", "/dest", None, job_name
    )
    assert "Test Job" in apprise_instance.notify.call_args[1]["title"]

    await notification_service.send_restore_failure(
        test_db, mock_repository.name, "archive", "error", job_name
    )
    assert "Test Job" in apprise_instance.notify.call_args[1]["title"]

    await notification_service.send_check_completion(
        test_db,
        mock_repository.name,
        "/path",
        "completed",
        None,
        None,
        "manual",
        job_name,
    )
    assert "Test Job" in apprise_instance.notify.call_args[1]["title"]

    await notification_service.send_restore_check_completion(
        test_db,
        mock_repository.name,
        mock_repository.path,
        "completed",
        "probe_paths",
        "archive",
        None,
        None,
        "manual",
        "Test Job",
        ["etc/hostname"],
        False,
    )
    assert "Test Job" in apprise_instance.notify.call_args[1]["title"]


@pytest.mark.asyncio
async def test_restore_check_notification_success(
    test_db, mock_apprise, mock_repository
):
    setting = NotificationSettings(
        name="Restore Check Alerts",
        service_url="slack://token/channel",
        enabled=True,
        notify_on_restore_check_success=True,
        notify_on_restore_check_failure=False,
        monitor_all_repositories=True,
    )
    test_db.add(setting)
    test_db.commit()

    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    await notification_service.send_restore_check_completion(
        test_db,
        mock_repository.name,
        mock_repository.path,
        "completed",
        "probe_paths",
        archive_name="archive-1",
        duration_seconds=75,
        check_type="scheduled",
        probe_paths=["etc/hostname"],
    )

    call_args = apprise_instance.notify.call_args[1]
    assert "Restore Check Completed" in call_args["title"]
    assert "archive-1" in call_args["body"]
    assert "Selected Probe Paths" in call_args["body"]
    assert "etc/hostname" in call_args["body"]


@pytest.mark.asyncio
async def test_restore_check_notification_failure_json_payload(
    test_db, mock_apprise, mock_repository
):
    setting = NotificationSettings(
        name="Restore Check Webhook",
        service_url="jsons://webhook.site/restore-check",
        enabled=True,
        notify_on_restore_check_success=False,
        notify_on_restore_check_failure=True,
        monitor_all_repositories=True,
    )
    test_db.add(setting)
    test_db.commit()

    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    await notification_service.send_restore_check_completion(
        test_db,
        mock_repository.name,
        mock_repository.path,
        "needs_backup",
        "canary",
        error_message="Run a backup first",
        check_type="scheduled",
    )

    body = apprise_instance.notify.call_args[1]["body"]
    parsed = json_module.loads(body)
    assert parsed["event_type"] == "restore_check_needs_backup"
    assert parsed["repository_name"] == mock_repository.name
    assert parsed["status"] == "needs_backup"
    assert parsed["mode"] == "canary"
    assert parsed["error_message"] == "Run a backup first"


@pytest.mark.asyncio
async def test_json_webhook_receives_pure_json(test_db, mock_apprise, mock_repository):
    """Test that JSON webhooks automatically receive pure JSON (compact format)"""
    # Setup JSON webhook notification - JSON is automatic for json:// URLs
    setting = NotificationSettings(
        name="JSON Webhook",
        service_url="jsons://webhook.site/test-123",
        enabled=True,
        notify_on_backup_success=True,
        monitor_all_repositories=True,
    )
    test_db.add(setting)
    test_db.commit()

    # Setup mock
    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    # Action
    stats = {"original_size": 1024, "compressed_size": 512}
    await notification_service.send_backup_success(
        test_db,
        mock_repository.name,
        "archive-2024",
        stats=stats,
        completion_time=None,
        job_name="Daily Backup",
    )

    # Assert
    call_args = apprise_instance.notify.call_args[1]
    body = call_args["body"]

    # Body should be pure JSON string (parseable)
    parsed = json_module.loads(body)
    assert parsed["event_type"] == "backup_success"
    assert parsed["repository_name"] == mock_repository.name
    assert parsed["archive_name"] == "archive-2024"
    assert parsed["job_name"] == "Daily Backup"

    # Should NOT contain markdown formatting
    assert "```json" not in body
    assert "**JSON Data" not in body
    assert "<details>" not in body


@pytest.mark.asyncio
async def test_webhook_json_has_correct_repository_name_when_called_with_path(
    test_db, mock_apprise
):
    """
    Test for bug: When notification is called with repository PATH,
    the JSON webhook should have repository_name as the NAME (not path).

    This simulates the real scenario where backup_service calls
    notification_service.send_backup_start(db, repository_path, ...)
    but the webhook JSON should have the friendly name.
    """
    # Create a repository where name != path (important for this test)
    repo = Repository(name="My Backup Repo", path="/tmp/backup-repo")
    test_db.add(repo)
    test_db.commit()
    test_db.refresh(repo)

    # Setup JSON webhook notification
    setting = NotificationSettings(
        name="JSON Webhook",
        service_url="jsons://webhook.site/test",
        enabled=True,
        notify_on_backup_start=True,
        notify_on_backup_success=True,
        notify_on_backup_failure=True,
        notify_on_restore_success=True,
        monitor_all_repositories=True,
    )
    test_db.add(setting)
    test_db.commit()

    # Setup mock
    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    # ========== Test send_backup_start ==========
    # Call with PATH (this is how backup_service actually calls it)
    await notification_service.send_backup_start(
        test_db,
        repo.path,  # <-- Passing PATH, not name
        "archive-2024",
        source_directories=["/home/user/data"],
        expected_size=1024,
        job_name="Daily Backup",
    )

    # Parse the JSON body
    call_args = apprise_instance.notify.call_args[1]
    body = call_args["body"]
    parsed = json_module.loads(body)

    # Assert: repository_name should be the NAME, not the PATH
    assert parsed["repository_name"] == "My Backup Repo", (
        f"Expected repository_name='My Backup Repo', got '{parsed['repository_name']}'"
    )
    assert parsed["repository_path"] == "/tmp/backup-repo", (
        f"Expected repository_path='/tmp/backup-repo', got '{parsed['repository_path']}'"
    )

    # ========== Test send_backup_success ==========
    await notification_service.send_backup_success(
        test_db,
        repo.path,  # <-- Passing PATH, not name
        "archive-2024",
        stats={"original_size": 1024},
        job_name="Daily Backup",
    )

    body = apprise_instance.notify.call_args[1]["body"]
    parsed = json_module.loads(body)

    assert parsed["repository_name"] == "My Backup Repo", (
        f"Expected repository_name='My Backup Repo', got '{parsed['repository_name']}'"
    )
    assert parsed["repository_path"] == "/tmp/backup-repo"

    # ========== Test send_backup_failure ==========
    await notification_service.send_backup_failure(
        test_db,
        repo.path,  # <-- Passing PATH, not name
        "Test error",
        job_id=123,
        job_name="Daily Backup",
    )

    body = apprise_instance.notify.call_args[1]["body"]
    parsed = json_module.loads(body)

    assert parsed["repository_name"] == "My Backup Repo", (
        f"Expected repository_name='My Backup Repo', got '{parsed['repository_name']}'"
    )
    assert parsed["repository_path"] == "/tmp/backup-repo"

    # ========== Test send_restore_success ==========
    await notification_service.send_restore_success(
        test_db,
        repo.path,  # <-- Passing PATH, not name
        "archive-2024",
        "/restore/dest",
        job_name="Restore Job",
    )

    body = apprise_instance.notify.call_args[1]["body"]
    parsed = json_module.loads(body)

    assert parsed["repository_name"] == "My Backup Repo", (
        f"Expected repository_name='My Backup Repo', got '{parsed['repository_name']}'"
    )
    assert parsed["repository_path"] == "/tmp/backup-repo"


@pytest.mark.asyncio
async def test_ssh_url_sanitization_in_notifications(test_db, mock_apprise):
    """Test that SSH URLs in notifications have username removed to prevent @ mentions"""
    # Create SSH repository with username in path
    ssh_repo = Repository(
        name="SSH Backup Repo",
        path="ssh://u331525-sub1@u331525-sub1.your-storagebox.de:23/home/BorgTestRepoKaran",
    )
    test_db.add(ssh_repo)
    test_db.commit()
    test_db.refresh(ssh_repo)

    # Setup notification setting
    setting = NotificationSettings(
        name="Discord Alert",
        service_url="discord://webhook_id/token",
        enabled=True,
        notify_on_backup_start=True,
        notify_on_backup_success=True,
        notify_on_backup_failure=True,
        notify_on_restore_success=True,
        notify_on_restore_failure=True,
        monitor_all_repositories=True,
    )
    test_db.add(setting)
    test_db.commit()

    # Setup mock
    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    # Test backup_start
    await notification_service.send_backup_start(
        test_db, ssh_repo.name, "archive-2024", source_directories=["/data"]
    )
    call_args = apprise_instance.notify.call_args[1]
    body = call_args["body"]
    assert "ssh://u331525-sub1.your-storagebox.de:23" in body  # Username removed
    # Verify username @ is not in Location line
    for line in body.split("\n"):
        if "Location" in line and "ssh://" in line:
            assert "@" not in line, f"Found @ in Location line: {line}"

    # Test backup_success
    await notification_service.send_backup_success(
        test_db, ssh_repo.name, "archive-2024", stats={"original_size": 1024}
    )
    call_args = apprise_instance.notify.call_args[1]
    body = call_args["body"]
    assert "ssh://u331525-sub1.your-storagebox.de:23" in body
    for line in body.split("\n"):
        if "Location" in line and "ssh://" in line:
            assert "@" not in line, f"Found @ in Location line: {line}"

    # Test backup_failure
    await notification_service.send_backup_failure(
        test_db, ssh_repo.name, "Connection error", job_id=123
    )
    call_args = apprise_instance.notify.call_args[1]
    body = call_args["body"]
    assert "ssh://u331525-sub1.your-storagebox.de:23" in body
    for line in body.split("\n"):
        if "Location" in line and "ssh://" in line:
            assert "@" not in line, f"Found @ in Location line: {line}"

    # Test restore_success
    await notification_service.send_restore_success(
        test_db, ssh_repo.name, "archive-2024", "/restore/dest"
    )
    call_args = apprise_instance.notify.call_args[1]
    body = call_args["body"]
    assert "ssh://u331525-sub1.your-storagebox.de:23" in body
    for line in body.split("\n"):
        if "Location" in line and "ssh://" in line:
            assert "@" not in line, f"Found @ in Location line: {line}"

    # Test restore_failure
    await notification_service.send_restore_failure(
        test_db, ssh_repo.name, "archive-2024", "Restore failed"
    )
    call_args = apprise_instance.notify.call_args[1]
    body = call_args["body"]
    assert "ssh://u331525-sub1.your-storagebox.de:23" in body
    for line in body.split("\n"):
        if "Location" in line and "ssh://" in line:
            assert "@" not in line, f"Found @ in Location line: {line}"


@pytest.mark.asyncio
async def test_local_repo_urls_unchanged(test_db, mock_apprise):
    """Test that local repository paths are not affected by SSH sanitization"""
    # Create local repository
    local_repo = Repository(name="Local Backup Repo", path="/local/path/to/repo")
    test_db.add(local_repo)
    test_db.commit()
    test_db.refresh(local_repo)

    # Setup notification setting
    setting = NotificationSettings(
        name="Slack Alert",
        service_url="slack://token/channel",
        enabled=True,
        notify_on_backup_success=True,
        monitor_all_repositories=True,
    )
    test_db.add(setting)
    test_db.commit()

    # Setup mock
    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    # Test
    await notification_service.send_backup_success(
        test_db, local_repo.name, "archive-2024", stats={"original_size": 1024}
    )

    # Assert - local path should be unchanged
    call_args = apprise_instance.notify.call_args[1]
    body = call_args["body"]
    assert "/local/path/to/repo" in body


@pytest.mark.asyncio
async def test_completed_at_uses_configured_report_timezone(
    test_db, mock_apprise, mock_repository, email_notification_setting
):
    """Completed-at footer renders in backup_reports_timezone, not GMT (issue #771)."""
    from datetime import datetime
    from app.database.models import SystemSettings

    test_db.add(SystemSettings(backup_reports_timezone="Asia/Kolkata"))
    test_db.commit()

    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    # Naive UTC value, exactly as stored on BackupJob.completed_at
    await notification_service.send_backup_success(
        test_db,
        mock_repository.name,
        "archive-2024",
        completion_time=datetime(2025, 11, 9, 14, 56, 53),
    )

    body = apprise_instance.notify.call_args[1]["body"]
    # Asia/Kolkata is UTC+5:30 -> 20:26:53 IST, never the raw 14:56:53 UTC
    assert "Completed at 2025-11-09 20:26:53 IST" in body
    assert "14:56:53" not in body


@pytest.mark.asyncio
async def test_backup_start_and_success_use_same_timezone(
    test_db, mock_apprise, mock_repository
):
    """Started-at and Completed-at must render in the same configured zone."""
    from datetime import datetime
    from app.database.models import SystemSettings

    test_db.add(SystemSettings(backup_reports_timezone="Asia/Kolkata"))
    setting = NotificationSettings(
        name="Both",
        service_url="slack://token/channel",
        enabled=True,
        notify_on_backup_start=True,
        notify_on_backup_success=True,
        monitor_all_repositories=True,
    )
    test_db.add(setting)
    test_db.commit()

    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True

    await notification_service.send_backup_start(
        test_db, mock_repository.name, "archive-2024"
    )
    start_body = apprise_instance.notify.call_args[1]["body"]

    await notification_service.send_backup_success(
        test_db,
        mock_repository.name,
        "archive-2024",
        completion_time=datetime(2025, 11, 9, 14, 56, 53),
    )
    complete_body = apprise_instance.notify.call_args[1]["body"]

    assert "Started at" in start_body and "IST" in start_body
    assert "Completed at 2025-11-09 20:26:53 IST" in complete_body


def test_resolve_report_timezone_invalid_config_falls_back_to_container(test_db):
    """An invalid configured timezone falls through to the container zone, not UTC."""
    from app.database.models import SystemSettings
    from app.services.notification_service import _resolve_report_timezone

    test_db.add(SystemSettings(backup_reports_timezone="Not/AZone"))
    test_db.commit()

    with patch(
        "app.services.notification_service.get_container_timezone",
        return_value="Asia/Kolkata",
    ):
        tz = _resolve_report_timezone(test_db)

    # Invalid configured value must not short-circuit to UTC
    assert str(tz) == "Asia/Kolkata"


@pytest.mark.asyncio
async def test_slow_delivery_does_not_block_event_loop(
    test_db, mock_apprise, mock_repository, discord_notification_setting
):
    """A slow endpoint must not stall the loop or touch the process socket timeout."""
    import asyncio
    import socket
    import time

    baseline_timeout = socket.getdefaulttimeout()
    seen_timeouts = []

    def slow_notify(**kwargs):
        seen_timeouts.append(socket.getdefaulttimeout())
        time.sleep(0.5)
        return True

    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.side_effect = slow_notify

    ticks = 0

    async def heartbeat():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.02)
            ticks += 1

    beat = asyncio.create_task(heartbeat())
    try:
        await notification_service.send_backup_failure(
            test_db, mock_repository.name, "Error", job_id=1
        )
    finally:
        beat.cancel()

    assert ticks >= 10
    assert seen_timeouts == [baseline_timeout]


@pytest.mark.asyncio
async def test_test_notification_does_not_block_event_loop(mock_apprise):
    import asyncio
    import time

    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.side_effect = lambda **kwargs: time.sleep(0.5) or True

    ticks = 0

    async def heartbeat():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.02)
            ticks += 1

    beat = asyncio.create_task(heartbeat())
    try:
        result = await notification_service.test_notification(
            "discord://webhook_id/token"
        )
    finally:
        beat.cancel()

    assert result["success"] is True
    assert ticks >= 10


def _other_session(test_db):
    from sqlalchemy.orm import Session as SASession

    return SASession(bind=test_db.get_bind())


@pytest.mark.asyncio
async def test_setting_deleted_mid_send_keeps_caller_changes(
    test_db, mock_apprise, mock_repository, discord_notification_setting
):
    """Deleting the service being delivered must not roll back the caller's work."""
    setting_id = discord_notification_setting.id

    def notify_then_delete(**kwargs):
        other = _other_session(test_db)
        other.query(NotificationSettings).filter_by(id=setting_id).delete()
        other.commit()
        other.close()
        return True

    mock_apprise.return_value.notify.side_effect = notify_then_delete

    # Pending caller change, like restore_service marking a job completed
    mock_repository.name = "Renamed Repo"
    await notification_service.send_backup_failure(
        test_db, mock_repository.name, "Error", job_id=1
    )
    test_db.commit()

    other = _other_session(test_db)
    assert other.get(Repository, mock_repository.id).name == "Renamed Repo"
    other.close()


@pytest.mark.asyncio
async def test_other_setting_deleted_mid_send_still_reaches_the_rest(
    test_db, mock_apprise, mock_repository
):
    """A service deleted during an earlier delivery is skipped, not fatal."""
    settings = []
    for name in ("First", "Second", "Third"):
        setting = NotificationSettings(
            name=name,
            service_url=f"discord://{name.lower()}/token",
            enabled=True,
            notify_on_backup_failure=True,
            monitor_all_repositories=True,
        )
        test_db.add(setting)
        settings.append(setting)
    test_db.commit()
    second_id = settings[1].id

    delivered = []

    def notify(**kwargs):
        if not delivered:
            other = _other_session(test_db)
            other.query(NotificationSettings).filter_by(id=second_id).delete()
            other.commit()
            other.close()
        delivered.append(kwargs["title"])
        return True

    mock_apprise.return_value.notify.side_effect = notify

    await notification_service.send_backup_failure(
        test_db, mock_repository.name, "Error", job_id=1
    )

    assert len(delivered) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "service_url,is_html,include_json",
    [
        ("mailto://user:pass@smtp.example.com", True, False),
        ("mailto://user:pass@smtp.example.com", True, True),
        ("slack://token/channel", False, True),
    ],
)
async def test_restore_failure_escapes_only_html_notification_values(
    test_db,
    mock_apprise,
    mock_repository,
    service_url,
    is_html,
    include_json,
    monkeypatch,
):
    # Exercise the JSON attachment path even for an HTML transport; the
    # renderer must be safe independently of today's transport-selection policy.
    monkeypatch.setattr(
        "app.services.notification_service._should_include_json",
        lambda setting: include_json,
    )

    mock_repository.name = "<b>repository</b>&name"
    mock_repository.path = "/restore/<i>location</i>&path"
    setting = NotificationSettings(
        name="Restore failure alert",
        service_url=service_url,
        enabled=True,
        notify_on_restore_failure=True,
        monitor_all_repositories=True,
    )
    test_db.add(setting)
    test_db.commit()
    apprise_instance = mock_apprise.return_value
    apprise_instance.add.return_value = True
    apprise_instance.notify.return_value = True
    archive = "<span>archive</span>&name"
    diagnostic = '</pre><img src="https://example.test/image" onerror="alert(1)">&'
    await notification_service.send_restore_failure(
        test_db, mock_repository.name, archive, diagnostic
    )
    body = apprise_instance.notify.call_args.kwargs["body"]
    values = (mock_repository.name, mock_repository.path, archive, diagnostic)
    if is_html:
        assert "<img" not in body
    for value in values:
        if is_html:
            assert value not in body
            assert escape(value, quote=False) in body or escape(value) in body
        else:
            assert value in body


@pytest.mark.parametrize("is_html", [False, True])
def test_json_webhook_keeps_literal_payload_when_diagnostics_contain_html(is_html):
    payload = '{"error_message":"</pre><img src=error>&"}'
    assert (
        _append_json_to_body(
            "body", payload, is_html=is_html, service_url="jsons://example.test/hook"
        )
        == payload
    )


def _marked(name):
    return f'<b>{name}</b> & "{name}"'


# sender, trigger column, arguments after the repository, values the body shows
_NOTIFICATIONS_WITH_OUTSIDE_VALUES = [
    (
        "send_backup_start",
        "notify_on_backup_start",
        {
            "archive_name": _marked("archive"),
            "source_directories": [_marked("source")],
        },
        ["archive", "source"],
    ),
    (
        "send_backup_success",
        "notify_on_backup_success",
        {"archive_name": _marked("archive")},
        ["archive"],
    ),
    (
        "send_backup_failure",
        "notify_on_backup_failure",
        {"error_message": _marked("error")},
        ["error"],
    ),
    (
        "send_backup_warning",
        "notify_on_backup_warning",
        {"archive_name": _marked("archive"), "warning_message": _marked("warning")},
        ["archive", "warning"],
    ),
    (
        "send_restore_success",
        "notify_on_restore_success",
        {"archive_name": _marked("archive"), "target_path": _marked("target")},
        ["archive", "target"],
    ),
    (
        "send_restore_failure",
        "notify_on_restore_failure",
        {"archive_name": _marked("archive"), "error_message": _marked("error")},
        ["archive", "error"],
    ),
    (
        "send_schedule_failure",
        "notify_on_schedule_failure",
        {"schedule_name": _marked("schedule"), "error_message": _marked("error")},
        ["schedule", "error"],
    ),
    (
        "send_restore_check_completion",
        "notify_on_restore_check_failure",
        {
            "repository_path": _marked("path"),
            "status": "failed",
            "mode": "probe_paths",
            "archive_name": _marked("archive"),
            "probe_paths": [_marked("probe")],
            "error_message": _marked("error"),
        },
        ["archive", "probe", "error"],
    ),
    (
        "send_check_completion",
        "notify_on_check_failure",
        {
            "repository_path": _marked("path"),
            "status": "failed",
            "error_message": _marked("error"),
        },
        ["error"],
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("service_url", "is_html"),
    [
        ("mailto://user:pass@smtp.example.com", True),
        ("slack://token/channel", False),
    ],
)
@pytest.mark.parametrize(
    ("sender", "trigger", "arguments", "shown"),
    _NOTIFICATIONS_WITH_OUTSIDE_VALUES,
    ids=[case[0] for case in _NOTIFICATIONS_WITH_OUTSIDE_VALUES],
)
async def test_outside_values_are_escaped_once_in_html_only(
    test_db,
    mock_apprise,
    mock_repository,
    sender,
    trigger,
    arguments,
    shown,
    service_url,
    is_html,
):
    mock_repository.name = _marked("repository")
    mock_repository.path = _marked("path")
    test_db.add(
        NotificationSettings(
            name="Alert",
            service_url=service_url,
            enabled=True,
            monitor_all_repositories=True,
            **{trigger: True},
        )
    )
    test_db.commit()
    mock_apprise.return_value.notify.return_value = True

    await getattr(notification_service, sender)(
        test_db, repository_name=mock_repository.name, **arguments
    )

    body = mock_apprise.return_value.notify.call_args.kwargs["body"]
    for value in map(_marked, ["repository", "path", *shown]):
        if is_html:
            assert escape(value) in body
            assert value not in body
            assert escape(escape(value)) not in body
        else:
            assert value in body
            assert escape(value) not in body
    if is_html:
        # The status badge in the title is markup of our own
        assert '<span style="background-color:' in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sender", "trigger", "arguments"),
    [
        ("send_backup_failure", "notify_on_backup_failure", {"error_message": None}),
        (
            "send_backup_warning",
            "notify_on_backup_warning",
            {"archive_name": "archive", "warning_message": None},
        ),
        (
            "send_restore_failure",
            "notify_on_restore_failure",
            {"archive_name": "archive", "error_message": None},
        ),
    ],
)
async def test_html_mail_is_sent_without_a_message(
    test_db, mock_apprise, mock_repository, sender, trigger, arguments
):
    """A job can end without an error message; its mail still goes out."""
    test_db.add(
        NotificationSettings(
            name="Alert",
            service_url="mailto://user:pass@smtp.example.com",
            enabled=True,
            monitor_all_repositories=True,
            **{trigger: True},
        )
    )
    test_db.commit()
    mock_apprise.return_value.notify.return_value = True

    await getattr(notification_service, sender)(
        test_db, repository_name=mock_repository.name, **arguments
    )

    assert mock_apprise.return_value.notify.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("personal", [False, True])
@pytest.mark.parametrize("sender", ["send_stale_backup_alert", "send_backup_report"])
async def test_plain_bodies_are_escaped_for_mail_only(
    test_db, mock_apprise, mock_repository, sender, personal
):
    """Alerts and reports are plain text, but mail services get them as HTML."""
    owner = None
    if personal:
        owner = User(username="owner", password_hash="x", role="admin", is_active=True)
        test_db.add_all([owner, SystemSettings(personal_notifications_enabled=True)])
        test_db.flush()
    for service_url in ("mailto://user:pass@smtp.example.com", "slack://token/channel"):
        test_db.add(
            NotificationSettings(
                name=service_url,
                service_url=service_url,
                enabled=True,
                monitor_all_repositories=True,
                notify_on_stale_backup=True,
                notify_on_backup_report=True,
                owner_user_id=owner.id if owner else None,
            )
        )
    test_db.commit()
    mock_apprise.return_value.notify.return_value = True
    name = _marked("repository")

    if sender == "send_stale_backup_alert":
        stale = SimpleNamespace(
            id=mock_repository.id,
            name=name,
            mode="full",
            path="/repos/stale",
            reason="stale",
            days_since_backup=5,
        )
        await notification_service.send_stale_backup_alert(test_db, [stale], 3)
    else:
        body = f"Stale:\n- {name}"
        await notification_service.send_backup_report(
            test_db, "Report", body, lambda repository_ids: ("Report", body)
        )

    mail, chat = [
        call.kwargs["body"] for call in mock_apprise.return_value.notify.call_args_list
    ]
    assert name in chat
    assert mail == escape(chat)


@pytest.mark.asyncio
@pytest.mark.parametrize("personal", [False, True])
@pytest.mark.parametrize(
    "path, shown",
    [
        ("ssh://borg@host.example:23/repo", "ssh://host.example:23/repo"),
        ("ssh://borg:p@ss@host.example:23/repo", "ssh://host.example:23/repo"),
        ("/repos/user@stale", "/repos/user@stale"),
        (" ssh://borg:pw@host.example/repo", " ssh://host.example/repo"),
        ("ssh://borg:p w@host.example/a b@c", "ssh://host.example/a b@c"),
        ("ssh://borg@host.example/a://b:c@d", "ssh://host.example/a://b:c@d"),
        ("/repos/a://b:c@d", "/repos/a://b:c@d"),
        ("https://borg:a/b?c#d@e@host.example/r", "https://host.example/r"),
        ("https://host.example:8000/r", "https://host.example:8000/r"),
        (" s3:id:se/c@/ret@https://s3.example/b/r", " s3:https://s3.example/b/r"),
        ("s3:HTTPS://u:p/w@s3.example/b/r", "s3:HTTPS://s3.example/b/r"),
        ("s3://id:secret@s3.example/b/r", "s3://s3.example/b/r"),
        ("b2:profile@/bucket/repo", "b2:/bucket/repo"),
        ("s3:/bucket/a:b", "s3:/bucket/a:b"),
        # Accepted: a path with an `@` is shortened too much
        ("https://host.example/b/a@b", "https://b"),
    ],
)
async def test_stale_backup_alert_shows_the_address_without_its_user_part(
    test_db, mock_apprise, mock_repository, path, shown, personal
):
    owner = None
    if personal:
        owner = User(username="owner", password_hash="x", role="admin", is_active=True)
        test_db.add_all([owner, SystemSettings(personal_notifications_enabled=True)])
        test_db.flush()
    for service_url in ("mailto://user:pass@smtp.example.com", "slack://token/channel"):
        test_db.add(
            NotificationSettings(
                name=service_url,
                service_url=service_url,
                enabled=True,
                monitor_all_repositories=True,
                notify_on_stale_backup=True,
                owner_user_id=owner.id if owner else None,
            )
        )
    test_db.commit()
    mock_apprise.return_value.notify.return_value = True
    stale = SimpleNamespace(
        id=mock_repository.id,
        name="Stale Repo",
        mode="full",
        path=path,
        reason="stale",
        days_since_backup=5,
    )

    await notification_service.send_stale_backup_alert(test_db, [stale], 3)

    mail, chat = [
        call.kwargs["body"] for call in mock_apprise.return_value.notify.call_args_list
    ]
    line = f"- Stale Repo (full): 5 day(s) since latest archive - {shown}"
    assert chat.splitlines()[-1] == line
    assert mail.splitlines()[-1] == line


async def _bodies(test_db, mock_apprise, case, service_urls, repository, path):
    """What the services get for an event of the repository with this path."""
    sender, trigger, arguments, _ = case
    for service_url in service_urls:
        test_db.add(
            NotificationSettings(
                name=service_url,
                service_url=service_url,
                enabled=True,
                monitor_all_repositories=True,
                **{trigger: True},
            )
        )
    test_db.commit()
    mock_apprise.return_value.notify.return_value = True
    if "repository_path" in arguments:
        arguments = {**arguments, "repository_path": path}

    await getattr(notification_service, sender)(
        test_db, repository_name=repository, **arguments
    )

    return [
        call.kwargs["body"] for call in mock_apprise.return_value.notify.call_args_list
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path, shown",
    [
        ("ssh://borg:p@ss@host.example:23/repo", "ssh://borg@host.example:23/repo"),
        ("ssh://borg:a:b@host.example/repo", "ssh://borg@host.example/repo"),
        ("ssh://borg@host.example:23/repo", "ssh://borg@host.example:23/repo"),
        ("ssh://borg@[::1]:23/a:b@c", "ssh://borg@[::1]:23/a:b@c"),
        ("borg@host.example:repo", "borg@host.example:repo"),
        ("/repos/a:b@c", "/repos/a:b@c"),
        (" ssh://borg:pw@host.example/repo", " ssh://borg@host.example/repo"),
        ("ssh://borg:p w@host.example/a b@c", "ssh://borg@host.example/a b@c"),
        ("ssh://borg:pw@host.example/a://b:c@d", "ssh://borg@host.example/a://b:c@d"),
        ("/repos/a://b:c@d", "/repos/a://b:c@d"),
        ("https://borg:a/b?c#d@e@host.example/r", "https://borg@host.example/r"),
        ("https://borg@host.example:8000/r", "https://borg@host.example:8000/r"),
        (" s3:id:se/c@/ret@https://s3.example/b/r", " s3:id@https://s3.example/b/r"),
        ("s3:HTTPS://u:p/w@s3.example/b/r", "s3:HTTPS://u@s3.example/b/r"),
        ("s3://id:secret@s3.example/b/r", "s3://id@s3.example/b/r"),
        ("b2:profile@/bucket/repo", "b2:profile@/bucket/repo"),
        ("s3:/bucket/a:b", "s3:/bucket/a:b"),
        # Accepted: a path with an `@` is shortened too much
        ("https://borg@host.example/b/a@b", "https://borg@b"),
    ],
)
@pytest.mark.parametrize(
    "case",
    _NOTIFICATIONS_WITH_OUTSIDE_VALUES,
    ids=[case[0] for case in _NOTIFICATIONS_WITH_OUTSIDE_VALUES],
)
async def test_json_address_has_no_password(
    test_db, mock_apprise, mock_repository, case, path, shown
):
    mock_repository.path = path

    [body] = await _bodies(
        test_db, mock_apprise, case, ["jsons://hook.example/x"], "Test Repo", path
    )

    data = json_module.loads(body)
    assert data["repository_name"] == "Test Repo"
    assert data["repository_path"] == shown


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    # the two check senders get the name and the path from the repository
    [c for c in _NOTIFICATIONS_WITH_OUTSIDE_VALUES if "repository_path" not in c[2]],
    ids=lambda case: case[0],
)
async def test_address_of_an_unknown_repository_is_shortened(
    test_db, mock_apprise, case
):
    """Without a repository row the events show the value they were given."""
    path = "ssh://borg:p@ss@host.example:23/repo"

    mail, chat, webhook = await _bodies(
        test_db,
        mock_apprise,
        case,
        [
            "mailto://user:pass@smtp.example.com",
            "slack://token/channel",
            "jsons://hook.example/x",
        ],
        path,
        path,
    )

    for body in (mail, chat):
        assert "ssh://host.example:23/repo" in body
        assert "p@ss" not in body
    data = json_module.loads(webhook)
    assert data["repository_name"] == "ssh://borg@host.example:23/repo"
    assert data["repository_path"] == "ssh://borg@host.example:23/repo"


@pytest.mark.asyncio
async def test_schedule_failure_without_a_repository_is_sent(test_db, mock_apprise):
    arguments = {"schedule_name": "nightly", "error_message": "error"}
    case = ("send_schedule_failure", "notify_on_schedule_failure", arguments, [])

    _, webhook = await _bodies(
        test_db,
        mock_apprise,
        case,
        ["slack://token/channel", "jsons://hook.example/x"],
        None,
        None,
    )

    assert json_module.loads(webhook)["repository_path"] is None
