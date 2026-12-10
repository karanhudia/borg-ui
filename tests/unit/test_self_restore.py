"""Restore Borg UI from its own backups: inspect and stage (phase 4)."""

import base64
import json
from pathlib import Path

import pytest

from app.services import recovery_kit as rk
from app.services import self_backup as sb
from app.services import self_restore as sr

HEAD = "head_rev"
OLD_DATA = "/data"


def _comment(revision=HEAD, version="2.5.0", data_dir=OLD_DATA, database=None):
    comment = {
        sb.COMMENT_KEY: 1,
        "borg_ui_version": version,
        "alembic_revision": revision,
        "data_dir": data_dir,
        "ssh_keys_dir": f"{data_dir}/ssh_keys",
    }
    if database:
        # Archives from before the comment named the database have no key.
        comment["database"] = database
    return json.dumps(comment)


class FakeBorg:
    """Answers `borg list --format` and `borg extract` like Borg 1 would."""

    def __init__(self, repos):
        # path -> list of (archive, time, comment) or None for unreachable
        self.repos = repos
        self.calls = []

    async def __call__(self, cmd, env, cwd=None):
        self.calls.append((cmd, env, cwd))
        verb = cmd[1]
        location = cmd[-1] if verb == "list" else cmd[2]
        repo = location.split("::")[0]
        archives = self.repos.get(repo)
        if archives is None:
            return {
                "return_code": 2,
                "stdout": "",
                "stderr": "Repository does not exist.",
            }
        if verb == "list":
            # `borg list --json --format {comment}` adds the comment key.
            out = json.dumps(
                {
                    "archives": [
                        {"archive": a, "start": t, "comment": c} for a, t, c in archives
                    ]
                }
            )
            return {"return_code": 0, "stdout": out, "stderr": ""}
        if verb == "extract":
            root = Path(cwd)
            staging = root / OLD_DATA.lstrip("/") / "self-backup/staging"
            staging.mkdir(parents=True)
            if any(path.endswith(sb.PG_SNAPSHOT_NAME) for path in cmd):
                (staging / sb.PG_SNAPSHOT_NAME).mkdir()
                (staging / sb.PG_SNAPSHOT_NAME / "manifest.json").write_text("{}")
                (staging / sb.PG_SNAPSHOT_NAME / "users.copy").write_bytes(b"ROWS")
            else:
                (staging / "borg-ui-db.sqlite").write_bytes(b"DB")
            (staging / "secret-key").write_text("SECRET")
            (root / "data/ssh_keys").mkdir()
            (root / "data/ssh_keys/id_ed25519").write_text("KEY")
            return {"return_code": 0, "stdout": "", "stderr": ""}
        raise AssertionError(cmd)


def _kit(*paths):
    return [rk.KitRepository(name=p, path=p, passphrase="pw") for p in paths]


@pytest.fixture
def known(monkeypatch):
    monkeypatch.setattr(sr, "known_revision", lambda rev: rev == HEAD)
    # The test environment sets one; a restore refuses a differing override.
    monkeypatch.delenv("SECRET_KEY", raising=False)


@pytest.mark.asyncio
async def test_lists_marked_archives_newest_first(known):
    borg = FakeBorg(
        {
            "/repo": [
                ("this-machine-1", "2026-11-30T10:00:00", _comment()),
                ("unmarked", "2026-11-30T11:00:00", ""),
                (
                    "this-machine-2",
                    "2026-12-01T10:00:00",
                    _comment("newer_rev", "9.9.9"),
                ),
            ]
        }
    )
    found = await sr.list_restorable(_kit("/repo"), runner=borg)
    assert [a.archive for a in found] == ["this-machine-2", "this-machine-1"]
    newer, ok = found
    assert ok.compatible and ok.borg_ui_version == "2.5.0"
    assert not newer.compatible
    assert newer.reason_key == "backend.errors.thisMachine.newerBackup"
    assert newer.reason_params == {"version": "9.9.9"}
    env = borg.calls[0][1]
    assert env["BORG_PASSPHRASE"] == "pw"


@pytest.mark.asyncio
async def test_dead_first_repository_falls_through(known):
    borg = FakeBorg({"/alive": [("a", "2026-12-01T10:00:00", _comment())]})
    found = await sr.list_restorable(_kit("/gone", "/alive"), runner=borg)
    assert [(a.repository_index, a.archive) for a in found] == [(1, "a")]


