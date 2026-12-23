"""
Script Library Executor Service

Handles execution of scripts from the script library, including:
- Loading scripts for a repository
- Chaining multiple scripts in order
- Checking run_on conditions
- Recording executions in database
- Rendering script templates with parameters
- Passing backup context via environment variables
"""

import asyncio
from typing import List, Dict, Optional, Literal
from sqlalchemy.orm import Session, joinedload
from datetime import datetime
from pathlib import Path
import time
import os
import structlog
import json

from app.database.models import (
    Script,
    RepositoryScript,
    ScriptExecution,
    Repository,
    SSHConnection,
)


def _resolve_source_connection(
    db: Session, repository: Repository, backup_job_id: Optional[int]
) -> Optional[SSHConnection]:
    """
    Resolve the SSH connection for the host being backed up.

    Checks two places because the connection is stored differently by mode:
    - SSHFS pull mode:      repository.source_ssh_connection_id
    - Remote SSH push mode: the backup's source_ssh_connection_id

    Returns the SSHConnection or None if the backup is local.
    """
    conn_id = repository.source_ssh_connection_id

    # For remote SSH push mode the connection is on the job, not the repository
    if not conn_id and backup_job_id:
        job = resolve_backup_job(db, backup_job_id)
        if job:
            conn_id = job.source_ssh_connection_id

    if not conn_id:
        return None

    return db.query(SSHConnection).filter(SSHConnection.id == conn_id).first()


from app.services.operations.backup_facade import (
    backup_job_link_columns,
    resolve_backup_job,
)
from app.services.script_executor import execute_script
from app.utils.script_param_secrets import reveal_parameter_value
from app.services.template_service import get_system_variables, status_env_key
from app.utils.script_params import SYSTEM_VARIABLE_PREFIX
from app.config import settings

logger = structlog.get_logger()

HookType = Literal["pre-backup", "post-backup", "pre-restore", "post-restore"]
BackupResult = Literal["success", "failure", "warning"]
HOOK_TYPES = ("pre-backup", "post-backup", "pre-restore", "post-restore")
RESTORE_HOOK_TYPES = ("pre-restore", "post-restore")

# hook type -> (inline script column, timeout column) on Repository
_INLINE_HOOK_COLUMNS = {
    "pre-backup": ("pre_backup_script", "pre_hook_timeout"),
    "post-backup": ("post_backup_script", "post_hook_timeout"),
    "pre-restore": ("pre_restore_script", "pre_restore_hook_timeout"),
    "post-restore": ("post_restore_script", "post_restore_hook_timeout"),
}


def inline_hook_script(repository: Repository, hook_type: str) -> Optional[str]:
    return getattr(repository, _INLINE_HOOK_COLUMNS[hook_type][0], None)


def hook_timeout(repository: Repository, hook_type: str) -> int:
    """The repository's default timeout for `hook_type` hooks, in seconds."""
    return getattr(repository, _INLINE_HOOK_COLUMNS[hook_type][1], None) or 300


def _validate_script_env(env: Dict[str, str]) -> Dict[str, str]:
    """Fail fast if any script environment value is not a string."""
    for key, value in env.items():
        if not isinstance(value, str):
            raise TypeError(
                f"Invalid environment value for {key}: expected str, got {type(value).__name__}"
            )
    return env


