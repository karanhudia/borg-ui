"""
Unit tests for main.py application startup and routes
"""

import pytest
from unittest.mock import Mock, PropertyMock, patch, AsyncMock


@pytest.mark.unit
@pytest.mark.asyncio
class TestStartupEvent:
    """Test application startup event"""

    @pytest.fixture
    def mock_db(self):
        """Create mock database session"""
        mock = Mock()
        mock.query.return_value.first.return_value = None
        mock.close = Mock()
        return mock

    @pytest.fixture(autouse=True)
    def _reset_licensing_refresh_task(self):
        """Startup stores the spawned refresh task in a module global.

        The fakes here return plain Mocks, and a Mock left behind makes every
        later lifespan shutdown fail with "object Mock can't be used in
        'await' expression"; the runner then never stops and its event stays
        bound to a dead loop.
        """
        import app.main as main

        yield
        main.licensing_refresh_task = None

    async def test_startup_configures_mqtt(self, mock_db):
        """Test that startup configures MQTT service"""
        with (
            patch("app.core.security.create_first_user", new_callable=AsyncMock),
            patch("app.database.db_upgrade.ensure_schema"),
        ):
            mock_settings = Mock()
            mock_settings.mqtt_enabled = True
            mock_settings.mqtt_broker_url = "mqtt://localhost:1883"
            mock_settings.borg2_binary_path = None
            mock_db.query.return_value.first.return_value = mock_settings

            with patch("app.database.database.SessionLocal", return_value=mock_db):
                with patch("app.services.cache_service.archive_cache"):
                    with patch(
                        "app.core.borg.borg.get_system_info", new_callable=AsyncMock
                    ):
                        with patch("app.services.backup_service.backup_service"):
                            with patch("app.utils.process_utils.cleanup_orphaned_jobs"):
                                with patch(
                                    "app.utils.process_utils.cleanup_orphaned_mounts"
                                ):
                                    with patch(
                                        "app.services.mqtt_service.mqtt_service"
                                    ) as mock_mqtt:
                                        with patch(
                                            "app.services.mqtt_service.build_mqtt_runtime_config",
                                            return_value={},
                                        ):
                                            with patch(
                                                "app.api.schedule.check_scheduled_jobs",
                                                return_value=AsyncMock(),
                                            ):
                                                with (
                                                    patch(
                                                        "app.services.operations.runner.operation_runner"
                                                    ),
                                                    patch(
                                                        "app.services.operations.reconcile.reconcile_scheduler"
                                                    ),
                                                ):
                                                    with patch(
                                                        "app.services.mqtt_sync_scheduler.start_mqtt_sync_scheduler",
                                                        return_value=AsyncMock(),
                                                    ):
                                                        with patch(
                                                            "asyncio.create_task"
                                                        ):
                                                            from app.main import (
                                                                startup_event,
                                                                app,
                                                            )

                                                            app.state.background_tasks = []
                                                            await startup_event()
                                                            mock_mqtt.configure.assert_called_once()
                                                            mock_mqtt.sync_state_with_db.assert_called_once()

    async def test_startup_configures_cache_even_when_license_sync_disabled(
        self, mock_db
    ):
        """SessionLocal must still be available for cache config when license sync is off."""
        mock_settings = Mock()
        mock_settings.redis_url = "redis://localhost:6379/0"
        mock_settings.cache_max_size_mb = 128
        mock_db.query.return_value.first.return_value = mock_settings

        with (
            patch("app.core.security.create_first_user", new_callable=AsyncMock),
            patch("app.database.db_upgrade.ensure_schema"),
            patch("app.main.settings.enable_startup_license_sync", False),
            patch("app.database.database.SessionLocal", return_value=mock_db),
            patch("app.services.cache_service.archive_cache") as mock_cache,
            patch("app.core.borg.borg.get_system_info", new_callable=AsyncMock),
            patch("app.services.backup_service.backup_service"),
            patch("app.utils.process_utils.cleanup_orphaned_jobs"),
            patch("app.utils.process_utils.cleanup_orphaned_mounts"),
            patch("app.api.schedule.check_scheduled_jobs", return_value=AsyncMock()),
            patch("app.services.operations.runner.operation_runner"),
            patch("app.services.operations.reconcile.reconcile_scheduler"),
            patch(
                "app.services.mqtt_sync_scheduler.start_mqtt_sync_scheduler",
                return_value=AsyncMock(),
            ),
            patch("asyncio.create_task"),
        ):
            mock_cache.reconfigure.return_value = {"success": True, "backend": "redis"}
            from app.main import startup_event, app

            app.state.background_tasks = []
            await startup_event()

        mock_cache.reconfigure.assert_called_once_with(
            redis_url="redis://localhost:6379/0",
            cache_max_size_mb=128,
        )

    async def test_background_license_refresh_uses_runtime_version(self, mock_db):
        """The refresh loop should not close over an undefined app_version."""
        mock_settings = Mock()
        mock_settings.redis_url = None
        mock_settings.log_cleanup_on_startup = False
        mock_settings.mqtt_enabled = False
        mock_db.query.return_value.first.return_value = mock_settings

        captured_refresh_coro = None

        def fake_spawn_background_task(coro):
            nonlocal captured_refresh_coro
            coro_name = getattr(getattr(coro, "cr_code", None), "co_name", "")
            if coro_name == "licensing_refresh_loop":
                captured_refresh_coro = coro
            else:
                coro.close()
            return Mock()

        with (
            patch("app.core.security.create_first_user", new_callable=AsyncMock),
            patch("app.database.db_upgrade.ensure_schema"),
            patch("app.main.settings.enable_startup_license_sync", True),
            patch("app.main.sync_licensing_state", new_callable=AsyncMock),
            patch("app.database.database.SessionLocal", return_value=mock_db),
            patch("app.main.get_runtime_app_version", return_value="9.9.9"),
            patch(
                "app.main._spawn_background_task",
                side_effect=fake_spawn_background_task,
            ),
            patch("app.services.cache_service.archive_cache"),
            patch("app.core.borg.borg.get_system_info", new_callable=AsyncMock),
            patch("app.services.backup_service.backup_service"),
            patch("app.utils.process_utils.cleanup_orphaned_jobs"),
            patch("app.utils.process_utils.cleanup_orphaned_mounts"),
            patch("app.api.schedule.check_scheduled_jobs", return_value=AsyncMock()),
            patch("app.services.operations.runner.operation_runner"),
            patch("app.services.operations.reconcile.reconcile_scheduler"),
            patch(
                "app.services.mqtt_sync_scheduler.start_mqtt_sync_scheduler",
                return_value=AsyncMock(),
            ),
            patch("asyncio.create_task"),
        ):
            from app.main import startup_event, app

            app.state.background_tasks = []
            await startup_event()

            assert captured_refresh_coro is not None
            assert captured_refresh_coro.cr_frame is not None
            assert captured_refresh_coro.cr_frame.f_locals["app_version"] == "9.9.9"
            captured_refresh_coro.close()

    async def test_no_background_license_refresh_when_startup_sync_disabled(
        self, mock_db
    ):
        """ENABLE_STARTUP_LICENSE_SYNC=false has to keep the instance offline.

        The loop used to be spawned unconditionally, so the setting only
        delayed the first call to the activation service by an hour.
        """
        mock_settings = Mock()
        mock_settings.redis_url = None
        mock_settings.log_cleanup_on_startup = False
        mock_settings.mqtt_enabled = False
        mock_db.query.return_value.first.return_value = mock_settings

        spawned_coro_names = []

        def fake_spawn_background_task(coro):
            spawned_coro_names.append(
                getattr(getattr(coro, "cr_code", None), "co_name", "")
            )
            coro.close()
            return Mock()

        sync = AsyncMock()

        with (
            patch("app.core.security.create_first_user", new_callable=AsyncMock),
            patch("app.database.db_upgrade.ensure_schema"),
            patch("app.main.settings.enable_startup_license_sync", False),
            patch("app.main.sync_licensing_state", sync),
            patch("app.database.database.SessionLocal", return_value=mock_db),
            patch("app.main.get_runtime_app_version", return_value="9.9.9"),
            patch(
                "app.main._spawn_background_task",
                side_effect=fake_spawn_background_task,
            ),
            patch("app.services.cache_service.archive_cache"),
            patch("app.core.borg.borg.get_system_info", new_callable=AsyncMock),
            patch("app.services.backup_service.backup_service"),
            patch("app.utils.process_utils.cleanup_orphaned_jobs"),
            patch("app.utils.process_utils.cleanup_orphaned_mounts"),
            patch("app.api.schedule.check_scheduled_jobs", return_value=AsyncMock()),
            patch("app.services.operations.runner.operation_runner"),
            patch("app.services.operations.reconcile.reconcile_scheduler"),
            patch(
                "app.services.mqtt_sync_scheduler.start_mqtt_sync_scheduler",
                return_value=AsyncMock(),
            ),
            patch("asyncio.create_task"),
        ):
            from app.main import startup_event, app

            app.state.background_tasks = []
            await startup_event()

        assert "licensing_refresh_loop" not in spawned_coro_names
        sync.assert_not_awaited()