@pytest.mark.asyncio
async def test_no_repository_opens(known):
    with pytest.raises(sr.RestoreUnreachable):
        await sr.list_restorable(_kit("/gone"), runner=FakeBorg({}))


@pytest.mark.asyncio
async def test_ssh_repository_gets_its_key(known, tmp_path):
    repo = rk.KitRepository(
        name="nas",
        path="ssh://borg@nas:22/b",
        passphrase="pw",
        ssh=rk.KitSsh(
            host="nas",
            username="borg",
            private_key_b64=base64.b64encode(b"PRIVATE").decode(),
        ),
    )
    seen = {}

    async def borg(cmd, env, cwd=None):
        rsh = env["BORG_RSH"]
        key_file = Path(rsh.split("-i ", 1)[1].split()[0])
        seen["key"] = key_file.read_bytes()
        seen["key_file"] = key_file
        return {"return_code": 0, "stdout": "{}", "stderr": ""}

    await sr.list_restorable([repo], runner=borg)
    # OpenSSH refuses a key file without the final newline.
    assert seen["key"] == b"PRIVATE\n"
    assert not seen["key_file"].exists()


@pytest.mark.asyncio
async def test_stage_writes_the_state_then_ready(known, tmp_path):
    borg = FakeBorg({"/repo": [("a", "2026-12-01T10:00:00", _comment())]})
    await sr.stage_restore(_kit("/repo"), 0, "a", data_dir=tmp_path, runner=borg)
    pending = sr.pending_dir(tmp_path)
    assert (pending / "borg.db").read_bytes() == b"DB"
    assert (pending / ".secret_key").read_text() == "SECRET"
    assert (pending / "ssh_keys/id_ed25519").read_text() == "KEY"
    ready = json.loads((pending / "READY").read_text())
    assert ready["archive"] == "a" and ready["repository_path"] == "/repo"
    assert ready["manifest"]["borg_ui_version"] == "2.5.0"
    extract = next(c for c in borg.calls if c[0][1] == "extract")[0]
    assert extract[2] == "/repo::a"
    assert "data/self-backup/staging/borg-ui-db.sqlite" in extract
    assert "data/self-backup/staging/secret-key" in extract
    assert "data/ssh_keys" in extract and "data/borg_keys" in extract


@pytest.mark.asyncio
async def test_stage_refuses_a_newer_archive_and_leaves_nothing(known, tmp_path):
    borg = FakeBorg({"/repo": [("a", "2026-12-01T10:00:00", _comment("newer"))]})
    with pytest.raises(sr.RestoreIncompatible):
        await sr.stage_restore(_kit("/repo"), 0, "a", data_dir=tmp_path, runner=borg)
    assert not sr.pending_dir(tmp_path).exists()
    assert not any(c[0][1] == "extract" for c in borg.calls)


@pytest.mark.asyncio
async def test_stage_without_the_database_leaves_nothing(known, tmp_path):
    async def borg(cmd, env, cwd=None):
        if cmd[1] == "list":
            out = {
                "archives": [
                    {
                        "archive": "a",
                        "start": "2026-12-01T10:00:00",
                        "comment": _comment(),
                    }
                ]
            }
            return {"return_code": 0, "stdout": json.dumps(out), "stderr": ""}
        return {"return_code": 1, "stdout": "", "stderr": "never matched"}

    with pytest.raises(sr.RestoreIncomplete):
        await sr.stage_restore(_kit("/repo"), 0, "a", data_dir=tmp_path, runner=borg)
    assert not sr.pending_dir(tmp_path).exists()


def test_known_revision_reads_this_apps_migrations():
    from alembic.script import ScriptDirectory

    from app.database.db_upgrade import _alembic_config

    head = ScriptDirectory.from_config(_alembic_config("sqlite://")).get_current_head()
    assert sr.known_revision(head)
    assert not sr.known_revision("0123456789ab_not_a_revision")
    assert not sr.known_revision("")


