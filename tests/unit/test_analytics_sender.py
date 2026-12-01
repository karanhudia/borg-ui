import hashlib
import json

import pytest
import requests
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database.models import LicensingState, User
from app.services import analytics_sender
from app.services.analytics_sender import flush, send


@pytest.fixture(autouse=True)
def _fresh_sender():
    analytics_sender._reset_for_tests()
    yield
    analytics_sender._reset_for_tests()


@pytest.fixture
def sent(monkeypatch):
    events = []

    def record(url, data=None, headers=None, timeout=None):
        assert url == "https://t.borgui.com/e"
        events.extend(json.loads(data)["events"])

    monkeypatch.setattr(settings, "error_reporting_enabled", True)
    monkeypatch.setattr(requests, "post", record)
    return events


@pytest.fixture
def sender_db(db_engine, monkeypatch):
    factory = sessionmaker(bind=db_engine)
    monkeypatch.setattr(analytics_sender, "SessionLocal", factory)
    session = factory()
    yield session
    session.close()


def test_send_posts_envelope_with_instance_key_and_plan(sent, sender_db):
    sender_db.add(LicensingState(instance_id="install-example"))
    sender_db.commit()

    send("MCP - ToolCall", {"tool": "get_overview"})
    flush()

    assert len(sent) == 1
    event = sent[0]
    assert event["name"] == "MCP - ToolCall"
    assert event["source"] == "app"
    assert event["props"] == {"tool": "get_overview"}
    assert event["instance_key"] == hashlib.sha256(b"install-example").hexdigest()
    assert event["plan"] == "community"


def test_opt_out_blocks_send(sent, sender_db):
    sender_db.add(User(username="example", password_hash="x", analytics_enabled=False))
    sender_db.commit()

    send("MCP - ToolCall", {"tool": "get_overview"})
    flush()

    assert sent == []


def test_disabled_setting_sends_nothing(sent, monkeypatch):
    monkeypatch.setattr(settings, "error_reporting_enabled", False)

    send("MCP - ToolCall", {"tool": "get_overview"})

    assert analytics_sender._queue.qsize() == 0


def test_hourly_cap_per_event_name(sent, sender_db):
    for _ in range(5):
        send("MCP - ToolCall", {"tool": "get_overview"}, hourly_cap=3)
    send("MCP - PromptUsed", {"prompt": "health-check"}, hourly_cap=3)
    flush()

    names = [event["name"] for event in sent]
    assert names.count("MCP - ToolCall") == 3
    assert names.count("MCP - PromptUsed") == 1


def test_send_never_raises(monkeypatch):
    monkeypatch.setattr(settings, "error_reporting_enabled", True)

    def boom(*a, **k):
        raise RuntimeError("network down")

    monkeypatch.setattr(requests, "post", boom)
    send("MCP - ToolCall", {"tool": "get_overview"})
    flush()


def test_failed_consent_read_is_not_cached(monkeypatch):
    def unreadable():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(analytics_sender, "SessionLocal", unreadable)

    assert analytics_sender._consent() == (True, None, None)
    assert analytics_sender._consent_cache is None
