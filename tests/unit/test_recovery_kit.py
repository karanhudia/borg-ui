import base64
import json
import re

import pytest

from app.services import recovery_kit as rk


def _payload(**overrides):
    data = {
        "repositories": [
            {
                "name": "Offsite",
                "path": "ssh://u@h:22/backups/repo",
                "borg_version": 1,
                "encryption": "repokey-blake2",
                "passphrase": "pass-a",
                "ssh": {
                    "host": "h",
                    "port": 22,
                    "username": "u",
                    "private_key_b64": base64.b64encode(b"KEY").decode(),
                },
            },
            {
                "name": "This machine (local)",
                "path": "/local/var/backups/borg-ui",
                "borg_version": 1,
                "encryption": "repokey-blake2",
                "passphrase": "pass-b",
            },
        ],
        "secret_key_b64": base64.b64encode(b"secret").decode(),
        "created_at": "2026-12-01T00:00:00",
        "hostname": "box",
        "borg_ui_version": "2.4.11",
    }
    data.update(overrides)
    return rk.KitPayload.model_validate(data)


@pytest.fixture(autouse=True)
def fast_kdf(monkeypatch):
    # The real cost (2**15) is covered by one test below.
    monkeypatch.setattr(rk, "SCRYPT_N", 2**10)


def test_code_is_24_crockford_chars_in_groups_of_four():
    code = rk.generate_recovery_code()
    assert re.fullmatch(r"([0-9A-HJKMNP-TV-Z]{4}-){5}[0-9A-HJKMNP-TV-Z]{4}", code)
    assert rk.generate_recovery_code() != code


def test_normalize_accepts_lowercase_spaces_and_lookalikes():
    assert rk.normalize_code("abcd-o1il 2345") == "ABCD01112345"


def test_round_trip():
    code = rk.generate_recovery_code()
    payload = _payload()
    assert rk.open_kit(rk.seal(payload, code), code.lower()) == payload


def test_envelope_is_versioned_json_with_the_real_cost(monkeypatch):
    monkeypatch.setattr(rk, "SCRYPT_N", 2**15)
    envelope = json.loads(rk.seal(_payload(), rk.generate_recovery_code()))
    assert envelope["format"] == "borgkit"
    assert envelope["v"] == 1
    assert envelope["kdf"] == "scrypt"
    assert (envelope["n"], envelope["r"], envelope["p"]) == (2**15, 8, 1)


def test_wrong_code_is_a_mismatch():
    data = rk.seal(_payload(), rk.generate_recovery_code())
    with pytest.raises(rk.KitCodeMismatch):
        rk.open_kit(data, rk.generate_recovery_code())


def test_flipped_ciphertext_byte_is_a_mismatch():
    code = rk.generate_recovery_code()
    envelope = json.loads(rk.seal(_payload(), code))
    ct = bytearray(base64.b64decode(envelope["ct"]))
    ct[0] ^= 1
    envelope["ct"] = base64.b64encode(bytes(ct)).decode()
    with pytest.raises(rk.KitCodeMismatch):
        rk.open_kit(json.dumps(envelope).encode(), code)


@pytest.mark.parametrize(
    "data", [b"not json", b"[]", b'{"format": "zip"}', b'{"format": "borgkit"}']
)
def test_garbage_is_invalid(data):
    with pytest.raises(rk.KitInvalid):
        rk.open_kit(data, rk.generate_recovery_code())


def test_unknown_version_is_invalid():
    code = rk.generate_recovery_code()
    envelope = json.loads(rk.seal(_payload(), code))
    envelope["v"] = 2
    with pytest.raises(rk.KitInvalid):
        rk.open_kit(json.dumps(envelope).encode(), code)


def test_absurd_kdf_cost_is_invalid_not_a_hang():
    code = rk.generate_recovery_code()
    envelope = json.loads(rk.seal(_payload(), code))
    envelope["n"] = 2**30
    with pytest.raises(rk.KitInvalid):
        rk.open_kit(json.dumps(envelope).encode(), code)


