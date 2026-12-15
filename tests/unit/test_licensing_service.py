import base64
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.config import settings
from app.services import licensing_service
from app.services.licensing_service import (
    activate_paid_license,
    request_feature_trial,
    deactivate_paid_license,
    get_effective_plan_value,
    get_entitlement_summary,
    get_or_create_licensing_state,
    import_offline_entitlement,
    refresh_entitlement,
    utc_now,
)


def _build_document(
    private_key: Ed25519PrivateKey,
    *,
    instance_id: str,
    entitlement_id: str = "ent_01",
    plan: str = "pro",
    is_trial: bool = True,
    status: str = "active",
    starts_offset_days: int = -1,
    expires_offset_days: int = 30,
    refresh_offset_days: int = 7,
    feature_overrides: list | None = None,
    license_plan: str | None = None,
) -> dict:
    now = utc_now()
    payload = {
        "entitlement_id": entitlement_id,
        "instance_id": instance_id,
        "customer_id": "cust_01",
        "license_id": "lic_01",
        "plan": plan,
        "status": status,
        "is_trial": is_trial,
        "feature_overrides": feature_overrides or [],
        "max_users": 5,
        "issued_at": now.isoformat(),
        "starts_at": (now + timedelta(days=starts_offset_days)).isoformat(),
        "expires_at": (now + timedelta(days=expires_offset_days)).isoformat(),
        "refresh_after": (now + timedelta(days=refresh_offset_days)).isoformat(),
        "metadata": {"edition": "official", "channel": "trial" if is_trial else "paid"},
        "signature_version": "v1",
    }
    if license_plan is not None:
        payload["license_plan"] = license_plan
    signature = base64.b64encode(
        private_key.sign(licensing_service._canonical_payload(payload))
    ).decode("utf-8")
    return {"payload": payload, "signature": signature, "key_id": "key_2026_01"}


@pytest.fixture
def activation_keys(monkeypatch):
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    monkeypatch.setattr(
        settings, "activation_public_key", base64.b64encode(public_key).decode("utf-8")
    )
    monkeypatch.setattr(
        settings, "activation_service_url", "https://activation.example.test"
    )
    return private_key


@pytest.fixture
def activation_keys_der(monkeypatch):
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    monkeypatch.setattr(
        settings, "activation_public_key", base64.b64encode(public_key).decode("utf-8")
    )
    monkeypatch.setattr(
        settings, "activation_service_url", "https://activation.example.test"
    )
    return private_key


@pytest.mark.unit
def test_import_offline_entitlement_sets_active_trial(db_session, activation_keys):
    state = get_or_create_licensing_state(db_session)
    document = _build_document(activation_keys, instance_id=state.instance_id)

    result = import_offline_entitlement(db_session, document)

    summary = get_entitlement_summary(db_session)
    assert result["result"] == "imported"
    assert get_effective_plan_value(db_session) == "pro"
    assert summary["status"] == "active"
    assert summary["access_level"] == "full_access"
    assert summary["is_full_access"] is True
    assert summary["instance_id"] == state.instance_id
    assert summary["expires_at"].endswith("+00:00")
    assert summary["starts_at"].endswith("+00:00")
    assert summary["refresh_after"].endswith("+00:00")
    assert summary["last_refresh_at"].endswith("+00:00")


@pytest.mark.unit
def test_import_offline_entitlement_accepts_der_public_keys(
    db_session, activation_keys_der
):
    state = get_or_create_licensing_state(db_session)
    document = _build_document(activation_keys_der, instance_id=state.instance_id)

    result = import_offline_entitlement(db_session, document)

    summary = get_entitlement_summary(db_session)
    assert result["result"] == "imported"
    assert summary["status"] == "active"
    assert summary["access_level"] == "full_access"
    assert summary["is_full_access"] is True


