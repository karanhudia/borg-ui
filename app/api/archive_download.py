import os
import tempfile
from typing import Awaitable, Callable

from fastapi import HTTPException, status

from app.core.borg_errors import repository_failure_status
from app.utils.fs import remove_tree_permission_aware
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask


def resolve_extracted_file_path(temp_dir: str, file_path: str) -> str:
    temp_dir_realpath = os.path.realpath(temp_dir)
    extracted_file_path = os.path.realpath(
        os.path.join(temp_dir_realpath, file_path.lstrip("/"))
    )
    if extracted_file_path != temp_dir_realpath and not extracted_file_path.startswith(
        temp_dir_realpath + os.sep
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"key": "backend.errors.archives.fileNotFoundAfterExtraction"},
        )
    return extracted_file_path


async def extract_file_download(
    file_path: str,
    extract: Callable[[str], Awaitable[dict]],
    temp_dir_factory: Callable[[], str] = tempfile.mkdtemp,
    path_exists: Callable[[str], bool] = os.path.exists,
    file_response_factory: Callable[..., FileResponse] = FileResponse,
) -> FileResponse:
    """Extract a file into a temp dir and return it as a download response."""
    temp_dir = temp_dir_factory()
    try:
        result = await extract(temp_dir)
        if not result.get("success"):
            raise HTTPException(
                status_code=repository_failure_status(result),
                detail={
                    "key": "backend.errors.archives.failedExtractFile",
                    "params": {"error": result.get("stderr", "Unknown error")},
                },
            )

        extracted_file_path = resolve_extracted_file_path(temp_dir, file_path)
        if not path_exists(extracted_file_path):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"key": "backend.errors.archives.fileNotFoundAfterExtraction"},
            )

        return file_response_factory(
            path=extracted_file_path,
            filename=os.path.basename(file_path),
            media_type="application/octet-stream",
            background=BackgroundTask(remove_tree_permission_aware, temp_dir),
        )
    except Exception:
        remove_tree_permission_aware(temp_dir)
        raise