def test_comment_says_where_borg_ui_state_sits(test_db, monkeypatch, tmp_path):
    data = tmp_path / "srv"
    monkeypatch.setattr(sb.settings, "data_dir", str(data))
    staging = sb.staging_dir(data)
    staging.mkdir(parents=True)
    (staging / sb.SNAPSHOT_NAME).write_bytes(b"DB")
    (staging / sb.SECRET_KEY_NAME).write_text("K")
    flags = sb.with_self_backup_comment(["--comment", "mine"], test_db)
    assert flags[:2] == ["--comment", "mine"]
    assert flags[2] == "--comment"
    # Escaped for Borg's placeholder expansion.
    assert flags[3].startswith("{{")
    comment = json.loads(flags[3].replace("{{", "{").replace("}}", "}"))
    assert comment[sb.COMMENT_KEY] == 1
    assert comment["data_dir"] == str(data)
    assert comment["database"] == "sqlite"
    assert "alembic_revision" in comment and "borg_ui_version" in comment


# --- routes ---

INSPECT = "/api/this-machine/restore/inspect"
RESTORE = "/api/this-machine/restore"


def _kit_upload(code):
    payload = rk.KitPayload(
        repositories=_kit("/repo"),
        secret_key_b64="",
        created_at="",
        hostname="old",
        borg_ui_version="2.5.0",
    )
    return {"kit": ("kit.borgkit", rk.seal(payload, code), "application/json")}