def test_fingerprint_follows_secrets_not_order():
    payload = _payload()
    swapped = _payload(
        repositories=list(reversed(payload.model_dump()["repositories"]))
    )
    assert rk.kit_fingerprint(payload) == rk.kit_fingerprint(swapped)

    changed = payload.model_dump()
    changed["repositories"][1]["passphrase"] = "other"
    assert rk.kit_fingerprint(payload) != rk.kit_fingerprint(
        rk.KitPayload.model_validate(changed)
    )
    assert rk.kit_fingerprint(payload) != rk.kit_fingerprint(
        _payload(secret_key_b64=base64.b64encode(b"rotated").decode())
    )


def test_fingerprint_ignores_when_and_where_it_was_made():
    assert rk.kit_fingerprint(_payload()) == rk.kit_fingerprint(
        _payload(created_at="2027-01-01T00:00:00", hostname="other")
    )


def test_fingerprint_follows_the_borg_version():
    changed = _payload().model_dump()
    changed["repositories"][0]["borg_version"] = 2
    assert rk.kit_fingerprint(_payload()) != rk.kit_fingerprint(
        rk.KitPayload.model_validate(changed)
    )


@pytest.mark.parametrize("cost", [float("inf"), "abc", [1], 1.5])
def test_odd_kdf_costs_are_invalid(cost):
    code = rk.generate_recovery_code()
    envelope = json.loads(rk.seal(_payload(), code))
    envelope["n"] = cost
    data = json.dumps(envelope).encode()
    with pytest.raises(rk.KitInvalid):
        rk.open_kit(data, code)


def test_referenced_remotes_follow_rclone_quoting():
    section = {"upstreams": '"a:dir with spaces" b:y:ro c:z', "remote": ""}
    assert rk._referenced_remotes(section) == ["a", "b", "c"]
    assert rk._referenced_remotes({"remote": "crypt-base:bucket"}) == ["crypt-base"]


def test_local_upstreams_are_not_remotes():
    section = {"upstreams": "/mnt/copy:ro ./rel:nc b:backup"}
    assert rk._referenced_remotes(section) == ["b"]


@pytest.mark.parametrize(
    "inline_key,file_key",
    [("key_pem", "key_file"), ("service_account_credentials", "service_account_file")],
)
def test_inline_credentials_win_over_files(tmp_path, inline_key, file_key):
    """rclone uses the inline value when both are set; the file may be gone."""
    section = {inline_key: "INLINE", file_key: str(tmp_path / "missing")}
    assert rk._inline_credential_files(section, name="r") == {inline_key: "INLINE"}


def test_upstreams_follow_rclone_csv_rules():
    """rclone reads upstreams as space-separated CSV: double quotes group,
    an apostrophe is just a character."""
    section = {"upstreams": '"a:dir with spaces"  b:owner\'s c:z:ro'}
    assert rk._referenced_remotes(section) == ["a", "b", "c"]


@pytest.mark.parametrize(
    "key", ["shared_credentials_file", "client_cert", "client_key"]
)
def test_credential_files_without_an_inline_twin_refuse_the_kit(key):
    with pytest.raises(rk.KitRemoteMissing):
        rk._inline_credential_files({"type": "s3", key: "/creds"}, name="s3")
    # The status check stays lenient.
    assert rk._inline_credential_files({key: "/creds"}, strict=False) == {key: "/creds"}


def test_credential_file_paths_expand_variables(tmp_path, monkeypatch):
    (tmp_path / "id").write_text("PEM")
    monkeypatch.setenv("KIT_TEST_DIR", str(tmp_path))
    section = rk._inline_credential_files({"key_file": "${KIT_TEST_DIR}/id"})
    assert section == {"key_pem": "PEM"}


def test_ssh_details_come_from_the_url_when_columns_are_empty(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    no_system_key = MagicMock()
    no_system_key.query.return_value.filter.return_value.first.return_value = None
    monkeypatch.setattr(rk, "object_session", lambda _repo: no_system_key)

    repo = SimpleNamespace(
        repository_connection=None,
        host=None,
        port=None,
        username=None,
        ssh_key_id=None,
        path="ssh://borg@nas.lan:2222/./backups/box",
    )
    ssh = rk._ssh(repo)
    assert (ssh.host, ssh.port, ssh.username) == ("nas.lan", 2222, "borg")


def test_normalize_drops_any_whitespace():
    assert rk.normalize_code("abcd\t-efgh\n jkmn\u00a0pqrs") == "ABCDEFGHJKMNPQRS"