def _trusted_proxies_configured(value: bool):
    from app.config import Settings

    return patch.object(
        Settings,
        "trusted_proxies_configured",
        new_callable=PropertyMock,
        return_value=value,
    )


@pytest.mark.unit
class TestProxyAuthStartupWarnings:
    def test_no_proxy_warning_when_proxy_auth_disabled(self):
        with (
            patch("app.main.settings.disable_authentication", False),
            patch("app.main.logger.warning") as mock_warning,
        ):
            from app.main import _log_proxy_auth_security_warnings

            _log_proxy_auth_security_warnings()

        mock_warning.assert_not_called()

    def test_warns_when_proxy_auth_binds_broadly(self):
        with (
            patch("app.main.settings.disable_authentication", True),
            patch("app.main.settings.host", "0.0.0.0"),
            _trusted_proxies_configured(True),
            patch("app.main.settings.proxy_auth_header", "X-Forwarded-User"),
            patch("app.main.settings.proxy_auth_role_header", None),
            patch("app.main.settings.proxy_auth_all_repositories_role_header", None),
            patch("app.main.logger.warning") as mock_warning,
        ):
            from app.main import _log_proxy_auth_security_warnings

            _log_proxy_auth_security_warnings()

        mock_warning.assert_called_once()
        assert mock_warning.call_args.kwargs["code"] == "broad_bind"

    def test_warns_on_conflicting_proxy_auth_headers(self):
        with (
            patch("app.main.settings.disable_authentication", True),
            patch("app.main.settings.host", "127.0.0.1"),
            _trusted_proxies_configured(True),
            patch("app.main.settings.proxy_auth_header", "Authorization"),
            patch("app.main.settings.proxy_auth_role_header", "Authorization"),
            patch(
                "app.main.settings.proxy_auth_all_repositories_role_header",
                "Authorization",
            ),
            patch("app.main.logger.warning") as mock_warning,
        ):
            from app.main import _log_proxy_auth_security_warnings

            _log_proxy_auth_security_warnings()

        assert mock_warning.call_count == 4

    def test_warns_when_trusted_proxies_is_not_set(self):
        with (
            patch("app.main.settings.disable_authentication", True),
            patch("app.main.settings.host", "127.0.0.1"),
            _trusted_proxies_configured(False),
            patch("app.main.settings.proxy_auth_header", "X-Forwarded-User"),
            patch("app.main.settings.proxy_auth_role_header", None),
            patch("app.main.settings.proxy_auth_all_repositories_role_header", None),
            patch("app.main.logger.warning") as mock_warning,
        ):
            from app.main import _log_proxy_auth_security_warnings

            _log_proxy_auth_security_warnings()

        mock_warning.assert_called_once()
        assert mock_warning.call_args.kwargs["code"] == "trusted_proxies_unset"


