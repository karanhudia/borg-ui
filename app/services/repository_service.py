"""Legacy Borg 1 repository operation helpers.

This service owns Borg 1 repository probing, initialization, and key export so
shared API handlers can delegate through BorgRouter instead of building Borg 1
commands inline.
"""

import asyncio
from contextlib import nullcontext
from typing import Any, Dict, Optional

import structlog
from sqlalchemy.orm import object_session

from app.core.borg import borg
from app.database.database import SessionLocal
from app.database.models import SystemSettings
from app.config import settings
from app.services.process_cancel import communicate_or_kill
from app.utils.borg_arguments import validate_repository_location
from app.utils.borg_env import (
    repository_borg_env,
    setup_borg_env,
    ssh_key_borg_env,
    with_lock_wait,
)

logger = structlog.get_logger()


def _get_operation_timeouts() -> dict:
    timeouts = {
        "info_timeout": settings.borg_info_timeout,
        "init_timeout": settings.borg_init_timeout,
    }
    db = SessionLocal()
    try:
        system_settings = db.query(SystemSettings).first()
        if system_settings:
            if system_settings.info_timeout:
                timeouts["info_timeout"] = system_settings.info_timeout
            if system_settings.init_timeout:
                timeouts["init_timeout"] = system_settings.init_timeout
    finally:
        db.close()
    return timeouts


class RepositoryService:
    async def verify_repository(
        self,
        path: str,
        passphrase: Optional[str] = None,
        ssh_key_id: Optional[int] = None,
        remote_path: Optional[str] = None,
        bypass_lock: bool = False,
        timeout: Optional[int] = None,
    ) -> Dict[str, Any]:
        try:
            with ssh_key_borg_env(
                path=path,
                passphrase=passphrase,
                ssh_key_id=ssh_key_id,
            ) as env:
                cmd = [borg.borg_cmd, "info"]
                if remote_path:
                    cmd.extend(["--remote-path", remote_path])
                if bypass_lock:
                    cmd.append("--bypass-lock")
                cmd.extend([path, "--json"])

                result = await borg._execute_command(
                    cmd,
                    timeout=timeout or _get_operation_timeouts()["info_timeout"],
                    env=env,
                )
                if not result["success"]:
                    return {
                        "success": False,
                        "error": result.get("stderr")
                        or "Repository verification failed",
                        "return_code": result.get("return_code"),
                    }

                import json

                try:
                    return {"success": True, "info": json.loads(result["stdout"])}
                except json.JSONDecodeError as exc:
                    logger.error("Failed to parse borg info output", error=str(exc))
                    return {
                        "success": False,
                        "error": f"Failed to parse repository info: {exc}",
                    }
        except asyncio.TimeoutError:
            return {"success": False, "error": "Repository verification timed out"}
        except Exception as exc:
            logger.error("Failed to verify repository", path=path, error=str(exc))
            return {"success": False, "error": str(exc)}

    async def initialize_repository(
        self,
        path: str,
        encryption: str,
        passphrase: Optional[str] = None,
        ssh_key_id: Optional[int] = None,
        remote_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            test_process = await asyncio.create_subprocess_exec(
                borg.borg_cmd,
                "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await test_process.communicate()
            if test_process.returncode != 0:
                raise FileNotFoundError("borg command not found")
            logger.info("Borg version check passed", version=stdout.decode().strip())

            # A suggested path like ~/borg-backups/<name> may not exist yet.
            cmd = [
                borg.borg_cmd,
                "init",
                "--encryption",
                encryption,
                "--make-parent-dirs",
            ]
            if remote_path:
                cmd.extend(["--remote-path", remote_path])
            cmd.append(path)

            with ssh_key_borg_env(
                path=path,
                passphrase=passphrase,
                ssh_key_id=ssh_key_id,
            ) as env:
                process = await asyncio.create_subprocess_exec(
                    *with_lock_wait(cmd, env),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                    start_new_session=True,
                )
                stdout, stderr = await communicate_or_kill(
                    process, timeout=_get_operation_timeouts()["init_timeout"]
                )
                return {
                    "success": process.returncode == 0,
                    "return_code": process.returncode,
                    "stdout": stdout.decode() if stdout else "",
                    "stderr": stderr.decode() if stderr else "",
                }
        except (FileNotFoundError, OSError) as exc:
            logger.error("Borg not available", error=str(exc))
            return {
                "success": False,
                "error": f"Borg not available on this system: {exc}",
            }
        except asyncio.TimeoutError:
            return {"success": False, "error": "Repository initialization timed out"}
        except Exception as exc:
            logger.error("Failed to initialize repository", path=path, error=str(exc))
            return {"success": False, "error": str(exc)}

    async def export_keyfile(self, repository, output_path: str) -> Dict[str, Any]:
        validate_repository_location(repository.path)
        if repository.path.startswith("ssh://"):
            # `key export` opens the repository, so it needs the SSH key of the
            # repository's connection, as every other command on it does.
            borg_env = repository_borg_env(repository, object_session(repository))
        else:
            borg_env = nullcontext(setup_borg_env(passphrase=repository.passphrase))
        with borg_env as env:
            process = await asyncio.create_subprocess_exec(
                borg.borg_cmd,
                "key",
                "export",
                repository.path,
                output_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                start_new_session=True,
            )
            stdout, stderr = await communicate_or_kill(process, timeout=30)
        return {
            "success": process.returncode == 0,
            "return_code": process.returncode,
            "stdout": stdout.decode() if stdout else "",
            "stderr": stderr.decode() if stderr else "",
        }


repository_service = RepositoryService()