@pytest.mark.unit
def test_expired_entitlement_downgrades_to_community(db_session, activation_keys):
    state = get_or_create_licensing_state(db_session)
    document = _build_document(
        activation_keys,
        instance_id=state.instance_id,
        expires_offset_days=-1,
    )

    import_offline_entitlement(db_session, document)

    summary = get_entitlement_summary(db_session)
    assert get_effective_plan_value(db_session) == "community"
    assert summary["status"] == "expired"
    assert summary["is_full_access"] is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_refresh_entitlement_updates_state(db_session, activation_keys):
    state = get_or_create_licensing_state(db_session)
    initial = _build_document(
        activation_keys, instance_id=state.instance_id, entitlement_id="ent_old"
    )
    import_offline_entitlement(db_session, initial)
    updated = _build_document(
        activation_keys,
        instance_id=state.instance_id,
        entitlement_id="ent_new",
        plan="enterprise",
        is_trial=False,
    )

    with patch(
        "app.services.licensing_service._post_activation",
        new=AsyncMock(return_value={"result": "updated", "entitlement": updated}),
    ):
        result = await refresh_entitlement(db_session, app_version="1.70.0")

    summary = get_entitlement_summary(db_session)
    assert result["result"] == "updated"
    assert get_effective_plan_value(db_session) == "enterprise"
    assert summary["entitlement_id"] == "ent_new"
    assert summary["access_level"] == "enterprise"
    assert summary["is_full_access"] is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_refresh_failure_keeps_active_entitlement_until_expiry(
    db_session, activation_keys
):
    state = get_or_create_licensing_state(db_session)
    document = _build_document(
        activation_keys,
        instance_id=state.instance_id,
        entitlement_id="ent_keep_active",
        plan="enterprise",
        is_trial=False,
        refresh_offset_days=-1,
        expires_offset_days=30,
    )
    import_offline_entitlement(db_session, document)

    with patch(
        "app.services.licensing_service._post_activation",
        new=AsyncMock(side_effect=RuntimeError("activation service offline")),
    ):
        with pytest.raises(RuntimeError, match="activation service offline"):
            await refresh_entitlement(db_session, app_version="1.70.0")

    summary = get_entitlement_summary(db_session)
    assert get_effective_plan_value(db_session) == "enterprise"
    assert summary["status"] == "active"
    assert summary["access_level"] == "enterprise"
    assert summary["last_refresh_error"] == "activation service offline"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_refresh_downgrade_revokes_local_entitlement(db_session, activation_keys):
    state = get_or_create_licensing_state(db_session)
    document = _build_document(
        activation_keys,
        instance_id=state.instance_id,
        entitlement_id="ent_to_revoke",
        plan="pro",
        is_trial=False,
    )
    import_offline_entitlement(db_session, document)

    with patch(
        "app.services.licensing_service._post_activation",
        new=AsyncMock(return_value={"result": "downgraded"}),
    ):
        result = await refresh_entitlement(db_session, app_version="1.70.0")

    summary = get_entitlement_summary(db_session)
    assert result["result"] == "downgraded"
    assert get_effective_plan_value(db_session) == "community"
    assert summary["status"] == "expired"
    assert summary["access_level"] == "community"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_activate_and_deactivate_paid_license(db_session, activation_keys):
    state = get_or_create_licensing_state(db_session)
    activated = _build_document(
        activation_keys,
        instance_id=state.instance_id,
        entitlement_id="ent_paid",
        is_trial=False,
        plan="pro",
    )

    with patch(
        "app.services.licensing_service._post_activation",
        new=AsyncMock(
            side_effect=[
                {"result": "activated", "entitlement": activated},
                {"result": "deactivated"},
            ]
        ),
    ):
        activation_result = await activate_paid_license(
            db_session,
            license_key="BORG-XXXX-XXXX-XXXX",
            app_version="1.70.0",
        )
        assert activation_result["result"] == "activated"
        assert get_effective_plan_value(db_session) == "pro"

        deactivation_result = await deactivate_paid_license(
            db_session,
        )

    summary = get_entitlement_summary(db_session)
    assert deactivation_result["result"] == "deactivated"
    assert get_effective_plan_value(db_session) == "community"
    assert summary["status"] == "none"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_deactivate_paid_license_requires_stored_license_id(db_session):
    get_or_create_licensing_state(db_session)

    with pytest.raises(
        RuntimeError, match="No active paid license is stored for this instance"
    ):
        await deactivate_paid_license(db_session)


@pytest.mark.unit
def test_pro_activation_enqueues_nothing(db_session, activation_keys):
    """Going Pro used to enqueue a catch-up index for every repository. The
    index is built on every plan now, so there is nothing to catch up (spec
    2026-09-21-community-teasers-and-feature-trials, section 2)."""
    from app.database.models import Operation, Repository

    db_session.add(
        Repository(name="r", path="/tmp/r", encryption="none", compression="lz4")
    )
    db_session.commit()
    state = get_or_create_licensing_state(db_session)
    document = _build_document(
        activation_keys, instance_id=state.instance_id, plan="pro", is_trial=False
    )
    import_offline_entitlement(db_session, document)
    assert db_session.query(Operation).count() == 0