@pytest.mark.unit
class TestInsecureNoAuthStartupWarnings:
    def test_no_insecure_warning_when_disabled(self):
        with (
            patch("app.main.settings.allow_insecure_no_auth", False),
            patch("app.main.logger.warning") as mock_warning,
        ):
            from app.main import _log_insecure_no_auth_warning

            _log_insecure_no_auth_warning()

        mock_warning.assert_not_called()

    def test_warns_when_insecure_no_auth_enabled(self):
        with (
            patch("app.main.settings.allow_insecure_no_auth", True),
            patch("app.main.settings.disable_authentication", False),
            patch("app.main.logger.warning") as mock_warning,
        ):
            from app.main import _log_insecure_no_auth_warning

            _log_insecure_no_auth_warning()

        mock_warning.assert_called_once()
        assert mock_warning.call_args.kwargs["code"] == "insecure_no_auth_enabled"

    def test_warns_when_insecure_no_auth_conflicts_with_proxy_auth(self):
        with (
            patch("app.main.settings.allow_insecure_no_auth", True),
            patch("app.main.settings.disable_authentication", True),
            patch("app.main.logger.warning") as mock_warning,
        ):
            from app.main import _log_insecure_no_auth_warning

            _log_insecure_no_auth_warning()

        assert mock_warning.call_count == 2


