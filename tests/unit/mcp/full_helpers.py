"""Helpers for the Full tool tests (the `full` fixture is in conftest.py)."""

# What a preview call may touch: reads, and the app's own preview routes.
PREVIEW_POSTS = (
    "/prune/preview",
    "/wipe-preview",
    "/api/restore/preview",
)


def code_of(result) -> str:
    assert result.outcome == "needs_confirmation", result.text
    return result.data["confirmation_code"]


def changed_nothing(api) -> bool:
    posts_ok = all(path.endswith(PREVIEW_POSTS) for path, _ in api.posts)
    return posts_ok and not api.deletes and not api.puts