@pytest.mark.unit
def test_feature_override_grants_while_the_entitlement_is_active(
    db_session, activation_keys
):
    state = get_or_create_licensing_state(db_session)
    import_offline_entitlement(
        db_session,
        _build_document(
            activation_keys,
            instance_id=state.instance_id,
            plan="community",
            is_trial=False,
            feature_overrides=[{"feature": "archive_history", "enabled": True}],
        ),
    )

    assert licensing_service.get_feature_access(db_session)["archive_history"] is True


@pytest.mark.unit
def test_feature_override_stops_granting_once_expired(db_session, activation_keys):
    state = get_or_create_licensing_state(db_session)
    import_offline_entitlement(
        db_session,
        _build_document(
            activation_keys,
            instance_id=state.instance_id,
            plan="community",
            is_trial=False,
            starts_offset_days=-30,
            expires_offset_days=-1,
            feature_overrides=[{"feature": "archive_history", "enabled": True}],
        ),
    )

    access = licensing_service.get_feature_access(db_session)
    assert access["archive_history"] is False
    assert get_effective_plan_value(db_session) == "community"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_feature_trial_grants_the_feature_on_a_community_plan(
    db_session, activation_keys
):
    """The activation service answers with a Community entitlement carrying
    one override, and the feature reads as available until it expires."""
    state = get_or_create_licensing_state(db_session)
    document = _build_document(
        activation_keys,
        instance_id=state.instance_id,
        plan="community",
        is_trial=False,
        expires_offset_days=14,
        feature_overrides=[{"feature": "archive_history", "enabled": True}],
    )
    with patch.object(
        licensing_service,
        "_post_activation",
        AsyncMock(return_value={"result": "activated", "entitlement": document}),
    ) as post:
        result = await request_feature_trial(
            db_session, feature="archive_history", app_version="2.3.0"
        )

    assert post.await_args.args[0] == "/v1/trials/activate"
    assert post.await_args.args[1]["requested_feature"] == "archive_history"
    assert result["result"] == "activated"
    assert licensing_service.get_feature_access(db_session)["archive_history"] is True
    assert get_effective_plan_value(db_session) == "community"
    summary = get_entitlement_summary(db_session)
    assert [f["feature"] for f in summary["trial_features"]] == ["archive_history"]
    assert summary["expired_trial_features"] == []
    # A trial is not a license: the licensing screen still offers the key
    # field and the buy link while it runs.
    assert summary["ui_state"] == "community"


@pytest.mark.unit
def test_a_spent_trial_stays_spent_after_the_entitlement_is_cleared(
    db_session, activation_keys
):
    """The offer must not come back with the next downgrade.

    The document that granted the trial is gone by then, so the record of it
    lives on the install's own row (spec 2026-09-21, section 3).
    """
    state = get_or_create_licensing_state(db_session)
    import_offline_entitlement(
        db_session,
        _build_document(
            activation_keys,
            instance_id=state.instance_id,
            plan="community",
            is_trial=False,
            expires_offset_days=14,
            feature_overrides=[{"feature": "archive_history", "enabled": True}],
        ),
    )
    summary = get_entitlement_summary(db_session)
    assert [f["feature"] for f in summary["trial_features"]] == ["archive_history"]
    assert summary["expired_trial_features"] == []

    # What a refresh does once the trial has run out.
    licensing_service._clear_entitlement(db_session, state, status="expired")

    summary = get_entitlement_summary(db_session)
    assert summary["trial_features"] == []
    assert summary["expired_trial_features"] == ["archive_history"]
    assert licensing_service.get_feature_access(db_session)["archive_history"] is False


