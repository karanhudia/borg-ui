"""Recovery kit: everything a fresh install needs to reach the This machine
backups, sealed with a code the user writes down.

Spec: docs/engineering/specs/2026-11-20-this-machine.md, section 3.
"""

import base64
import configparser
import csv
import hashlib
import json
import os
import re
import secrets
import socket
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from typing import Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session, object_session

from app.config import get_runtime_app_version, settings
from app.database.models import RcloneRemote
from app.services import this_machine as tm
from app.services import this_machine_status as tms
from app.services.rclone_repository_service import rclone_repository_service

CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE_LENGTH = 24
FORMAT = "borgkit"
VERSION = 1
SCRYPT_N = 2**15
# A kit is untrusted input: cap the cost it can ask for.
MAX_SCRYPT_N = 2**17
# Docker symlinks it to /data/borg_keys (entrypoint), like the keyfile routes.
KEYS_DIR = Path("~/.config/borg/keys").expanduser()
DIRECT_RCLONE = re.compile(r"^rclone:([^:/]+):(.+)$")


class KitInvalid(Exception):
    """Not a recovery kit, or one this version cannot read."""


class KitCodeMismatch(Exception):
    """The code does not open this kit (wrong code or a changed file)."""


class KitIncomplete(Exception):
    """A kit made now could not reach this repository or remote (name)."""

    key = ""

    def __init__(self, name: str):
        super().__init__(name)
        self.name = name


class KitKeyfileMissing(KitIncomplete):
    key = "kitKeyfileMissing"


class KitRemoteMissing(KitIncomplete):
    """An rclone remote whose real settings this server cannot read."""

    key = "kitRemoteMissing"


class KitSsh(BaseModel):
    host: str
    port: int = 22
    username: str
    private_key_b64: Optional[str] = None


class KitRclone(BaseModel):
    remote_name: str
    remote_path: str
    config_section: dict[str, str]
    # Remotes a crypt, alias or similar remote points at, by section name.
    wrapped_sections: dict[str, dict[str, str]] = {}


class KitRepository(BaseModel):
    name: str
    path: str
    borg_version: int = 1
    encryption: Optional[str] = None
    passphrase: Optional[str] = None
    keyfile_b64: Optional[str] = None
    ssh: Optional[KitSsh] = None
    rclone: Optional[KitRclone] = None
    # Path of borg on the remote host, when it is not on its PATH.
    remote_path: Optional[str] = None


class KitPayload(BaseModel):
    repositories: list[KitRepository]
    secret_key_b64: str
    created_at: str
    hostname: str
    borg_ui_version: str


def generate_recovery_code() -> str:
    chars = "".join(secrets.choice(CROCKFORD) for _ in range(CODE_LENGTH))
    return "-".join(chars[i : i + 4] for i in range(0, CODE_LENGTH, 4))


