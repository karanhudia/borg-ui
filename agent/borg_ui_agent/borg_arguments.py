"""Validate Borg operands without changing their spelling or authorization."""

from urllib.parse import urlsplit


def validate_operand(value: str, field: str, *, archive_path: bool = False) -> str:
    """Reject option-like values, including after archived-path normalization."""
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError(f"Invalid {field}")
    candidate = value.strip()
    if archive_path:
        candidate = candidate.strip("/").lstrip()
    if candidate.startswith("-"):
        raise ValueError(f"{field} must not start with a hyphen")
    return value


def validate_source(value: str) -> str:
    """Accept local paths and the supported SSH URL syntax."""
    validate_operand(value, "backup source")
    candidate = value.strip()
    if candidate.startswith("ssh://"):
        try:
            parsed = urlsplit(candidate)
            if not parsed.hostname or not parsed.path or parsed.password is not None:
                raise ValueError("Invalid SSH backup source")
            # Accessing port also validates its syntax and range.
            parsed.port
        except ValueError as exc:
            raise ValueError("Invalid SSH backup source") from exc
    return value


def validate_repository_location(value: str) -> str:
    """Refuse a repository location whose SSH user or host ssh could read as
    an option.

    Borg puts ``user@host`` on the ssh command line without a ``--`` before
    it, so a leading hyphen there (``ssh://-oProxyCommand=...@host/repo``)
    runs a command on the machine that runs Borg. Borg also expands
    ``{placeholders}`` before it reads the location, which can produce that
    hyphen or the ``ssh://`` itself, so none is accepted before the path.
    """
    text = (value or "").strip()
    address = text.removeprefix("ssh://").lstrip().split("/", 1)[0]
    if not text.startswith("ssh://"):
        # user@host:path, where what follows the first colon is the path.
        address = address.split(":", 1)[0]
    if text.startswith("-") or address.startswith("-") or "@-" in address:
        raise ValueError(
            "The repository location must not start its SSH user or host with a hyphen"
        )
    # ssh:{now://}host and ssh:/{now:/}host become ssh://host as well.
    if "{" in address or text.startswith(("ssh:{", "ssh:/{")):
        raise ValueError(
            "The repository location must not use a placeholder before its path"
        )
    return value