def build_script_env(
    repository: Optional[Repository] = None,
    hook_type: Optional[HookType] = None,
    backup_result: Optional[BackupResult] = None,
    backup_job_id: Optional[int] = None,
    source_connection: Optional[SSHConnection] = None,
) -> Dict[str, str]:
    """
    Build environment variables for script execution.

    These variables are available to all pre/post backup scripts:
    - BORG_UI_BACKUP_STATUS: 'success', 'failure', or 'warning' (post-backup only)
    - BORG_UI_REPOSITORY_NAME: Name of the repository
    - BORG_UI_REPOSITORY_PATH: Path to the repository
    - BORG_UI_REPOSITORY_ID: Repository ID
    - BORG_UI_HOOK_TYPE: 'pre-backup' or 'post-backup'
    - BORG_UI_JOB_ID: Backup job ID (if available)
    - BORG_UI_SOURCE_HOST: Hostname/IP of the remote host being backed up (if SSH source)
    - BORG_UI_SOURCE_PORT: SSH port of the remote host (if SSH source)
    - BORG_UI_SOURCE_USERNAME: SSH username for the remote host (if SSH source)

    Args:
        repository: Repository model instance
        hook_type: 'pre-backup' or 'post-backup'
        backup_result: 'success', 'failure', or 'warning'
        backup_job_id: Backup job ID
        source_connection: SSHConnection for the remote source host (if any)

    Returns:
        Dict of environment variables
    """
    env = os.environ.copy()

    if hook_type:
        env["BORG_UI_HOOK_TYPE"] = hook_type

    if backup_result:
        env[status_env_key(hook_type)] = backup_result

    if repository:
        env["BORG_UI_REPOSITORY_ID"] = str(repository.id)
        env["BORG_UI_REPOSITORY_NAME"] = repository.name or ""
        env["BORG_UI_REPOSITORY_PATH"] = repository.path or ""

    if backup_job_id:
        env["BORG_UI_JOB_ID"] = str(backup_job_id)

    if source_connection:
        env["BORG_UI_SOURCE_HOST"] = source_connection.host or ""
        env["BORG_UI_SOURCE_PORT"] = str(source_connection.port or 22)
        env["BORG_UI_SOURCE_USERNAME"] = source_connection.username or ""

    return _validate_script_env(env)


