"""#1518: the API configures pre-restore and post-restore hooks."""

from unittest.mock import patch

import pytest

from app.database.models import RepositoryScript

from tests.unit.test_api_agent_repository_scripts import (
    REFUSED,
    _agent,
    _library_script,
    _repo,
)


@pytest.mark.unit
def test_update_stores_and_returns_the_restore_hook_fields(
    test_client, admin_headers, test_db
):
    repo = _repo(test_db)
    body = {
        "pre_restore_script": "systemctl stop app",
        "post_restore_script": "systemctl start app",
        "pre_restore_hook_timeout": 60,
        "post_restore_hook_timeout": 90,
        "continue_on_restore_hook_failure": True,
    }

    with patch("app.api.repositories.mqtt_service.sync_state_with_db"):
        response = test_client.put(
            f"/api/repositories/{repo.id}", json=body, headers=admin_headers
        )

    assert response.status_code == 200, response.text
    test_db.refresh(repo)
    assert {key: getattr(repo, key) for key in body} == body
    listed = test_client.get("/api/repositories/", headers=admin_headers).json()
    [row] = [r for r in listed["repositories"] if r["id"] == repo.id]
    assert {key: row[key] for key in body} == body


@pytest.mark.unit
def test_update_refuses_an_inline_restore_script_for_an_agent_repository(
    test_client, admin_headers, test_db
):
    repo = _repo(test_db, agent=_agent(test_db))

    with patch("app.api.repositories.mqtt_service.sync_state_with_db"):
        response = test_client.put(
            f"/api/repositories/{repo.id}",
            json={"pre_restore_script": "systemctl stop app"},
            headers=admin_headers,
        )

    assert response.status_code == 400
    assert response.json()["detail"]["key"] == REFUSED


@pytest.mark.unit
@pytest.mark.parametrize("hook_type", ["pre-restore", "post-restore"])
def test_library_scripts_are_assigned_and_listed_as_restore_hooks(
    test_client, admin_headers, test_db, hook_type
):
    repo = _repo(test_db)
    script = _library_script(test_db)

    response = test_client.post(
        f"/api/repositories/{repo.id}/scripts",
        json={"hook_type": hook_type, "script_id": script.id},
        headers=admin_headers,
    )

    assert response.status_code == 200, response.text
    assert test_db.query(RepositoryScript).one().hook_type == hook_type
    listed = test_client.get(
        f"/api/repositories/{repo.id}/scripts", headers=admin_headers
    ).json()
    assert [s["script_name"] for s in listed[hook_type.replace("-", "_")]] == [
        "stop-db"
    ]
    assert listed["pre_backup"] == listed["post_backup"] == []


@pytest.mark.unit
def test_an_unknown_hook_type_is_refused(test_client, admin_headers, test_db):
    repo = _repo(test_db)
    script = _library_script(test_db)

    response = test_client.post(
        f"/api/repositories/{repo.id}/scripts",
        json={"hook_type": "mid-restore", "script_id": script.id},
        headers=admin_headers,
    )

    assert response.status_code == 400
    assert test_db.query(RepositoryScript).count() == 0