def normalize_code(code: str) -> str:
    # Pasted codes can carry tabs, line breaks or non-breaking spaces.
    cleaned = re.sub(r"[\s-]", "", code.upper())
    return cleaned.translate(str.maketrans({"O": "0", "I": "1", "L": "1"}))


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _key(code: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(
        normalize_code(code).encode()
    )


def _aad(envelope: dict) -> bytes:
    return json.dumps({"format": envelope["format"], "v": envelope["v"]}).encode()


def seal(payload: KitPayload, code: str) -> bytes:
    salt, nonce = os.urandom(16), os.urandom(12)
    envelope = {
        "format": FORMAT,
        "v": VERSION,
        "kdf": "scrypt",
        "n": SCRYPT_N,
        "r": 8,
        "p": 1,
        "salt": _b64(salt),
        "nonce": _b64(nonce),
    }
    key = _key(code, salt, SCRYPT_N, 8, 1)
    ct = AESGCM(key).encrypt(nonce, payload.model_dump_json().encode(), _aad(envelope))
    envelope["ct"] = _b64(ct)
    return json.dumps(envelope).encode()


def open_kit(data: bytes, code: str) -> KitPayload:
    try:
        envelope = json.loads(data)
        if not isinstance(envelope, dict) or envelope.get("format") != FORMAT:
            raise KitInvalid()
        if envelope.get("v") != VERSION or envelope.get("kdf") != "scrypt":
            raise KitInvalid()
        n, r, p = int(envelope["n"]), int(envelope["r"]), int(envelope["p"])
        if not (2 <= n <= MAX_SCRYPT_N and 1 <= r <= 16 and 1 <= p <= 4):
            raise KitInvalid()
        salt = base64.b64decode(envelope["salt"], validate=True)
        nonce = base64.b64decode(envelope["nonce"], validate=True)
        ct = base64.b64decode(envelope["ct"], validate=True)
        key = _key(code, salt, n, r, p)
    except KitInvalid:
        raise
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        raise KitInvalid() from exc
    try:
        plain = AESGCM(key).decrypt(nonce, ct, _aad(envelope))
    except (InvalidTag, ValueError) as exc:
        raise KitCodeMismatch() from exc
    try:
        return KitPayload.model_validate_json(plain)
    except ValidationError as exc:
        raise KitInvalid() from exc


def kit_fingerprint(payload: KitPayload) -> str:
    """Changes when a kit made now would open different repositories or
    hold a different key; not when it was made or on which host."""
    repositories = sorted(
        (
            repo.path,
            repo.borg_version,
            repo.passphrase or "",
            repo.keyfile_b64 or "",
            repo.ssh.model_dump_json() if repo.ssh else "",
            repo.rclone.model_dump_json() if repo.rclone else "",
        )
        for repo in payload.repositories
    )
    material = json.dumps([repositories, payload.secret_key_b64])
    return hashlib.sha256(material.encode()).hexdigest()


# What a kit made now would hold.


def _ssh(repo) -> Optional[KitSsh]:
    from app.core.security import decrypt_secret
    from app.database.models import SSHKey
    from app.utils.ssh_utils import resolve_repository_ssh_connection

    db = object_session(repo)
    # The connection and key Borg itself uses (resolve_repo_ssh_key_file):
    # the repository's connection, else its own key, else a connection that
    # matches its ssh:// URL.
    connection = resolve_repository_ssh_connection(repo, db)
    url = urlsplit(repo.path or "") if (repo.path or "").startswith("ssh://") else None
    host = connection.host if connection else (repo.host or (url and url.hostname))
    if not host:
        return None
    if repo.ssh_key_id and not repo.connection_id:
        key_id = repo.ssh_key_id
    else:
        key_id = connection.ssh_key_id if connection else None
    # Without a key of its own, SSH uses what Borg UI deploys to ~/.ssh at
    # start-up: the system key.
    row = (
        db.get(SSHKey, key_id)
        if key_id
        else db.query(SSHKey).filter(SSHKey.is_system_key.is_(True)).first()
    )
    key = None
    if row is not None and row.private_key:
        key = _b64(decrypt_secret(row.private_key).encode())
    if connection:
        port, username = connection.port, connection.username
    else:
        # Repository.port defaults to 22, so a URL-only repository's own
        # port has to come from its URL first.
        try:
            url_port = url.port if url and not repo.host else None
        except ValueError:  # a malformed port in an old URL
            url_port = None
        port = url_port or repo.port
        username = repo.username or (url and url.username)
    return KitSsh(
        host=host, port=port or 22, username=username or "", private_key_b64=key
    )


def _referenced_remotes(section: dict[str, str]) -> list[str]:
    """Remotes a section points at: "remote" (crypt, alias, chunker) and
    "upstreams" (union). rclone reads upstreams as space-separated CSV:
    double quotes group, anything else is literal."""
    upstreams = [
        field
        for row in csv.reader([section.get("upstreams", "")], delimiter=" ")
        for field in row
        if field
    ]
    names = []
    for target in [section.get("remote", ""), *upstreams]:
        name = target.split(":", 1)[0] if ":" in target else ""
        # Remote names never hold "/": "/mnt/copy:ro" is a local path with
        # a union tag, not a section.
        if name and "/" not in name:
            names.append(name)
    return names


# rclone reads these credentials from a file; each has an inline twin.
CREDENTIAL_FILES = {
    # Single line, line breaks written as \n (rclone sftp docs).
    "key_file": ("key_pem", lambda text: text.strip().replace("\n", "\\n")),
    "service_account_file": (
        "service_account_credentials",
        lambda text: json.dumps(json.loads(text)),
    ),
}


# Credentials rclone only reads from a file; a fresh host would not have it.
UNPACKABLE_FILES = ("shared_credentials_file", "client_cert", "client_key")


def _inline_credential_files(
    section: dict[str, str], name: str = "", strict: bool = True
) -> dict[str, str]:
    """A fresh host has none of this server's files: put the contents in."""
    section = dict(section)
    if strict and any(section.get(key) for key in UNPACKABLE_FILES):
        raise KitRemoteMissing(name)
    for file_key, (inline_key, convert) in CREDENTIAL_FILES.items():
        path = section.get(file_key)
        if not path:
            continue
        if section.get(inline_key):
            # rclone uses the inline value when both are set.
            del section[file_key]
            continue
        try:
            text = Path(os.path.expandvars(path)).expanduser().read_text()
            section[inline_key] = convert(text)
        except (OSError, UnicodeError, ValueError):
            if strict:
                raise KitRemoteMissing(name)
            continue
        del section[file_key]
    return section


def _rclone_for(
    remote: RcloneRemote, remote_path: str, strict: bool = False
) -> KitRclone:
    def read(name: str) -> dict[str, str]:
        return rclone_repository_service._rclone_config_section(
            SimpleNamespace(name=name, config_path=remote.config_path)
        )

    # Read once: with no readable section the helper falls back to the
    # display copy, whose secrets are "***": fine for the staleness check,
    # never for a kit.
    values = read(remote.name)
    if strict and not values:
        raise KitRemoteMissing(remote.name)
    section = _inline_credential_files(
        rclone_repository_service._agent_rclone_config(remote, values),
        remote.name,
        strict,
    )
    wrapped: dict[str, dict[str, str]] = {}
    pending = _referenced_remotes(section)
    while pending:
        name = pending.pop()
        if name in wrapped or name == remote.name:
            continue
        inner = read(name)
        if not inner:
            if strict:
                raise KitRemoteMissing(name)
            continue
        wrapped[name] = _inline_credential_files(inner, name, strict)
        pending += _referenced_remotes(inner)
    return KitRclone(
        remote_name=remote.name,
        remote_path=remote_path,
        config_section=section,
        wrapped_sections=wrapped,
    )


def _rclone(repo, strict: bool = False) -> Optional[KitRclone]:
    storage = repo.storage
    if storage is not None and storage.rclone_remote is not None:
        return _rclone_for(
            storage.rclone_remote, storage.rclone_remote_path or "", strict
        )
    # A direct rclone repository (Borg 2) names its remote in the path:
    # rclone:<remote>:<path>.
    match = DIRECT_RCLONE.match(repo.path or "")
    if match is None:
        return None
    remote = (
        object_session(repo)
        .query(RcloneRemote)
        .filter(RcloneRemote.name == match.group(1))
        .first()
    )
    if remote is None:
        if strict:
            raise KitRemoteMissing(match.group(1))
        return None
    return _rclone_for(remote, match.group(2), strict)


def _repository_id(repo) -> Optional[str]:
    """The id Borg wrote into a local repository's config."""
    parser = configparser.RawConfigParser()
    try:
        parser.read_string((Path(repo.path) / "config").read_text())
        return parser.get("repository", "id").strip()
    except (OSError, UnicodeError, configparser.Error):
        return None


def _keyfile(repo) -> Optional[str]:
    """The keyfile of a repository that keeps one on this server: the name
    Borg UI gives uploaded and imported keys, else, for a local repository,
    the file whose first line names its id (Borg's own naming)."""
    if not repo.has_keyfile:
        return None
    from app.api.repositories import _borg_keyfile_name

    try:
        return _b64((KEYS_DIR / _borg_keyfile_name(repo.path)).read_bytes())
    except OSError:
        pass
    repo_id = _repository_id(repo)
    if not repo_id:
        return None
    header = f"BORG_KEY {repo_id}".encode()
    try:
        files = sorted(KEYS_DIR.iterdir())
    except OSError:
        return None
    for path in files:
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if data.split(b"\n", 1)[0].strip() == header:
            return _b64(data)
    # ponytail: an SSH repository's key under a name Borg chose is not found;
    # create_kit refuses then instead of saving a kit that cannot open it.
    return None


def build_kit_payload(db: Session, strict: bool = False) -> KitPayload:
    """strict: refuse (KitIncomplete) rather than make
    a kit that could not reach a repository. The staleness check is lenient."""
    plan = tm.system_plan(db)
    repositories = tms._plan_repositories(db, plan) if plan else []
    host_root = tm._host_root()
    host_dev = tms._device(host_root or Path(settings.data_dir))
    # Off-machine copies first: they survive the disk this one is on.
    repositories.sort(key=lambda repo: not tms.is_off_machine(repo, host_dev))
    entries = []
    for repo in repositories:
        keyfile = _keyfile(repo)
        if strict and repo.has_keyfile and keyfile is None:
            raise KitKeyfileMissing(repo.name)
        entries.append(
            KitRepository(
                name=repo.name,
                path=repo.path,
                borg_version=repo.borg_version or 1,
                encryption=repo.encryption,
                passphrase=repo.passphrase,
                keyfile_b64=keyfile,
                ssh=_ssh(repo),
                rclone=_rclone(repo, strict),
                remote_path=repo.remote_path or None,
            )
        )
    return KitPayload(
        repositories=entries,
        secret_key_b64=_b64(settings.secret_key.encode()),
        created_at=datetime.utcnow().replace(microsecond=0).isoformat(),
        hostname=socket.gethostname(),
        borg_ui_version=get_runtime_app_version(),
    )


def _filename(hostname: str, now: datetime) -> str:
    host = re.sub(r"[^A-Za-z0-9.-]+", "-", hostname).strip("-.") or "borg-ui"
    return f"borg-ui-recovery-kit-{host}-{now:%Y-%m-%d}.borgkit"


def create_kit(db: Session) -> dict:
    """A new code and kit. Nothing is recorded until the user saves it."""
    payload = build_kit_payload(db, strict=True)
    code = generate_recovery_code()
    return {
        "code": code,
        "filename": _filename(payload.hostname, datetime.utcnow()),
        "kit_b64": _b64(seal(payload, code)),
        "fingerprint": kit_fingerprint(payload),
    }


def record_saved(db: Session, fingerprint: str) -> datetime:
    """The user downloaded a kit; it covers the state it was made from."""
    row = tms._settings_row(db)
    row.recovery_kit_fingerprint = fingerprint
    row.recovery_kit_downloaded_at = datetime.utcnow()
    db.commit()
    return row.recovery_kit_downloaded_at


def kit_current(db: Session, stored: Optional[str]) -> bool:
    return bool(stored) and stored == kit_fingerprint(build_kit_payload(db))