@pytest.mark.unit
def test_an_override_opens_the_gates_behind_it(db_session, activation_keys):
    """The summary is not the only reader: the dependency behind each route
    and `history_enabled` must honour the override too, or a trial reads as
    granted in the UI and refused by everything under it."""
    from app.core.features import has_feature, require_feature_access
    from app.services.operations.followups import history_enabled

    state = get_or_create_licensing_state(db_session)
    assert has_feature(db_session, "archive_history") is False
    assert history_enabled(db_session) is False

    import_offline_entitlement(
        db_session,
        _build_document(
            activation_keys,
            instance_id=state.instance_id,
            plan="community",
            is_trial=False,
            expires_offset_days=14,
            feature_overrides=[{"feature": "archive_history", "enabled": True}],
        ),
    )

    assert has_feature(db_session, "archive_history") is True
    assert history_enabled(db_session) is True
    require_feature_access(db_session, "archive_history")
    # The override grants one feature, not the plan above it.
    assert has_feature(db_session, "rclone") is False
    assert get_effective_plan_value(db_session) == "community"
    # And a trial is not a lapsed install: the licensing screen keeps its
    # own wording rather than announcing that access has ended.
    assert get_entitlement_summary(db_session)["ui_state"] == "community"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_denied_feature_trial_leaves_the_plan_alone(db_session):
    state = get_or_create_licensing_state(db_session)
    with patch.object(
        licensing_service,
        "_post_activation",
        AsyncMock(return_value={"result": "denied", "reason": "trial_already_used"}),
    ):
        result = await request_feature_trial(
            db_session, feature="archive_history", app_version="2.3.0"
        )

    assert result["result"] == "denied" and result["reason"] == "trial_already_used"
    assert licensing_service.get_feature_access(db_session)["archive_history"] is False
    assert state.status != "active"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_paywall_offer_claim_sends_the_instance_and_passes_the_answer_on(
    db_session,
):
    state = get_or_create_licensing_state(db_session)
    answer = {
        "result": "issued",
        "offer_id": "ofr_1",
        "percent": 5,
        "expires_at": "2026-11-07T00:00:00Z",
    }
    post = AsyncMock(return_value=answer)
    with patch.object(licensing_service, "_post_activation", post):
        result = await licensing_service.request_paywall_offer(
            db_session, trigger="repeat", intent_days=4
        )

    post.assert_awaited_once_with(
        "/v1/offers/claim",
        {"instance_id": state.instance_id, "trigger": "repeat", "intent_days": 4},
    )
    assert result == answer
    # An offer is a discount, not access: the plan does not move.
    assert state.status != "active"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_refused_paywall_offer_comes_back_as_a_result(db_session):
    with patch.object(
        licensing_service,
        "_post_activation",
        AsyncMock(return_value={"result": "denied", "reason": "offer_already_used"}),
    ):
        result = await licensing_service.request_paywall_offer(
            db_session, trigger="expired", intent_days=0
        )
    assert result == {"result": "denied", "reason": "offer_already_used"}
    # An "issued" answer missing the id or end date is an error, not a
    # refusal, so the app does not remember it and the user can try again.
    with (
        patch.object(
            licensing_service,
            "_post_activation",
            AsyncMock(return_value={"result": "issued", "percent": 5}),
        ),
        pytest.raises(RuntimeError, match="without an offer id"),
    ):
        await licensing_service.request_paywall_offer(
            db_session, trigger="repeat", intent_days=3
        )
    with pytest.raises(RuntimeError, match="Unknown offer trigger"):
        await licensing_service.request_paywall_offer(
            db_session, trigger="always", intent_days=0
        )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_feature_trial_for_an_unknown_feature_is_refused(db_session):
    with pytest.raises(RuntimeError, match="Unknown feature"):
        await request_feature_trial(db_session, feature="nope", app_version="2.3.0")