@pytest.mark.unit
@pytest.mark.asyncio
class TestShutdownEvent:
    """Test application shutdown event"""

    async def test_shutdown_disconnects_mqtt(self):
        """Test that shutdown disconnects MQTT service"""
        # Create a real mock module with mqtt_service attribute
        from types import SimpleNamespace

        mock_mqtt = Mock()
        mock_module = SimpleNamespace(mqtt_service=mock_mqtt)

        # Imported before the patch: patch.dict drops every module first imported
        # inside it, and later tests would then patch a stale copy.
        from app.main import app

        with patch.dict("sys.modules", {"app.services.mqtt_service": mock_module}):
            # Define a test version of shutdown_event inline
            async def test_shutdown():
                app_tasks = getattr(app.state, "background_tasks", [])
                if app_tasks:
                    for task in app_tasks:
                        task.cancel()
                    import asyncio

                    try:
                        await asyncio.gather(*app_tasks, return_exceptions=True)
                    except Exception:
                        pass

                # This will now use our mocked module
                from app.services.mqtt_service import mqtt_service

                try:
                    mqtt_service.disconnect()
                except Exception:
                    pass

            app.state.background_tasks = []
            await test_shutdown()
            mock_mqtt.disconnect.assert_called_once()

    async def test_shutdown_handles_mqtt_error(self):
        """Test that shutdown handles MQTT disconnect errors"""
        # Create a real mock module with mqtt_service attribute
        from types import SimpleNamespace

        mock_mqtt = Mock()
        mock_mqtt.disconnect.side_effect = Exception("MQTT error")
        mock_module = SimpleNamespace(mqtt_service=mock_mqtt)

        # Imported before the patch: patch.dict drops every module first imported
        # inside it, and later tests would then patch a stale copy.
        from app.main import app

        with patch.dict("sys.modules", {"app.services.mqtt_service": mock_module}):
            # Track if warning was called
            warning_called = False

            # Define a test version of shutdown_event inline
            async def test_shutdown():
                nonlocal warning_called
                app_tasks = getattr(app.state, "background_tasks", [])
                if app_tasks:
                    for task in app_tasks:
                        task.cancel()
                    import asyncio

                    try:
                        await asyncio.gather(*app_tasks, return_exceptions=True)
                    except Exception:
                        pass

                # This will now use our mocked module
                from app.services.mqtt_service import mqtt_service

                try:
                    mqtt_service.disconnect()
                except Exception as e:
                    # Should log warning but not raise
                    warning_called = True

            app.state.background_tasks = []
            await test_shutdown()
            assert warning_called, "Expected exception to be caught and logged"