@pytest.fixture
def routes(monkeypatch, known, tmp_path):
    monkeypatch.setattr(rk, "SCRYPT_N", 2**10)
    borg = FakeBorg({"/repo": [("a", "2026-12-01T10:00:00", _comment())]})
    monkeypatch.setattr(sr, "_default_runner", borg)
    restarts = []
    monkeypatch.setattr(sr, "schedule_restart", lambda: restarts.append(True))
    monkeypatch.setattr(sr.settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(sr, "_restart_scheduled", False)
    return restarts


@pytest.mark.unit
def test_inspect_with_a_kit(test_client, admin_headers, routes):
    code = rk.generate_recovery_code()
    response = test_client.post(
        INSPECT, files=_kit_upload(code), data={"code": code}, headers=admin_headers
    )
    assert response.status_code == 200, response.text
    assert [a["archive"] for a in response.json()] == ["a"]


@pytest.mark.unit
def test_wrong_code_is_a_typed_error(test_client, admin_headers, routes):
    response = test_client.post(
        INSPECT,
        files=_kit_upload(rk.generate_recovery_code()),
        data={"code": rk.generate_recovery_code()},
        headers=admin_headers,
    )
    assert response.status_code == 400
    assert (
        response.json()["detail"]["key"] == "backend.errors.thisMachine.kitCodeMismatch"
    )


@pytest.mark.unit
def test_not_a_kit(test_client, admin_headers, routes):
    response = test_client.post(
        INSPECT,
        files={"kit": ("x", b"hello", "text/plain")},
        data={"code": "x"},
        headers=admin_headers,
    )
    assert response.status_code == 400
    assert response.json()["detail"]["key"] == "backend.errors.thisMachine.kitInvalid"


@pytest.mark.unit
def test_inspect_by_hand(test_client, admin_headers, routes):
    response = test_client.post(
        INSPECT, data={"path": "/repo", "passphrase": "pw"}, headers=admin_headers
    )
    assert response.status_code == 200, response.text
    unreachable = test_client.post(
        INSPECT, data={"path": "/gone", "passphrase": "pw"}, headers=admin_headers
    )
    assert unreachable.status_code == 422
    assert unreachable.json()["detail"]["key"] == (
        "backend.errors.thisMachine.restoreUnreachable"
    )


@pytest.mark.unit
def test_restore_stages_then_restarts(test_client, admin_headers, routes, tmp_path):
    code = rk.generate_recovery_code()
    response = test_client.post(
        RESTORE,
        files=_kit_upload(code),
        data={"code": code, "archive": "a", "repository_index": "0"},
        headers=admin_headers,
    )
    assert response.status_code == 202, response.text
    assert (sr.pending_dir(tmp_path) / "READY").exists()
    assert routes == [True]


@pytest.mark.unit
def test_restore_is_admin_only(test_client, auth_headers, routes):
    response = test_client.post(
        RESTORE, data={"path": "/repo", "archive": "a"}, headers=auth_headers
    )
    assert response.status_code == 403
    assert routes == []


@pytest.mark.unit
def test_inspect_this_machines_own_repositories(
    test_client, admin_headers, routes, monkeypatch
):
    """From the dashboard: no kit, the plan's repositories are the source."""
    monkeypatch.setattr(
        rk,
        "build_kit_payload",
        lambda db, strict=False: rk.KitPayload(
            repositories=_kit("/repo"),
            secret_key_b64="",
            created_at="",
            hostname="",
            borg_ui_version="",
        ),
    )
    response = test_client.post(
        INSPECT, data={"this_machine": "true"}, headers=admin_headers
    )
    assert response.status_code == 200, response.text
    assert [a["archive"] for a in response.json()] == ["a"]


@pytest.mark.asyncio
async def test_borg2_repositories_are_skipped_for_now(known):
    borg = FakeBorg({"/b1": [("a", "2026-12-01T10:00:00", _comment())]})
    repos = [
        rk.KitRepository(name="b2", path="/b2", passphrase="pw", borg_version=2),
        rk.KitRepository(name="b1", path="/b1", passphrase="pw"),
    ]
    found = await sr.list_restorable(repos, runner=borg)
    assert [(a.repository_index, a.archive) for a in found] == [(1, "a")]
    assert all(call[0][-1] != "/b2" for call in borg.calls)


@pytest.mark.unit
@pytest.mark.parametrize("url", [INSPECT, RESTORE])
def test_restore_routes_are_admin_only(test_client, auth_headers, routes, url):
    data = {"path": "/repo", "passphrase": "pw", "archive": "a"}
    assert test_client.post(url, data=data, headers=auth_headers).status_code == 403
    assert test_client.post(url, data=data).status_code in (401, 403)
    assert routes == []


@pytest.mark.unit
def test_one_restore_at_a_time(test_client, admin_headers, routes):
    data = {"path": "/repo", "passphrase": "pw", "archive": "a"}
    assert (
        test_client.post(RESTORE, data=data, headers=admin_headers).status_code == 202
    )
    again = test_client.post(RESTORE, data=data, headers=admin_headers)
    assert again.status_code == 409
    assert (
        again.json()["detail"]["key"] == "backend.errors.thisMachine.restoreInProgress"
    )
    assert routes == [True]


@pytest.mark.unit
def test_restore_refused_on_another_database(
    test_client, admin_headers, routes, monkeypatch
):
    monkeypatch.setattr(sr.settings, "database_url", "mysql://u@h/db")
    response = test_client.post(
        RESTORE,
        data={"path": "/repo", "passphrase": "pw", "archive": "a"},
        headers=admin_headers,
    )
    assert response.status_code == 409
    assert (
        response.json()["detail"]["key"]
        == "backend.errors.thisMachine.restoreUnsupported"
    )
    assert routes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override,refused", [(None, False), ("SECRET", False), ("OTHER", True)]
)
async def test_a_different_secret_key_override_is_refused(
    known, tmp_path, monkeypatch, override, refused
):
    """SECRET_KEY in the environment wins over the restored key file, so the
    restored secrets could not be read."""
    if override is None:
        monkeypatch.delenv("SECRET_KEY", raising=False)
    else:
        monkeypatch.setenv("SECRET_KEY", override)
    borg = FakeBorg({"/repo": [("a", "2026-12-01T10:00:00", _comment())]})
    if refused:
        with pytest.raises(sr.RestoreSecretKeyOverride):
            await sr.stage_restore(
                _kit("/repo"), 0, "a", data_dir=tmp_path, runner=borg
            )
        assert not sr.pending_dir(tmp_path).exists()
    else:
        await sr.stage_restore(_kit("/repo"), 0, "a", data_dir=tmp_path, runner=borg)
        assert (sr.pending_dir(tmp_path) / "READY").exists()


@pytest.mark.asyncio
async def test_a_runner_that_raises_moves_on_to_the_next_repository(known):
    good = FakeBorg({"/alive": [("a", "2026-12-01T10:00:00", _comment())]})

    async def borg(cmd, env, cwd=None):
        if cmd[-1] == "/hangs":
            raise TimeoutError("ssh timed out")
        return await good(cmd, env, cwd)

    found = await sr.list_restorable(_kit("/hangs", "/alive"), runner=borg)
    assert [(a.repository_index, a.archive) for a in found] == [(1, "a")]