@pytest.mark.unit
def test_a_lapsed_feature_trial_is_reported_as_expired(db_session, activation_keys):
    state = get_or_create_licensing_state(db_session)
    import_offline_entitlement(
        db_session,
        _build_document(
            activation_keys,
            instance_id=state.instance_id,
            plan="community",
            is_trial=False,
            starts_offset_days=-30,
            expires_offset_days=-1,
            feature_overrides=[{"feature": "archive_history", "enabled": True}],
        ),
    )
    summary = get_entitlement_summary(db_session)
    assert summary["trial_features"] == []
    assert summary["expired_trial_features"] == ["archive_history"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_seat_management_uses_the_stored_license_key(db_session, activation_keys):
    state = get_or_create_licensing_state(db_session)
    activated = _build_document(
        activation_keys,
        instance_id=state.instance_id,
        entitlement_id="ent_seats",
        is_trial=False,
        plan="pro",
    )
    post = AsyncMock(
        side_effect=[
            {"result": "activated", "entitlement": activated},
            {
                "license": {"plan": "pro", "expires_at": None, "max_instances": 3},
                "seats": [{"instance_id": "other", "hostname": "old-vm"}],
            },
            {"result": "released"},
        ]
    )
    with patch("app.services.licensing_service._post_activation", new=post):
        await activate_paid_license(
            db_session, license_key="BORG-SEAT-KEY", app_version="1.70.0"
        )

        seats = await licensing_service.list_license_seats(db_session)
        assert seats["instance_id"] == state.instance_id
        assert seats["seats"][0]["hostname"] == "old-vm"
        assert post.call_args_list[1].args == (
            "/v1/licenses/seats",
            {"license_key": "BORG-SEAT-KEY"},
        )

        released = await licensing_service.release_license_seat(
            db_session, instance_id="other"
        )
        assert released["result"] == "released"
        assert post.call_args_list[2].args[1]["instance_id"] == "other"

        with pytest.raises(RuntimeError, match="Use deactivate"):
            await licensing_service.release_license_seat(
                db_session, instance_id=state.instance_id
            )

    # Deactivating forgets the key, so seats can no longer be managed here.
    with patch(
        "app.services.licensing_service._post_activation",
        new=AsyncMock(return_value={"result": "deactivated"}),
    ):
        await deactivate_paid_license(db_session)

    with pytest.raises(RuntimeError, match="No license key is stored"):
        await licensing_service.list_license_seats(db_session)


def test_summary_names_the_tier_the_license_was_sold_as(db_session, activation_keys):
    state = licensing_service.get_or_create_licensing_state(db_session)
    document = _build_document(
        activation_keys,
        instance_id=state.instance_id,
        plan="pro",
        is_trial=False,
        license_plan="lite",
    )
    licensing_service._apply_entitlement(
        db_session,
        state,
        document["payload"],
        document["signature"],
        key_id="key_2026_01",
    )
    db_session.commit()

    summary = get_entitlement_summary(db_session)
    assert summary["access_level"] == "pro"
    assert summary["license_plan"] == "lite"


def test_summary_license_plan_is_none_without_an_entitlement(db_session):
    assert get_entitlement_summary(db_session)["license_plan"] is None


PINNED_ID = "3f2504e0-4f89-11d3-9a0c-0305e82c3301"


@pytest.mark.unit
def test_a_pinned_instance_id_is_used_for_a_fresh_database(db_session, monkeypatch):
    monkeypatch.setattr(settings, "borg_ui_instance_id", PINNED_ID)

    assert get_or_create_licensing_state(db_session).instance_id == PINNED_ID


@pytest.mark.unit
def test_a_pinned_instance_id_keeps_an_entitlement_issued_for_it(
    db_session, activation_keys, monkeypatch
):
    monkeypatch.setattr(settings, "borg_ui_instance_id", PINNED_ID)
    state = get_or_create_licensing_state(db_session)
    import_offline_entitlement(
        db_session, _build_document(activation_keys, instance_id=PINNED_ID)
    )

    assert get_or_create_licensing_state(db_session) is state
    assert get_effective_plan_value(db_session) == "pro"


@pytest.mark.unit
def test_pinning_a_new_id_rebinds_and_drops_the_old_entitlement(
    db_session, activation_keys, monkeypatch
):
    state = get_or_create_licensing_state(db_session)
    old_id = state.instance_id
    import_offline_entitlement(
        db_session, _build_document(activation_keys, instance_id=old_id)
    )
    assert get_effective_plan_value(db_session) == "pro"

    monkeypatch.setattr(settings, "borg_ui_instance_id", PINNED_ID)
    state = get_or_create_licensing_state(db_session)

    assert state.instance_id == PINNED_ID
    assert state.status == "none"
    assert state.payload_json is None
    assert state.signature is None
    assert state.trial_consumed is True
    assert old_id in state.last_refresh_error
    assert get_effective_plan_value(db_session) == "community"
    # an entitlement for the old id no longer imports
    with pytest.raises(RuntimeError, match="instance_id does not match"):
        import_offline_entitlement(
            db_session, _build_document(activation_keys, instance_id=old_id)
        )


@pytest.mark.unit
def test_pinning_the_current_id_keeps_the_running_licence(
    db_session, activation_keys, monkeypatch
):
    state = get_or_create_licensing_state(db_session)
    import_offline_entitlement(
        db_session, _build_document(activation_keys, instance_id=state.instance_id)
    )

    monkeypatch.setattr(settings, "borg_ui_instance_id", state.instance_id)

    assert get_effective_plan_value(db_session) == "pro"


@pytest.mark.unit
def test_a_rebind_without_commit_only_flushes(db_session, monkeypatch):
    old_id = get_or_create_licensing_state(db_session).instance_id
    monkeypatch.setattr(settings, "borg_ui_instance_id", PINNED_ID)

    assert get_or_create_licensing_state(db_session, commit=False).instance_id == (
        PINNED_ID
    )
    db_session.rollback()

    monkeypatch.setattr(settings, "borg_ui_instance_id", None)
    db_session.expire_all()
    assert get_or_create_licensing_state(db_session).instance_id == old_id