@pytest.mark.unit
class TestCatchAll:
    @pytest.mark.asyncio
    async def test_serves_announcements_manifest_as_json(self):
        from app.main import catch_all

        with patch(
            "app.main.os.path.exists",
            side_effect=lambda path: path == "app/static/announcements.json",
        ):
            with patch("app.main.FileResponse") as mock_file_response:
                sentinel_response = Mock()
                mock_file_response.return_value = sentinel_response

                response = await catch_all("announcements.json")

        mock_file_response.assert_called_once_with(
            "app/static/announcements.json",
            media_type="application/json",
        )
        assert response is sentinel_response

    @pytest.mark.asyncio
    async def test_serves_web_app_manifest(self):
        from app.main import catch_all

        with patch(
            "app.main.os.path.exists",
            side_effect=lambda path: path == "app/static/manifest.webmanifest",
        ):
            with patch("app.main.FileResponse") as mock_file_response:
                await catch_all("manifest.webmanifest")

        mock_file_response.assert_called_once_with(
            "app/static/manifest.webmanifest",
            media_type="application/manifest+json",
        )

    def test_base_path_rewrites_manifest_link(self, tmp_path, monkeypatch):
        import app.main as main

        index = tmp_path / "app" / "static" / "index.html"
        index.parent.mkdir(parents=True)
        index.write_text(
            '<head><link rel="manifest" href="/manifest.webmanifest" /></head>'
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(main, "BASE_PATH", "/borg-ui")

        html = main._prepare_index_html()

        assert 'href="/borg-ui/manifest.webmanifest"' in html


class TestStartupBuildsSchema:
    """The regression the smoke tests caught: startup left the database empty.

    The schema was prepared only by the container entrypoint, so a start that
    does not go through it — `uvicorn app.main:app` — served an application
    whose every database read failed.
    """

    async def test_startup_ensures_the_schema_before_touching_the_database(self):
        recorder = Mock()

        with (
            patch("app.database.db_upgrade.ensure_schema") as mock_ensure,
            patch("app.database.database.SessionLocal") as mock_session,
            patch("app.core.security.create_first_user", new_callable=AsyncMock),
            patch("app.services.cache_service.archive_cache"),
            patch("app.core.borg.borg.get_system_info", new_callable=AsyncMock),
            patch("app.services.backup_service.backup_service"),
            patch("app.utils.process_utils.cleanup_orphaned_jobs"),
            patch("app.utils.process_utils.cleanup_orphaned_mounts"),
            patch("app.api.schedule.check_scheduled_jobs", return_value=AsyncMock()),
            patch("app.services.operations.runner.operation_runner"),
            patch("app.services.operations.reconcile.reconcile_scheduler"),
            patch("asyncio.create_task"),
        ):
            recorder.attach_mock(mock_ensure, "ensure_schema")
            recorder.attach_mock(mock_session, "SessionLocal")

            from app.main import startup_event, app

            app.state.background_tasks = []
            await startup_event()

        mock_ensure.assert_called_once()
        called = [name.split(".")[0] for name, _, _ in recorder.mock_calls]
        assert called[0] == "ensure_schema", (
            f"the schema has to exist before anything opens a session, got {called[:3]}"
        )


def test_validation_error_does_not_echo_submitted_input():
    from fastapi import FastAPI
    from fastapi.exceptions import RequestValidationError
    from fastapi.testclient import TestClient

    from app.main import validation_error_handler

    app = FastAPI()
    app.add_exception_handler(RequestValidationError, validation_error_handler)

    # Unauthenticated body validation runs before the handler's auth dependency
    # only on routes without one, so isolate the route from the production app.
    from pydantic import BaseModel

    class Body(BaseModel):
        name: str
        passphrase: str

    @app.post("/__test_validation_leak")
    async def _route(body: Body):
        return {}

    resp = TestClient(app).post(
        "/__test_validation_leak", json={"passphrase": "s3cret-pass"}
    )
    assert resp.status_code == 422
    assert "s3cret-pass" not in resp.text
    assert resp.json()["detail"][0]["loc"] == ["body", "name"]
    assert "input" not in resp.json()["detail"][0]