@pytest.mark.asyncio
async def test_an_empty_first_repository_falls_through(known):
    borg = FakeBorg(
        {"/new-nas": [], "/local": [("a", "2026-12-01T10:00:00", _comment())]}
    )
    found = await sr.list_restorable(_kit("/new-nas", "/local"), runner=borg)
    assert [(a.repository_index, a.archive) for a in found] == [(1, "a")]
    assert await sr.list_restorable(_kit("/new-nas"), runner=borg) == []


@pytest.mark.asyncio
async def test_a_broken_key_in_the_kit_moves_on(known):
    borg = FakeBorg({"/ok": [("a", "2026-12-01T10:00:00", _comment())]})
    broken = rk.KitRepository(name="bad", path="/bad", keyfile_b64="%%%not base64")
    found = await sr.list_restorable([broken, *_kit("/ok")], runner=borg)
    assert [a.repository_index for a in found] == [1]


@pytest.mark.asyncio
async def test_relative_paths_are_resolved_and_times_are_utc(
    known, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    seen = []

    async def borg(cmd, env, cwd=None):
        seen.append((cmd, env))
        return {"return_code": 0, "stdout": "{}", "stderr": ""}

    await sr.list_restorable(_kit("repo"), runner=borg)
    cmd, env = seen[0]
    assert cmd[-1] == str(tmp_path / "repo")
    assert env["TZ"] == "UTC"


@pytest.mark.unit
def test_non_admins_never_reach_the_kit(test_client, auth_headers, routes, monkeypatch):
    opened = []
    monkeypatch.setattr(rk, "open_kit", lambda *a: opened.append(1))
    code = rk.generate_recovery_code()
    response = test_client.post(
        INSPECT, files=_kit_upload(code), data={"code": code}, headers=auth_headers
    )
    assert response.status_code == 403
    assert opened == []


@pytest.mark.unit
def test_dashboard_restore_pauses_background_work_and_resumes_on_failure(
    test_client, admin_headers, routes, test_db, monkeypatch
):
    from app.database.models import SystemSettings

    def broken(*a, **k):
        raise sr.RestoreIncomplete("x")

    monkeypatch.setattr(sr, "stage_restore", broken)
    response = test_client.post(
        RESTORE,
        data={"path": "/repo", "passphrase": "pw", "archive": "a"},
        headers=admin_headers,
    )
    assert response.status_code == 422
    test_db.expire_all()
    row = test_db.query(SystemSettings).first()
    assert not (row and row.paused_stages)

    seen = {}

    async def staged(*a, **k):
        row = test_db.query(SystemSettings).first()
        test_db.refresh(row)
        seen["paused"] = list(row.paused_stages or [])

    monkeypatch.setattr(sr, "stage_restore", staged)
    response = test_client.post(
        RESTORE,
        data={"path": "/repo", "passphrase": "pw", "archive": "a"},
        headers=admin_headers,
    )
    assert response.status_code == 202, response.text
    assert seen["paused"], "background work is paused while staging"


@pytest.mark.unit
def test_ready_remembers_what_was_paused_before(
    test_client, admin_headers, routes, test_db, tmp_path
):
    from app.database.models import SystemSettings

    row = test_db.query(SystemSettings).first() or SystemSettings()
    row.paused_stages = ["prune"]
    test_db.add(row)
    test_db.commit()
    response = test_client.post(
        RESTORE,
        data={"path": "/repo", "passphrase": "pw", "archive": "a"},
        headers=admin_headers,
    )
    assert response.status_code == 202, response.text
    ready = json.loads((sr.pending_dir(tmp_path) / "READY").read_text())
    assert ready["paused_before"] == ["prune"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data_dir", ["/data/../../etc", "../escape", "/data/./../x", 7, "/"]
)
async def test_a_crafted_comment_cannot_reach_outside_the_extract(
    known, tmp_path, data_dir
):
    comment = json.loads(_comment())
    comment["data_dir"] = data_dir
    borg = FakeBorg({"/repo": [("a", "2026-12-01T10:00:00", json.dumps(comment))]})
    with pytest.raises(sr.RestoreIncomplete):
        await sr.stage_restore(
            _kit("/repo"), 0, "a", data_dir=tmp_path / "d", runner=borg
        )
    assert not any(c[0][1] == "extract" for c in borg.calls)
    assert not sr.pending_dir(tmp_path / "d").exists()


@pytest.mark.asyncio
async def test_symlinks_in_the_extract_are_refused(known, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("host file")

    async def borg(cmd, env, cwd=None):
        if cmd[1] == "list":
            out = {
                "archives": [
                    {
                        "archive": "a",
                        "start": "2026-12-01T10:00:00",
                        "comment": _comment(),
                    }
                ]
            }
            return {"return_code": 0, "stdout": json.dumps(out), "stderr": ""}
        staging = Path(cwd) / "data/self-backup/staging"
        staging.mkdir(parents=True)
        (staging / "borg-ui-db.sqlite").write_bytes(b"DB")
        (staging / "secret-key").write_text("S")
        (Path(cwd) / "data/ssh_keys").symlink_to(outside)
        return {"return_code": 0, "stdout": "", "stderr": ""}

    with pytest.raises(sr.RestoreIncomplete):
        await sr.stage_restore(
            _kit("/repo"), 0, "a", data_dir=tmp_path / "d", runner=borg
        )
    assert (outside / "secret").read_text() == "host file"
    assert not sr.pending_dir(tmp_path / "d").exists()


# --- PR #1630 review ---


@pytest.mark.asyncio
async def test_the_snapshot_cap_applies_after_filtering(known):
    """Fifty newer ordinary archives must not hide the settings snapshot."""
    archives = [("marked", "2026-11-01T10:00:00", _comment())] + [
        (f"plain-{i}", f"2026-12-01T{i % 24:02d}:{i % 60:02d}:00", "")
        for i in range(60)
    ]
    borg = FakeBorg({"/repo": archives})
    found = await sr.list_restorable(_kit("/repo"), runner=borg)
    assert [a.archive for a in found] == ["marked"]
    assert "--last" not in borg.calls[0][0]


@pytest.mark.asyncio
async def test_ssh_restores_keep_the_remote_borg_path(known):
    repo = rk.KitRepository(
        name="nas",
        path="ssh://u@h/b",
        passphrase="pw",
        remote_path="/opt/borg/bin/borg",
    )
    seen = {}

    async def borg(cmd, env, cwd=None):
        seen.update(env)
        return {"return_code": 0, "stdout": "{}", "stderr": ""}

    await sr.list_restorable([repo], runner=borg)
    assert seen["BORG_REMOTE_PATH"] == "/opt/borg/bin/borg"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override,restored,refused",
    [
        (None, "SECRET", False),
        ("SECRET", "SECRET", False),
        ("SECRET ", "SECRET", True),  # startup uses the override verbatim
        (None, "SECRET\n", False),  # startup strips the file; same key
        (None, " SECRET", True),  # stripping would change the key
    ],
)
async def test_the_key_after_restart_must_be_the_restored_key(
    known, tmp_path, monkeypatch, override, restored, refused
):
    if override is None:
        monkeypatch.delenv("SECRET_KEY", raising=False)
    else:
        monkeypatch.setenv("SECRET_KEY", override)

    async def borg(cmd, env, cwd=None):
        if cmd[1] == "list":
            out = {
                "archives": [
                    {
                        "archive": "a",
                        "start": "2026-12-01T10:00:00",
                        "comment": _comment(),
                    }
                ]
            }
            return {"return_code": 0, "stdout": json.dumps(out), "stderr": ""}
        staging = Path(cwd) / "data/self-backup/staging"
        staging.mkdir(parents=True)
        (staging / "borg-ui-db.sqlite").write_bytes(b"DB")
        (staging / "secret-key").write_text(restored)
        return {"return_code": 0, "stdout": "", "stderr": ""}

    if refused:
        with pytest.raises(sr.RestoreSecretKeyOverride):
            await sr.stage_restore(
                _kit("/repo"), 0, "a", data_dir=tmp_path, runner=borg
            )
    else:
        await sr.stage_restore(_kit("/repo"), 0, "a", data_dir=tmp_path, runner=borg)


@pytest.mark.unit
def test_restore_refused_while_a_previous_rollback_is_unfinished(
    test_client, admin_headers, routes, tmp_path
):
    journal = tmp_path / "restore-rollback/20261201T000000000000Z/JOURNAL.json"
    journal.parent.mkdir(parents=True)
    journal.write_text(json.dumps({"entries": []}))
    response = test_client.post(
        RESTORE,
        data={"path": "/repo", "passphrase": "pw", "archive": "a"},
        headers=admin_headers,
    )
    assert response.status_code == 409
    assert (
        response.json()["detail"]["key"]
        == "backend.errors.thisMachine.restoreUnfinished"
    )
    assert routes == []


@pytest.mark.unit
def test_restore_refused_when_the_repository_list_shifted(
    test_client, admin_headers, routes
):
    """The dashboard sends which repository it inspected; the plan may have
    changed since, and index alone would pick another one."""
    response = test_client.post(
        RESTORE,
        data={
            "path": "/repo",
            "passphrase": "pw",
            "archive": "a",
            "repository_index": "0",
            "repository_path": "/somewhere-else",
        },
        headers=admin_headers,
    )
    assert response.status_code == 409
    assert (
        response.json()["detail"]["key"]
        == "backend.errors.thisMachine.restoreSourceChanged"
    )
    assert routes == []


def test_comment_only_when_borg_ui_state_was_staged(test_db, tmp_path, monkeypatch):
    monkeypatch.setattr(sb.settings, "data_dir", str(tmp_path))
    assert sb.with_self_backup_comment(["--x"], test_db) == ["--x"]
    staging = sb.staging_dir(tmp_path)
    staging.mkdir(parents=True)
    (staging / sb.SNAPSHOT_NAME).write_bytes(b"DB")
    (staging / sb.SECRET_KEY_NAME).write_text("K")
    assert "--comment" in sb.with_self_backup_comment(["--x"], test_db)


@pytest.mark.asyncio
async def test_a_chosen_snapshot_past_the_list_cap_still_restores(
    known, tmp_path, monkeypatch
):
    """New backups after inspection can push the chosen one past the cap."""
    monkeypatch.setattr(sr, "MAX_ARCHIVES", 2)
    borg = FakeBorg(
        {
            "/repo": [
                ("oldest", "2026-11-01T10:00:00", _comment()),
                ("newer-1", "2026-12-01T10:00:00", _comment()),
                ("newer-2", "2026-12-02T10:00:00", _comment()),
            ]
        }
    )
    listed = await sr.list_restorable(_kit("/repo"), runner=borg)
    assert [a.archive for a in listed] == ["newer-2", "newer-1"]
    await sr.stage_restore(_kit("/repo"), 0, "oldest", data_dir=tmp_path, runner=borg)
    assert (sr.pending_dir(tmp_path) / "READY").exists()


@pytest.mark.asyncio
async def test_ready_records_the_resolved_location_of_a_typed_path(
    known, tmp_path, monkeypatch
):
    """A path typed by hand (relative, or with ~) is recorded as Borg used
    it, so start-up can match it to the restored repository."""
    monkeypatch.chdir(tmp_path)
    borg = FakeBorg(
        {str(tmp_path / "repo"): [("a", "2026-12-01T10:00:00", _comment())]}
    )
    repo = rk.KitRepository(name="typed", path="repo", passphrase="pw")
    await sr.stage_restore([repo], 0, "a", data_dir=tmp_path / "d", runner=borg)
    ready = json.loads((sr.pending_dir(tmp_path / "d") / "READY").read_text())
    assert ready["repository_path"] == str(tmp_path / "repo")


# --- PostgreSQL installs ---


@pytest.fixture
def on_postgres(monkeypatch):
    monkeypatch.setattr(sr.settings, "database_url", "postgresql+psycopg://u@h/db")


PG = [("a", "2026-12-01T10:00:00", _comment(database="postgresql"))]


@pytest.mark.asyncio
async def test_stage_on_postgres_takes_the_snapshot_folder(
    known, on_postgres, tmp_path
):
    borg = FakeBorg({"/repo": PG})
    await sr.stage_restore(_kit("/repo"), 0, "a", data_dir=tmp_path, runner=borg)
    pending = sr.pending_dir(tmp_path)
    assert (pending / "db.pg/manifest.json").is_file()
    assert (pending / "db.pg/users.copy").read_bytes() == b"ROWS"
    assert not (pending / "borg.db").exists()
    assert (pending / ".secret_key").read_text() == "SECRET"
    assert (pending / "READY").is_file()
    extract = next(c for c in borg.calls if c[0][1] == "extract")[0]
    assert "data/self-backup/staging/borg-ui-db.pg" in extract
    assert "data/self-backup/staging/borg-ui-db.sqlite" not in extract


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "archived, url, label",
    [
        (None, "postgresql+psycopg://u@h/db", "SQLite"),
        ("sqlite", "postgresql+psycopg://u@h/db", "SQLite"),
        ("postgresql", "sqlite:////data/borg.db", "PostgreSQL"),
    ],
)
async def test_a_snapshot_of_another_database_is_not_restored(
    known, monkeypatch, tmp_path, archived, url, label
):
    monkeypatch.setattr(sr.settings, "database_url", url)
    borg = FakeBorg(
        {"/repo": [("a", "2026-12-01T10:00:00", _comment(database=archived))]}
    )
    (found,) = await sr.list_restorable(_kit("/repo"), runner=borg)
    assert not found.compatible
    assert found.reason_key == "backend.errors.thisMachine.restoreOtherDatabase"
    assert found.reason_params == {"database": label}
    with pytest.raises(sr.RestoreOtherDatabase):
        await sr.stage_restore(_kit("/repo"), 0, "a", data_dir=tmp_path, runner=borg)
    assert not sr.pending_dir(tmp_path).exists()
    assert not any(c[0][1] == "extract" for c in borg.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("planted", ["symlink", "folder", "no-manifest"])
async def test_a_postgres_snapshot_must_be_plain_files(
    known, on_postgres, tmp_path, planted
):
    fake = FakeBorg({"/repo": PG})

    async def borg(cmd, env, cwd=None):
        result = await fake(cmd, env, cwd)
        if cmd[1] == "extract":
            folder = Path(cwd) / "data/self-backup/staging" / sb.PG_SNAPSHOT_NAME
            if planted == "symlink":
                (folder / "users.copy").unlink()
                (folder / "users.copy").symlink_to("/etc/hostname")
            elif planted == "folder":
                (folder / "nested").mkdir()
            else:
                (folder / "manifest.json").unlink()
        return result

    with pytest.raises(sr.RestoreIncomplete):
        await sr.stage_restore(_kit("/repo"), 0, "a", data_dir=tmp_path, runner=borg)
    assert not sr.pending_dir(tmp_path).exists()


@pytest.mark.unit
def test_restore_is_accepted_on_postgres(
    test_client, admin_headers, routes, on_postgres, monkeypatch
):
    monkeypatch.setattr(sr, "_default_runner", FakeBorg({"/repo": PG}))
    response = test_client.post(
        RESTORE,
        data={"path": "/repo", "passphrase": "pw", "archive": "a"},
        headers=admin_headers,
    )
    assert response.status_code == 202, response.text
    assert routes == [True]
    assert (sr.pending_dir(Path(sr.settings.data_dir)) / "db.pg").is_dir()


@pytest.mark.unit
def test_restore_of_a_sqlite_snapshot_is_refused_on_postgres(
    test_client, admin_headers, routes, on_postgres
):
    response = test_client.post(
        RESTORE,
        data={"path": "/repo", "passphrase": "pw", "archive": "a"},
        headers=admin_headers,
    )
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["key"] == "backend.errors.thisMachine.restoreOtherDatabase"
    assert detail["params"] == {"database": "SQLite"}
    assert routes == []


def test_comment_on_postgres_needs_the_snapshot_folder(
    test_db, tmp_path, monkeypatch, on_postgres
):
    monkeypatch.setattr(sb.settings, "data_dir", str(tmp_path))
    staging = sb.staging_dir(tmp_path)
    staging.mkdir(parents=True)
    (staging / sb.SECRET_KEY_NAME).write_text("K")
    # A SQLite copy is not what a PostgreSQL install stages.
    (staging / sb.SNAPSHOT_NAME).write_bytes(b"DB")
    assert sb.with_self_backup_comment(["--x"], test_db) == ["--x"]
    (staging / sb.PG_SNAPSHOT_NAME).mkdir()
    (staging / sb.PG_SNAPSHOT_NAME / "manifest.json").write_text("{}")
    flags = sb.with_self_backup_comment(["--x"], test_db)
    comment = json.loads(flags[-1].replace("{{", "{").replace("}}", "}"))
    assert comment["database"] == "postgresql"
