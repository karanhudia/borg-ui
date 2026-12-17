"""Password-type script parameter values stored outside `script_hooks`.

Schedules, backup plans and repositories keep script parameter values in
older fields (`pre/post_backup_script_parameters`, and the per-source hooks of
`source_locations`). A password-type value is stored encrypted with the app
secret, like `BackupPlanScript.parameter_values`, and an API response shows
it as `***`. A client that sends `***` back keeps the stored value.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Iterable, Optional

MASKED_VALUE = "***"
SOURCE_HOOK_GROUPS = ("database", "container", "app")
HOOK_TYPES = ("pre", "post")


def secret_parameter_names(parameters: Iterable[dict[str, Any]]) -> set[str]:
    """Names of the password-type parameters in a parameter definition list."""
    return {
        str(param.get("name"))
        for param in parameters or []
        if isinstance(param, dict) and param.get("type") == "password"
    }


def library_script_secret_names(script: Any) -> set[str]:
    """Password-type parameter names of a library `Script` row."""
    raw = getattr(script, "parameters", None) if script is not None else None
    if not raw:
        return set()
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        return set()
    return secret_parameter_names(decoded if isinstance(decoded, list) else [])


def inline_script_secret_names(script_text: Optional[str]) -> set[str]:
    """Password-type parameter names of an inline script, by naming rule."""
    from app.utils.script_params import parse_script_parameters

    return secret_parameter_names(parse_script_parameters(script_text or ""))


def _is_sealed(value: str) -> bool:
    from app.core.security import decrypt_secret

    try:
        decrypt_secret(value)
    except Exception:
        return False
    return True


def _seal(value: Any) -> str:
    from app.core.security import encrypt_secret

    text = str(value)
    return text if _is_sealed(text) else encrypt_secret(text)


def reveal_parameter_value(value: Any) -> Any:
    """The plain value of a stored parameter; a value stored before
    encryption (or not a secret at all) is returned as it is."""
    if not isinstance(value, str) or not value:
        return value
    from app.core.security import decrypt_secret

    try:
        return decrypt_secret(value)
    except Exception:
        return value


def reveal_parameter_values(values: Any, secret_names: set[str]) -> Any:
    """`values` with each password-type value decrypted."""
    if not isinstance(values, dict) or not secret_names:
        return values
    return {
        name: reveal_parameter_value(value) if name in secret_names else value
        for name, value in values.items()
    }


def seal_parameter_values(
    values: Any,
    secret_names: set[str],
    previous: Any = None,
) -> Any:
    """`values` with each password-type value encrypted. `***` keeps the
    previous stored value, or is dropped (the default applies) when there is
    none. Idempotent: a value that is already encrypted is kept."""
    if not isinstance(values, dict) or not secret_names:
        return values
    previous = previous if isinstance(previous, dict) else {}
    sealed: dict[str, Any] = {}
    for name, value in values.items():
        if name not in secret_names or value in (None, ""):
            sealed[name] = value
        elif value == MASKED_VALUE:
            kept = previous.get(name)
            if kept not in (None, "", MASKED_VALUE):
                sealed[name] = _seal(kept)
        else:
            sealed[name] = _seal(value)
    return sealed


def mask_parameter_values(values: Any, secret_names: set[str]) -> Any:
    """`values` for an API response: password-type values as `***`."""
    if not isinstance(values, dict) or not secret_names:
        return values
    return {
        name: (
            MASKED_VALUE if name in secret_names and value not in (None, "") else value
        )
        for name, value in values.items()
    }


def _location_hooks(location: Any):
    """(group, hook, group dict) for every script hook of a source location."""
    if not isinstance(location, dict):
        return
    for group in SOURCE_HOOK_GROUPS:
        config = location.get(group)
        if not isinstance(config, dict):
            continue
        for hook in HOOK_TYPES:
            if config.get(f"{hook}_backup_script_id") is not None:
                yield group, hook, config


def _previous_hook_values(
    previous: list, index: int, group: str, hook: str, script_id: Any
) -> Optional[dict]:
    """The stored values of the same hook: same position first, then any
    location whose hook of that kind runs the same script."""
    candidates = []
    if 0 <= index < len(previous):
        candidates.append(previous[index])
    candidates.extend(previous)
    for location in candidates:
        config = location.get(group) if isinstance(location, dict) else None
        if (
            isinstance(config, dict)
            and config.get(f"{hook}_backup_script_id") == script_id
        ):
            values = config.get(f"{hook}_backup_script_parameters")
            if isinstance(values, dict):
                return values
    return None


def _map_location_hooks(
    locations: Any,
    transform: Callable[[dict, set[str], Optional[dict]], Any],
    secret_names_for: Callable[[Any], set[str]],
    previous: Any = None,
) -> Any:
    if not isinstance(locations, list):
        return locations
    previous = previous if isinstance(previous, list) else []
    result = []
    for index, location in enumerate(locations):
        if not isinstance(location, dict):
            result.append(location)
            continue
        updated = dict(location)
        for group, hook, config in _location_hooks(location):
            key = f"{hook}_backup_script_parameters"
            values = config.get(key)
            if not isinstance(values, dict):
                continue
            script_id = config.get(f"{hook}_backup_script_id")
            names = secret_names_for(script_id)
            if not names:
                continue
            group_config = dict(updated[group])
            group_config[key] = transform(
                values,
                names,
                _previous_hook_values(previous, index, group, hook, script_id),
            )
            updated[group] = group_config
        result.append(updated)
    return result


def seal_source_location_parameters(
    locations: Any,
    secret_names_for: Callable[[Any], set[str]],
    previous: Any = None,
) -> Any:
    """Normalized source locations with every per-source hook's password
    values encrypted (`***` keeps the stored value of the same hook)."""
    return _map_location_hooks(
        locations, seal_parameter_values, secret_names_for, previous
    )


def mask_source_location_parameters(
    locations: Any, secret_names_for: Callable[[Any], set[str]]
) -> Any:
    """Source locations for an API response: per-source hook password values
    as `***`."""
    return _map_location_hooks(
        locations,
        lambda values, names, _previous: mask_parameter_values(values, names),
        secret_names_for,
    )


def reveal_source_location_parameters(
    locations: Any, secret_names_for: Callable[[Any], set[str]]
) -> Any:
    """Source locations with per-source hook password values decrypted."""
    return _map_location_hooks(
        locations,
        lambda values, names, _previous: reveal_parameter_values(values, names),
        secret_names_for,
    )


def script_secret_names_lookup(db: Any) -> Callable[[Any], set[str]]:
    """A cached `script id -> password-type parameter names` lookup."""
    from app.database.models import Script

    cache: dict[Any, set[str]] = {}

    def lookup(script_id: Any) -> set[str]:
        if script_id is None:
            return set()
        if script_id not in cache:
            script = db.query(Script).filter(Script.id == script_id).first()
            cache[script_id] = library_script_secret_names(script)
        return cache[script_id]

    return lookup