class ScriptLibraryExecutor:
    """Manages script library execution for backup hooks"""

    def __init__(self, db: Session):
        self.db = db

    async def execute_hooks(
        self,
        repository_id: int,
        hook_type: HookType,
        backup_result: Optional[BackupResult] = None,
        backup_job_id: Optional[int] = None,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> Dict:
        """
        Execute all scripts for a repository hook

        Args:
            repository_id: Repository ID
            hook_type: 'pre-backup' or 'post-backup'
            backup_result: 'success', 'failure', 'warning' (required for post-backup)
            backup_job_id: backup operation id for execution tracking

        Returns:
            Dict with execution results:
            {
                'success': bool,
                'scripts_executed': int,
                'scripts_failed': int,
                'execution_logs': List[str],
                'executions': List[Dict],  # Execution records
                # set when a failing pre-backup script marked
                # skip_on_failure asks to skip the backup
                'should_skip': bool,
                'skip_script_name': str,
            }
        """
        logger.info(
            "Executing script library hooks",
            repository_id=repository_id,
            hook_type=hook_type,
            backup_result=backup_result,
        )

        # Get repository for environment variables
        repository = (
            self.db.query(Repository).filter(Repository.id == repository_id).first()
        )

        # Load scripts for this repository and hook type
        repo_scripts = (
            self.db.query(RepositoryScript)
            .filter(
                RepositoryScript.repository_id == repository_id,
                RepositoryScript.hook_type == hook_type,
                RepositoryScript.enabled == True,
                # agent scripts run on the agent, never here
                RepositoryScript.script_id.isnot(None),
            )
            .options(joinedload(RepositoryScript.script))
            .order_by(RepositoryScript.execution_order)
            .all()
        )

        if not repo_scripts:
            logger.debug(
                "No scripts configured for hook",
                repository_id=repository_id,
                hook_type=hook_type,
            )
            return {
                "success": True,
                "scripts_executed": 0,
                "scripts_failed": 0,
                "execution_logs": [],
                "executions": [],
            }

        # Filter scripts based on run_on condition (post-backup only)
        scripts_to_run = []
        if hook_type.startswith("post-") and backup_result:
            for rs in repo_scripts:
                # Use custom_run_on if set, otherwise use script's default
                run_on = rs.custom_run_on or rs.script.run_on

                should_run = self._should_run_script(run_on, backup_result)
                if should_run:
                    scripts_to_run.append(rs)
                else:
                    logger.debug(
                        "Skipping script due to run_on condition",
                        script_id=rs.script_id,
                        script_name=rs.script.name,
                        run_on=run_on,
                        backup_result=backup_result,
                    )
        else:
            # Pre-backup: run all enabled scripts
            scripts_to_run = repo_scripts

        logger.info(
            "Scripts to execute",
            total_configured=len(repo_scripts),
            will_execute=len(scripts_to_run),
            hook_type=hook_type,
        )

        # Execute scripts in order
        execution_logs = []
        executions = []
        scripts_failed = 0

        for rs in scripts_to_run:
            script = rs.script
            logger.info(
                "Executing script",
                script_id=script.id,
                script_name=script.name,
                execution_order=rs.execution_order,
            )

            # Execute script and record results
            result = await self._execute_script_and_record(
                repo_script=rs,
                repository=repository,
                backup_job_id=backup_job_id,
                hook_type=hook_type,
                backup_result=backup_result,
                extra_env=extra_env,
            )

            executions.append(result)
            execution_logs.extend(result["logs"])

            if not result["success"]:
                if hook_type == "pre-backup" and rs.skip_on_failure:
                    # A graceful stand-down: the backup is skipped and the
                    # scripts after this one do not run, as on an agent
                    # repository (#1427).
                    logger.info(
                        "Pre-backup script asks to skip the backup",
                        script_id=script.id,
                        script_name=script.name,
                        exit_code=result["exit_code"],
                    )
                    return {
                        "success": False,
                        "should_skip": True,
                        "skip_script_name": script.name,
                        "scripts_executed": len(executions),
                        "scripts_failed": scripts_failed,
                        "execution_logs": execution_logs,
                        "executions": executions,
                    }

                # Check if we should continue despite error
                continue_on_error = (
                    rs.continue_on_error if rs.continue_on_error is not None else True
                )

                if not continue_on_error:
                    scripts_failed += 1
                    logger.warning(
                        "Script execution failed",
                        script_id=script.id,
                        script_name=script.name,
                        exit_code=result["exit_code"],
                    )
                else:
                    logger.warning(
                        "Script execution failed but continuing (continue_on_error=True)",
                        script_id=script.id,
                        script_name=script.name,
                        exit_code=result["exit_code"],
                    )
                    # Add a log entry for clarity
                    execution_logs.append(
                        f"WARNING: Script '{script.name}' failed but 'Continue on Failure' is enabled. Backup will proceed."
                    )

        overall_success = scripts_failed == 0

        logger.info(
            "Hook execution completed",
            repository_id=repository_id,
            hook_type=hook_type,
            scripts_executed=len(scripts_to_run),
            scripts_failed=scripts_failed,
            overall_success=overall_success,
        )

        return {
            "success": overall_success,
            "scripts_executed": len(scripts_to_run),
            "scripts_failed": scripts_failed,
            "execution_logs": execution_logs,
            "executions": executions,
        }

    def _should_run_script(self, run_on: str, backup_result: BackupResult) -> bool:
        """Check if script should run based on run_on condition"""
        if run_on == "always":
            return True
        elif run_on == "success" and backup_result == "success":
            return True
        elif run_on == "failure" and backup_result == "failure":
            return True
        elif run_on == "warning" and backup_result == "warning":
            return True
        return False

    async def _execute_script_and_record(
        self,
        repo_script: RepositoryScript,
        repository: Repository,
        backup_job_id: Optional[int],
        hook_type: HookType,
        backup_result: Optional[BackupResult] = None,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> Dict:
        """Execute a single script and record execution in database"""
        script = repo_script.script
        start_time = time.time()

        # Create execution record (pending)
        execution = ScriptExecution(
            script_id=script.id,
            repository_id=repository.id,
            **backup_job_link_columns(self.db, backup_job_id),
            hook_type=hook_type,
            status="running",
            started_at=datetime.utcnow(),
            triggered_by="restore" if hook_type in RESTORE_HOOK_TYPES else "backup",
        )
        self.db.add(execution)
        self.db.commit()
        self.db.refresh(execution)

        try:
            # Read script content from file
            file_path = Path(settings.data_dir) / "scripts" / script.file_path
            if not file_path.exists():
                raise FileNotFoundError(f"Script file not found: {script.file_path}")

            script_content = file_path.read_text()

            # Prepare environment variables with parameters
            script_env = os.environ.copy()

            # Resolve source SSH connection so scripts can use BORG_UI_SOURCE_HOST etc.
            source_connection = _resolve_source_connection(
                self.db, repository, backup_job_id
            )

            # Add system variables
            system_vars = get_system_variables(
                repository_id=repository.id,
                repository_name=repository.name,
                repository_path=repository.path,
                backup_status=backup_result,
                hook_type=hook_type,
                job_id=backup_job_id,
                source_host=source_connection.host if source_connection else None,
                source_port=source_connection.port if source_connection else None,
                source_username=source_connection.username
                if source_connection
                else None,
            )
            logger.info(
                "Setting system variables in script environment",
                script_id=script.id,
                system_vars=system_vars,
            )
            script_env.update(system_vars)
            script_env.update(extra_env or {})

            # Add script parameters as environment variables
            if script.parameters:
                try:
                    # Parse parameter definitions
                    parameters = json.loads(script.parameters)

                    # Get parameter values (may be encrypted)
                    parameter_values = (
                        json.loads(repo_script.parameter_values)
                        if repo_script.parameter_values
                        else {}
                    )

                    # Decrypt password-type parameters and add to environment
                    for param_def in parameters:
                        param_name = param_def["name"]

                        # Skip system variables - they're already set above
                        if param_name.startswith(SYSTEM_VARIABLE_PREFIX):
                            logger.debug(
                                "Skipping system variable (already set)",
                                param_name=param_name,
                            )
                            continue

                        param_type = param_def.get("type", "text")
                        default_value = param_def.get("default", "")

                        # Get value from parameter_values or use default
                        value = (
                            parameter_values.get(param_name, default_value)
                            if parameter_values
                            else default_value
                        )

                        # Decrypt password-type parameters
                        if param_type == "password" and value:
                            try:
                                from app.core.security import decrypt_secret

                                value = decrypt_secret(value)
                                logger.debug(
                                    "Decrypted password parameter for env",
                                    param_name=param_name,
                                )
                            except Exception as e:
                                logger.error(
                                    "Failed to decrypt password parameter",
                                    param_name=param_name,
                                    error=str(e),
                                )
                                raise

                        # Add to environment (bash will handle ${VAR:-default} syntax)
                        script_env[param_name] = value or ""

                    logger.info(
                        "Prepared script environment with parameters",
                        script_id=script.id,
                        param_count=len(parameters),
                        password_params=[
                            p["name"] for p in parameters if p.get("type") == "password"
                        ],
                    )
                except Exception as e:
                    logger.error(
                        "Failed to prepare script parameters",
                        script_id=script.id,
                        error=str(e),
                    )
                    raise

            # Get timeout (custom or default)
            timeout = repo_script.custom_timeout or script.timeout

            # Execute script with parameters in environment
            logger.info(
                "Executing script file",
                script_id=script.id,
                file_path=str(file_path),
                timeout=timeout,
                backup_status=backup_result,
            )

            exec_result = await execute_script(
                script=script_content,
                timeout=float(timeout),
                env=script_env,  # Pass environment with parameters
                context=f"repo:{repository.id}:script:{script.id}",
            )

            execution_time = time.time() - start_time

            # Update execution record with results
            execution.status = "completed" if exec_result["success"] else "failed"
            execution.completed_at = datetime.utcnow()
            execution.execution_time = execution_time
            execution.exit_code = exec_result["exit_code"]
            execution.stdout = exec_result["stdout"]
            execution.stderr = exec_result["stderr"]

            if not exec_result["success"]:
                execution.error_message = (
                    f"Script exited with code {exec_result['exit_code']}"
                )

            self.db.commit()

            # Update script usage
            script.last_used_at = datetime.utcnow()
            self.db.commit()

            # Format logs
            logs = self._format_execution_logs(script, exec_result, execution_time)

            return {
                "success": exec_result["success"],
                "script_id": script.id,
                "script_name": script.name,
                "exit_code": exec_result["exit_code"],
                "execution_time": execution_time,
                "stdout": exec_result["stdout"],
                "stderr": exec_result["stderr"],
                "logs": logs,
                "execution_id": execution.id,
            }

        except asyncio.CancelledError:
            # the script was ended with the caller that waited for it
            execution.status = "failed"
            execution.completed_at = datetime.utcnow()
            execution.execution_time = time.time() - start_time
            execution.error_message = "Cancelled"
            try:
                self.db.commit()
            except Exception as e:
                # the cancellation is what the caller has to see
                self.db.rollback()
                logger.warning(
                    "Could not close the cancelled script execution",
                    script_id=script.id,
                    error=str(e),
                )
            raise

        except Exception as e:
            # Record execution failure
            execution.status = "failed"
            execution.completed_at = datetime.utcnow()
            execution.execution_time = time.time() - start_time
            execution.error_message = str(e)
            self.db.commit()

            logger.error(
                "Script execution exception", script_id=script.id, error=str(e)
            )

            logs = [
                "=" * 80,
                f"SCRIPT: {script.name}",
                "=" * 80,
                f"STATUS: FAILED (Exception)",
                f"ERROR: {str(e)}",
                "=" * 80,
                "",
            ]

            return {
                "success": False,
                "script_id": script.id,
                "script_name": script.name,
                "exit_code": None,
                "execution_time": time.time() - start_time,
                "stdout": "",
                "stderr": str(e),
                "logs": logs,
                "execution_id": execution.id,
            }

    def _format_execution_logs(
        self, script: Script, exec_result: Dict, execution_time: float
    ) -> List[str]:
        """Format execution logs for display"""
        status = "SUCCESS" if exec_result["success"] else "FAILED"

        logs = [
            "=" * 80,
            f"SCRIPT: {script.name}",
            "=" * 80,
            f"Exit Code: {exec_result['exit_code']}",
            f"Status: {status}",
            f"Execution Time: {execution_time:.2f}s",
            "",
            "STDOUT:",
            exec_result["stdout"] if exec_result["stdout"] else "(empty)",
            "",
            "STDERR:",
            exec_result["stderr"] if exec_result["stderr"] else "(empty)",
            "=" * 80,
            "",
        ]

        return logs

    async def execute_inline_script(
        self,
        script_content: str,
        script_type: str,
        timeout: int,
        repository: Repository,
        backup_job_id: Optional[int] = None,
        backup_result: Optional[BackupResult] = None,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> Dict:
        """
        Execute an inline script (backward compatibility)

        This is for repositories still using the old pre_backup_script/post_backup_script fields.
        Environment variables are passed to provide backup context.
        """
        logger.info(
            "Executing inline script (legacy)",
            repository_id=repository.id,
            script_type=script_type,
            backup_status=backup_result,
        )

        start_time = time.time()

        # Resolve source SSH connection so scripts can use BORG_UI_SOURCE_HOST etc.
        source_connection = _resolve_source_connection(
            self.db, repository, backup_job_id
        )

        # Build environment with backup context
        script_env = build_script_env(
            repository=repository,
            hook_type=script_type,
            backup_result=backup_result,
            backup_job_id=backup_job_id,
            source_connection=source_connection,
        )

        script_env.update(extra_env or {})

        # Inject per-repository inline script parameters as env vars
        script_parameters = {
            "pre-backup": repository.pre_backup_script_parameters,
            "post-backup": repository.post_backup_script_parameters,
        }.get(script_type)
        if script_parameters and isinstance(script_parameters, dict):
            for key, value in script_parameters.items():
                if value is not None:
                    # Password values are stored encrypted (older rows may
                    # still hold them as written).
                    script_env[key] = str(reveal_parameter_value(value))

        try:
            exec_result = await execute_script(
                script=script_content,
                timeout=float(timeout),
                env=script_env,
                context=f"repo:{repository.id}:inline:{script_type}",
            )

            execution_time = time.time() - start_time

            logs = [
                "=" * 80,
                f"INLINE {script_type.upper()} SCRIPT",
                "=" * 80,
                f"Exit Code: {exec_result['exit_code']}",
                f"Status: {'SUCCESS' if exec_result['success'] else 'FAILED'}",
                f"Execution Time: {execution_time:.2f}s",
                "",
                "STDOUT:",
                exec_result["stdout"] if exec_result["stdout"] else "(empty)",
                "",
                "STDERR:",
                exec_result["stderr"] if exec_result["stderr"] else "(empty)",
                "=" * 80,
                "",
            ]

            return {
                "success": exec_result["success"],
                "exit_code": exec_result["exit_code"],
                "execution_time": execution_time,
                "stdout": exec_result["stdout"],
                "stderr": exec_result["stderr"],
                "logs": logs,
            }

        except Exception as e:
            logger.error(
                "Inline script execution exception",
                repository_id=repository.id,
                error=str(e),
            )

            logs = [
                "=" * 80,
                f"INLINE {script_type.upper()} SCRIPT",
                "=" * 80,
                f"STATUS: FAILED (Exception)",
                f"ERROR: {str(e)}",
                "=" * 80,
                "",
            ]

            return {
                "success": False,
                "exit_code": None,
                "execution_time": time.time() - start_time,
                "stdout": "",
                "stderr": str(e),
                "logs": logs,
            }
