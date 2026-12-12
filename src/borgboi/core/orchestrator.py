"""Core Orchestrator for BorgBoi.

This module provides the main Orchestrator class that coordinates all
backup operations using dependency injection for testability.
"""

import shutil
import socket
import tempfile
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from platform import system

from pydantic import ValidationError as PydanticValidationError

from borgboi.clients.borg_client import BorgClient, ExtractedFileContent, create_borg_client
from borgboi.clients.borg_models import DiffResult, RepoArchive, RepoInfo
from borgboi.clients.s3_client import S3ClientInterface
from borgboi.config import Config, get_config
from borgboi.core.errors import RepositoryNotFoundError, StorageError, ValidationError
from borgboi.core.logging import get_logger
from borgboi.core.models import (
    BackupOptions,
    DiffOptions,
    RepoStorageQuotaUpdateRequest,
    RestoreOptions,
    RetentionPolicy,
)
from borgboi.core.output import BaseOutputHandler, DefaultOutputHandler, render_command_with_fallback
from borgboi.core.telemetry import get_tracer, set_span_attributes
from borgboi.core.validator import Validator
from borgboi.lib.passphrase import (
    delete_passphrase_file,
    generate_secure_passphrase,
    get_passphrase_file_path,
    migrate_repo_passphrase,
    resolve_passphrase,
    save_passphrase_to_file,
)
from borgboi.lib.utils import create_archive_name
from borgboi.models import BorgBoiRepo
from borgboi.storage.base import RepositoryStorage

logger = get_logger(__name__)
tracer = get_tracer(__name__)


class Orchestrator:
    """Main orchestrator for BorgBoi operations.

    Coordinates backup, restore, and maintenance operations using
    dependency-injected clients and storage backends.

    Example:
        >>> orchestrator = Orchestrator(storage=SQLiteStorage())
        >>> repo = orchestrator.create_repo("/path/to/repo", "/home/user", "my-backups")
        >>> orchestrator.backup(repo)
    """

    def __init__(
        self,
        *,
        storage: RepositoryStorage,
        config: Config | None = None,
        borg_client: BorgClient | None = None,
        s3_client: S3ClientInterface | None = None,
        output_handler: BaseOutputHandler | None = None,
    ) -> None:
        """Initialize Orchestrator with injected dependencies.

        Args:
            storage: Repository storage backend (required — supplied by the composition root)
            config: Configuration instance (default: get_config())
            borg_client: Borg backup client (default: auto-created)
            s3_client: S3 client for cloud sync (default: None — cloud features disabled)
            output_handler: Handler for output messages (default: DefaultOutputHandler).
                Handlers may optionally implement `render_command()` for richer
                streaming output; legacy handlers remain supported.
        """
        self.config = config or get_config()
        self.output = output_handler or DefaultOutputHandler()
        self.borg = borg_client or create_borg_client(config=self.config)
        self.storage = storage
        self.s3: S3ClientInterface | None = s3_client

    # Repository Workflows

    def create_repo(
        self,
        path: str,
        backup_target: str,
        name: str,
        passphrase: str | None = None,
        retention: RetentionPolicy | None = None,
    ) -> BorgBoiRepo:
        """Create a new Borg repository.

        Args:
            path: Path where the repository will be created
            backup_target: Path to the directory to back up
            name: Unique name for the repository
            passphrase: Optional passphrase (auto-generated if not provided)
            retention: Optional retention policy

        Returns:
            The created repository

        Raises:
            ValidationError: If parameters are invalid
            StorageError: If saving the repository fails
        """
        with tracer.start_as_current_span("orchestrator.create_repo") as span:
            set_span_attributes(
                span,
                {
                    "borgboi.repo.name": name,
                    "borgboi.repo.path": path,
                    "borgboi.repo.backup_target": backup_target,
                    "borgboi.mode.offline": self.config.offline,
                    "borgboi.storage.backend": type(self.storage).__name__,
                },
            )

            logger.info("Creating new Borg repository", repo_name=name, repo_path=path, backup_target=backup_target)
            resolved_passphrase = resolve_passphrase(
                repo_name=name,
                cli_passphrase=passphrase,
                allow_env_fallback=True,
                env_var_name="BORG_NEW_PASSPHRASE",
            )

            if resolved_passphrase is None:
                resolved_passphrase = generate_secure_passphrase()
                logger.info("Generated passphrase for repo", repo_name=name)
                self.output.on_log("warning", f"Generated passphrase for repo '{name}'")
                self.output.on_log("info", f"Passphrase: {resolved_passphrase}")
                self.output.on_log("warning", "SAVE THIS PASSPHRASE SECURELY!")

            passphrase_file_path = save_passphrase_to_file(name, resolved_passphrase)
            logger.info("Passphrase saved to file", repo_name=name, passphrase_file=str(passphrase_file_path))
            self.output.on_log("info", f"Passphrase saved to: {passphrase_file_path}")

            repo_path = Path(path)
            if repo_path.is_file():
                logger.error("Repository path is a file, not a directory", repo_path=str(repo_path))
                raise ValidationError(f"Path {repo_path} is a file, not a directory", field="path")
            if not repo_path.exists():
                repo_path.mkdir(parents=True)
                logger.debug("Created repository directory", repo_path=str(repo_path))

            config_free_space = not self._should_skip_additional_free_space(repo_path)
            if not config_free_space:
                logger.debug(
                    "Skipping additional_free_space config for tmp/private directory", repo_path=str(repo_path)
                )

            logger.debug("Initializing Borg repository", repo_path=str(repo_path), config_free_space=config_free_space)
            self.borg.init(
                repo_path.as_posix(),
                passphrase=resolved_passphrase,
                additional_free_space=self.config.borg.additional_free_space if config_free_space else None,
            )

            repo_info = self.borg.info(repo_path.as_posix(), passphrase=resolved_passphrase)
            repo = BorgBoiRepo(
                path=repo_path.as_posix(),
                backup_target=backup_target,
                name=name,
                hostname=socket.gethostname(),
                os_platform=system(),
                metadata=repo_info,
                passphrase=None,
                passphrase_file_path=passphrase_file_path.as_posix(),
                passphrase_migrated=True,
            )

            logger.debug("Saving repository to storage", repo_name=name)
            self.storage.save(repo)
            logger.info("Repository created successfully", repo_name=name, repo_path=repo.path)
            self.output.on_log("info", f"Created new Borg repo at {repo.path}")
            return repo

    def import_repo(
        self,
        path: str,
        backup_target: str,
        name: str,
        passphrase: str | None = None,
    ) -> BorgBoiRepo:
        """Import an existing Borg repository into BorgBoi.

        Args:
            path: Path to an existing Borg repository
            backup_target: Path to the directory this repository should back up
            name: Unique name for the repository
            passphrase: Optional passphrase override

        Returns:
            The imported repository

        Raises:
            ValidationError: If parameters are invalid or the repo cannot be accessed
            StorageError: If passphrase or repository metadata cannot be saved
        """
        with tracer.start_as_current_span("orchestrator.import_repo") as span:
            normalized_name = name.strip()
            set_span_attributes(
                span,
                {
                    "borgboi.repo.name": normalized_name,
                    "borgboi.repo.path": path,
                    "borgboi.repo.backup_target": backup_target,
                    "borgboi.mode.offline": self.config.offline,
                    "borgboi.storage.backend": type(self.storage).__name__,
                },
            )
            logger.info(
                "Importing existing Borg repository",
                repo_name=normalized_name,
                repo_path=path,
                backup_target=backup_target,
            )
            Validator.validate_repo_name(normalized_name)

            normalized_repo_path = self._normalize_existing_directory_path(path, field="path", label="Repository path")
            normalized_backup_target = self._normalize_existing_directory_path(
                backup_target,
                field="backup_target",
                label="Backup target path",
            )
            logger.debug("Validated paths", repo_path=normalized_repo_path, backup_target=normalized_backup_target)

            self._ensure_repo_name_available(normalized_name)
            self._ensure_repo_path_available(normalized_repo_path)
            logger.debug(
                "Validated repo name and path are available",
                repo_name=normalized_name,
                repo_path=normalized_repo_path,
            )

            resolved_passphrase = resolve_passphrase(
                repo_name=normalized_name,
                cli_passphrase=passphrase,
                allow_env_fallback=True,
            )

            try:
                repo_info = self.borg.info(normalized_repo_path, passphrase=resolved_passphrase)
                logger.debug("Retrieved repository info from Borg", repo_path=normalized_repo_path)
            except Exception as error:
                logger.exception(
                    "Failed to access Borg repository",
                    repo_path=normalized_repo_path,
                    error=str(error),
                )
                raise ValidationError(
                    f"Unable to access Borg repository at {normalized_repo_path}: {error}",
                    field="path",
                    value=normalized_repo_path,
                ) from error

            is_encrypted = repo_info is not None and repo_info.encryption.mode != "none"
            logger.debug("Repository encryption status", repo_path=normalized_repo_path, is_encrypted=is_encrypted)
            if is_encrypted:
                logger.debug("Verifying repokey accessibility", repo_path=normalized_repo_path)
                self._verify_repokey_accessible(normalized_repo_path, resolved_passphrase)

            passphrase_file_path: Path | None = None
            previous_passphrase: str | None = None
            if resolved_passphrase is not None and is_encrypted:
                try:
                    from borgboi.lib.passphrase import get_passphrase_file_path

                    existing_path = get_passphrase_file_path(normalized_name)
                    if existing_path.exists():
                        previous_passphrase = existing_path.read_text(encoding="utf-8")
                        logger.debug(
                            "Found existing passphrase file", repo_name=normalized_name, path=str(existing_path)
                        )
                    passphrase_file_path = save_passphrase_to_file(normalized_name, resolved_passphrase)
                    logger.info(
                        "Passphrase saved to file",
                        repo_name=normalized_name,
                        passphrase_file=str(passphrase_file_path),
                    )
                except OSError as error:
                    logger.exception(
                        "Failed to save passphrase for repository",
                        repo_name=normalized_name,
                        error=str(error),
                    )
                    raise StorageError(
                        f"Failed to save passphrase for repository {normalized_name}: {error}",
                        operation="save_passphrase",
                        cause=error,
                    ) from error
                self.output.on_log("info", f"Passphrase saved to: {passphrase_file_path}")

            repo = BorgBoiRepo(
                path=normalized_repo_path,
                backup_target=normalized_backup_target,
                name=normalized_name,
                hostname=socket.gethostname(),
                os_platform=system(),
                metadata=repo_info,
                passphrase=None,
                passphrase_file_path=passphrase_file_path.as_posix() if passphrase_file_path else None,
                passphrase_migrated=True,
            )

            try:
                logger.debug("Saving imported repository to storage", repo_name=normalized_name)
                self.storage.save(repo)
            except Exception as error:
                logger.exception(
                    "Failed to save imported repository",
                    repo_name=normalized_name,
                    error=str(error),
                )
                self._cleanup_import_passphrase_file(passphrase_file_path, normalized_name, previous_passphrase)
                if isinstance(error, StorageError):
                    raise
                raise StorageError(
                    f"Failed to save repository {normalized_name}: {error}",
                    operation="save",
                    cause=error,
                ) from error

            logger.info(
                "Repository imported successfully",
                repo_name=normalized_name,
                repo_path=repo.path,
                is_encrypted=is_encrypted,
            )
            self.output.on_log("info", f"Imported existing Borg repo at {repo.path}")
            return repo

    def delete_repo(
        self,
        name: str | None = None,
        path: str | None = None,
        dry_run: bool = False,
        delete_from_s3: bool = False,
        passphrase: str | None = None,
        delete_passphrase: bool = False,
    ) -> None:
        """Delete a repository.

        Args:
            name: Repository name
            path: Repository path
            dry_run: If True, only simulate deletion
            delete_from_s3: If True, also delete from S3
            passphrase: Optional passphrase override
            delete_passphrase: If True, also delete the repository's passphrase file.
                BorgBoi cannot tell whether another copy of the repository (an S3 copy
                or an rsync copy) still needs it, so it is kept unless requested.

        Raises:
            RepositoryNotFoundError: If repository not found
            ValidationError: If repository is not local
        """
        with tracer.start_as_current_span("orchestrator.delete_repo") as span:
            if delete_from_s3 and self.s3 is None:
                # Fail before touching anything. Deleting without S3 would leave the S3 copy
                # behind, possibly without its passphrase file. Checking before get_repo()
                # also skips get_repo()'s legacy passphrase migration, which writes files.
                logger.error("Cannot delete from S3 without an S3 client", repo_name=name, repo_path=path)
                raise ValidationError(
                    "Cannot delete from S3: S3 is not available (offline mode or no S3 client configured)",
                    field="delete_from_s3",
                )

            repo = self.get_repo(name=name, path=path)
            set_span_attributes(
                span,
                {
                    "borgboi.repo.name": repo.name,
                    "borgboi.repo.path": repo.path,
                    "borgboi.delete.dry_run": dry_run,
                    "borgboi.delete.from_s3": delete_from_s3,
                    "borgboi.delete.passphrase": delete_passphrase,
                },
            )
            logger.info(
                "Deleting repository",
                repo_name=repo.name,
                repo_path=repo.path,
                dry_run=dry_run,
                delete_from_s3=delete_from_s3,
                delete_passphrase=delete_passphrase,
            )

            if not self._is_local(repo):
                logger.error("Cannot delete remote repository", repo_name=repo.name, hostname=repo.hostname)
                raise ValidationError("Repository must be local to delete", field="repository")

            resolved_passphrase = self.resolve_passphrase(repo, passphrase)
            logger.debug("Executing Borg delete", repo_name=repo.name, repo_path=repo.path, dry_run=dry_run)
            for line in self.borg.delete(repo.path, dry_run=dry_run, passphrase=resolved_passphrase):
                self.output.on_stderr(line)

            if not dry_run:
                logger.debug("Deleting repository from storage", repo_name=repo.name)
                self.storage.delete_record(repo)
                self._delete_excludes_file(repo.name)
            else:
                logger.debug("Dry run mode: skipping storage deletion", repo_name=repo.name)

            if delete_from_s3:
                self.delete_from_s3(repo, dry_run=dry_run)

            if not dry_run:
                self._handle_passphrase_file(repo.name, delete=delete_passphrase)
                logger.info("Repository deleted successfully", repo_name=repo.name, repo_path=repo.path)
                self.output.on_log("info", f"Deleted repository {repo.name}")

    def get_repo(
        self,
        name: str | None = None,
        path: str | None = None,
        hostname: str | None = None,
    ) -> BorgBoiRepo:
        """Get a repository by name or path.

        Args:
            name: Repository name
            path: Repository path
            hostname: Optional hostname for path lookup

        Returns:
            The repository

        Raises:
            RepositoryNotFoundError: If not found
            ValueError: If neither name nor path provided
        """
        with tracer.start_as_current_span("orchestrator.get_repo") as span:
            set_span_attributes(
                span,
                {
                    "borgboi.repo.name": name,
                    "borgboi.repo.path": path,
                    "borgboi.repo.hostname": hostname,
                },
            )
            repo = self.storage.get_by_name_or_path(name=name, path=path, hostname=hostname)
            repo = self._auto_migrate_passphrase(repo)
            set_span_attributes(
                span,
                {
                    "borgboi.repo.name": repo.name,
                    "borgboi.repo.path": repo.path,
                },
            )

            return repo

    def list_repos(self) -> list[BorgBoiRepo]:
        """List all repositories.

        Returns:
            List of all repositories
        """
        with tracer.start_as_current_span("orchestrator.list_repos") as span:
            set_span_attributes(
                span,
                {
                    "borgboi.mode.offline": self.config.offline,
                    "borgboi.storage.backend": type(self.storage).__name__,
                },
            )
            repos = self.storage.list_all()
            span.set_attribute("borgboi.repo.count", len(repos))
            return repos

    def update_repo_storage_quota(
        self,
        quota: str,
        *,
        name: str | None = None,
        path: str | None = None,
        passphrase: str | None = None,
    ) -> str:
        """Update the configured storage quota for a repository.

        Args:
            quota: New storage quota (e.g., "200G", "1.5T")
            name: Repository name
            path: Repository path
            passphrase: Optional passphrase override

        Returns:
            Normalized quota string (e.g., "200G")

        Raises:
            ValidationError: If the repository is remote, disk capacity cannot be inspected,
                or the quota is invalid (wrong format, too small, or exceeds available capacity)
        """
        repo = self.get_repo(name=name, path=path)
        logger.info(
            "Updating repository storage quota",
            repo_name=repo.name,
            repo_path=repo.path,
            requested_quota=quota,
        )

        if not self._is_local(repo):
            logger.error("Cannot update quota for remote repository", repo_name=repo.name, hostname=repo.hostname)
            raise ValidationError("Repository must be local to update storage quota", field="repository")

        repo_path_obj = Path(repo.path)
        try:
            disk_usage = shutil.disk_usage(repo_path_obj)
        except OSError as error:
            raise ValidationError(
                f"Unable to inspect disk capacity for repository at {repo.path}",
                field="path",
                value=repo.path,
            ) from error

        repo_size_bytes = self._get_directory_size_bytes(repo_path_obj)
        reserved_free_space = self.borg.get_additional_free_space(repo.path)

        try:
            quota_request = RepoStorageQuotaUpdateRequest(
                quota=quota,
                repo_path=repo_path_obj,
                repo_size_bytes=repo_size_bytes,
                disk_free_bytes=disk_usage.free,
                reserved_free_space=reserved_free_space,
            )
        except PydanticValidationError as error:
            message = error.errors()[0]["msg"].removeprefix("Value error, ")
            raise ValidationError(message, field="quota", value=quota) from error

        resolved_passphrase = self.resolve_passphrase(repo, passphrase)
        self.borg.set_storage_quota(repo.path, quota_request.quota, passphrase=resolved_passphrase)
        logger.info(
            "Repository storage quota updated",
            repo_name=repo.name,
            repo_path=repo.path,
            storage_quota=quota_request.quota,
        )
        self.output.on_log("info", f"Updated storage quota for repo '{repo.name}' to {quota_request.quota}")
        return quota_request.quota

    def get_repo_storage_quota(
        self,
        repo: BorgBoiRepo | str,
        passphrase: str | None = None,
    ) -> str | None:
        """Get the configured storage quota for a repository.

        Args:
            repo: Repository or repository name
            passphrase: Optional passphrase override

        Returns:
            Configured storage quota (e.g., "200G", "1.5T") or None if not configured

        Raises:
            ValidationError: If the repository is remote
        """
        resolved_repo = self._resolve_repo(repo)
        logger.debug("Getting repository storage quota", repo_name=resolved_repo.name, repo_path=resolved_repo.path)

        if not self._is_local(resolved_repo):
            logger.error(
                "Cannot get quota for remote repository", repo_name=resolved_repo.name, hostname=resolved_repo.hostname
            )
            raise ValidationError("Repository must be local to get storage quota", field="repository")

        resolved_passphrase = self.resolve_passphrase(resolved_repo, passphrase)
        quota = self.borg.get_storage_quota(resolved_repo.path, passphrase=resolved_passphrase)
        logger.debug("Retrieved repository storage quota", repo_name=resolved_repo.name, quota=quota)
        return quota

    def update_repo_config(
        self,
        *,
        name: str | None = None,
        path: str | None = None,
        storage_quota: str | None = None,
        retention_policy: RetentionPolicy | None = None,
        clear_retention_policy: bool = False,
        passphrase: str | None = None,
    ) -> tuple[str | None, RetentionPolicy | None]:
        """Update repository configuration (quota and/or retention policy).

        This method updates either or both of the storage quota and retention
        policy for a repository. Quota updates are only allowed for local
        repositories. Retention policy updates are allowed for any repository.

        Args:
            name: Repository name
            path: Repository path
            storage_quota: New storage quota (e.g., "200G", "1.5T") - local only
            retention_policy: New retention policy - allowed for any repo
            clear_retention_policy: Clear any repo-specific retention override and inherit defaults
            passphrase: Optional passphrase override

        Returns:
            Tuple of (updated_quota, updated_retention_policy):
            - updated_quota: The new quota string if updated, None if not
            - updated_retention_policy: The repo-specific retention override after the update

        Raises:
            ValidationError: If the quota or retention is invalid
        """
        repo = self.get_repo(name=name, path=path)

        logger.info(
            "Updating repository configuration",
            repo_name=repo.name,
            has_quota_update=storage_quota is not None,
            has_retention_update=retention_policy is not None or clear_retention_policy,
        )

        if retention_policy is not None and clear_retention_policy:
            raise ValidationError(
                "Cannot set and clear repository retention policy in the same request",
                field="retention_policy",
            )

        if retention_policy is not None:
            Validator.validate_retention_policy(retention_policy)
            repo.retention_policy = retention_policy
            logger.info(
                "Repository retention policy updated",
                repo_name=repo.name,
                keep_daily=retention_policy.keep_daily,
                keep_weekly=retention_policy.keep_weekly,
                keep_monthly=retention_policy.keep_monthly,
                keep_yearly=retention_policy.keep_yearly,
            )
            self.output.on_log(
                "info",
                f"Updated retention policy for repo '{repo.name}' to "
                f"D{retention_policy.keep_daily}/W{retention_policy.keep_weekly}/"
                f"M{retention_policy.keep_monthly}/Y{retention_policy.keep_yearly}",
            )
        elif clear_retention_policy:
            repo.retention_policy = None
            logger.info("Repository retention policy cleared", repo_name=repo.name)
            self.output.on_log("info", f"Cleared retention policy override for repo '{repo.name}'")

        updated_quota: str | None = None
        if storage_quota is not None:
            if storage_quota == "":
                if not self._is_local(repo):
                    logger.error(
                        "Cannot clear quota for remote repository", repo_name=repo.name, hostname=repo.hostname
                    )
                    raise ValidationError("Repository must be local to update storage quota", field="repository")

                resolved_passphrase = self.resolve_passphrase(repo, passphrase)
                self.borg.set_storage_quota(repo.path, "0", passphrase=resolved_passphrase)
                logger.info("Repository storage quota cleared", repo_name=repo.name, repo_path=repo.path)
                self.output.on_log("info", f"Cleared storage quota override for repo '{repo.name}'")
                updated_quota = None
            else:
                updated_quota = self.update_repo_storage_quota(
                    storage_quota,
                    name=repo.name,
                    passphrase=passphrase,
                )

        if retention_policy is not None or clear_retention_policy:
            self.storage.save(repo)

        return updated_quota, repo.retention_policy

    # Backup Workflows

    def backup(
        self,
        repo: BorgBoiRepo | str,
        options: BackupOptions | None = None,
        passphrase: str | None = None,
    ) -> str:
        """Create a backup of the repository's target directory.

        Args:
            repo: Repository or repository name
            options: Backup options
            passphrase: Optional passphrase override

        Returns:
            Name of the created archive
        """
        with tracer.start_as_current_span("orchestrator.backup") as span:
            resolved_repo = self._resolve_repo(repo)
            resolved_passphrase = self.resolve_passphrase(resolved_repo, passphrase)

            excludes_path = self._resolve_excludes_path_for_backup(resolved_repo.name)
            logger.debug(
                "Resolved excludes path for backup",
                repo_name=resolved_repo.name,
                excludes_path=str(excludes_path),
            )
            archive_name = create_archive_name()
            set_span_attributes(
                span,
                {
                    "borgboi.repo.name": resolved_repo.name,
                    "borgboi.repo.path": resolved_repo.path,
                    "borgboi.repo.backup_target": resolved_repo.backup_target,
                    "borgboi.archive.name": archive_name,
                },
            )
            logger.info(
                "Creating backup archive",
                repo_name=resolved_repo.name,
                archive_name=archive_name,
                backup_target=resolved_repo.backup_target,
            )

            log_stream = self.borg.create(
                resolved_repo.path,
                resolved_repo.backup_target,
                archive_name=archive_name,
                options=options,
                exclude_file=excludes_path.as_posix(),
                passphrase=resolved_passphrase,
            )
            render_command_with_fallback(
                self.output, "Creating new archive", "Archive created successfully", log_stream
            )

            logger.info("Backup archive created successfully", repo_name=resolved_repo.name, archive_name=archive_name)
            self.output.on_log(
                "info", "Archive created successfully", archive_name=archive_name, repo=resolved_repo.name
            )
            return archive_name

    def daily_backup(
        self,
        repo: BorgBoiRepo | str,
        passphrase: str | None = None,
        sync_to_s3: bool = True,
    ) -> None:
        """Perform a daily backup with prune and compact.

        Args:
            repo: Repository or repository name
            passphrase: Optional passphrase override
            sync_to_s3: Whether to sync to S3 after backup
        """
        with tracer.start_as_current_span("orchestrator.daily_backup") as span:
            resolved_repo = self._resolve_repo(repo)
            resolved_passphrase = self.resolve_passphrase(resolved_repo, passphrase)
            set_span_attributes(
                span,
                {
                    "borgboi.repo.name": resolved_repo.name,
                    "borgboi.repo.path": resolved_repo.path,
                    "borgboi.sync.to_s3": sync_to_s3 and not self.config.offline and self.s3 is not None,
                },
            )
            logger.info(
                "Starting daily backup workflow",
                repo_name=resolved_repo.name,
                repo_path=resolved_repo.path,
                sync_to_s3=sync_to_s3 and not self.config.offline and self.s3 is not None,
            )

            self.output.on_log("info", "Creating new archive...")
            logger.debug("Creating archive for daily backup", repo_name=resolved_repo.name)
            self.backup(resolved_repo, passphrase=resolved_passphrase)

            self.output.on_log("info", "Pruning old backups...")
            logger.debug("Pruning old archives", repo_name=resolved_repo.name)
            self.prune(resolved_repo, passphrase=resolved_passphrase)

            self.output.on_log("info", "Compacting repository...")
            logger.debug("Compacting repository", repo_name=resolved_repo.name)
            self.compact(resolved_repo, passphrase=resolved_passphrase)

            if sync_to_s3 and not self.config.offline and self.s3:
                self.output.on_log("info", "Syncing to S3...")
                logger.debug("Syncing repository to S3", repo_name=resolved_repo.name)
                self.sync_to_s3(resolved_repo)
            elif sync_to_s3:
                logger.warning(
                    "S3 sync requested but not available",
                    offline=self.config.offline,
                    s3_configured=self.s3 is not None,
                )

            logger.debug("Refreshing repository metadata after daily backup", repo_name=resolved_repo.name)
            repo_info = self.borg.info(resolved_repo.path, passphrase=resolved_passphrase)
            resolved_repo.metadata = repo_info
            self.storage.save(resolved_repo)

            logger.info("Daily backup completed successfully", repo_name=resolved_repo.name)
            self.output.on_log("info", "Daily backup completed successfully")

    def restore_archive(
        self,
        repo: BorgBoiRepo | str,
        archive_name: str,
        options: RestoreOptions | None = None,
        passphrase: str | None = None,
    ) -> None:
        """Restore an archive.

        Args:
            repo: Repository or repository name
            archive_name: Name of the archive to restore
            options: Restore options
            passphrase: Optional passphrase override
        """
        resolved_repo = self._resolve_repo(repo)
        resolved_passphrase = self.resolve_passphrase(resolved_repo, passphrase)
        logger.info(
            "Restoring archive",
            repo_name=resolved_repo.name,
            archive_name=archive_name,
            repo_path=resolved_repo.path,
        )

        for line in self.borg.extract(
            resolved_repo.path,
            archive_name,
            options=options,
            passphrase=resolved_passphrase,
        ):
            self.output.on_stderr(line)

        logger.info("Archive restored successfully", repo_name=resolved_repo.name, archive_name=archive_name)
        self.output.on_log("info", f"Archive {archive_name} restored successfully")

    def delete_archive(
        self,
        repo: BorgBoiRepo | str,
        archive_name: str,
        dry_run: bool = False,
        passphrase: str | None = None,
    ) -> None:
        """Delete an archive from a repository.

        Args:
            repo: Repository or repository name
            archive_name: Name of the archive to delete
            dry_run: If True, only simulate deletion
            passphrase: Optional passphrase override
        """
        resolved_repo = self._resolve_repo(repo)
        logger.info(
            "Deleting archive",
            repo_name=resolved_repo.name,
            archive_name=archive_name,
            dry_run=dry_run,
        )

        if not self._is_local(resolved_repo):
            logger.error("Cannot delete archive from remote repository", repo_name=resolved_repo.name)
            raise ValidationError("Repository must be local to delete archives", field="repository")

        resolved_passphrase = self.resolve_passphrase(resolved_repo, passphrase)

        logger.debug(
            "Executing Borg delete for archive",
            repo_name=resolved_repo.name,
            archive_name=archive_name,
            dry_run=dry_run,
        )
        for line in self.borg.delete(
            resolved_repo.path,
            archive_name=archive_name,
            dry_run=dry_run,
            passphrase=resolved_passphrase,
        ):
            self.output.on_stderr(line)

        if not dry_run:
            logger.debug("Compacting repository after archive deletion", repo_name=resolved_repo.name)
            self.compact(resolved_repo, passphrase=resolved_passphrase)

            logger.debug("Refreshing repository metadata after archive deletion", repo_name=resolved_repo.name)
            repo_info = self.borg.info(resolved_repo.path, passphrase=resolved_passphrase)
            resolved_repo.metadata = repo_info
            self.storage.save(resolved_repo)
            logger.info(
                "Archive deleted and repository metadata refreshed",
                repo_name=resolved_repo.name,
                archive_name=archive_name,
            )
        else:
            logger.debug(
                "Dry run mode: skipping compact and metadata refresh",
                repo_name=resolved_repo.name,
                archive_name=archive_name,
            )

        self.output.on_log("info", f"Archive {archive_name} deleted successfully")

    # Maintenance Workflows

    def prune(
        self,
        repo: BorgBoiRepo | str,
        retention: RetentionPolicy | None = None,
        passphrase: str | None = None,
    ) -> None:
        """Prune old archives according to retention policy.

        Args:
            repo: Repository or repository name
            retention: Retention policy (defaults to config)
            passphrase: Optional passphrase override
        """
        resolved_repo = self._resolve_repo(repo)
        resolved_passphrase = self.resolve_passphrase(resolved_repo, passphrase)
        logger.info("Pruning repository", repo_name=resolved_repo.name, repo_path=resolved_repo.path)

        for line in self.borg.prune(
            resolved_repo.path,
            retention=retention,
            passphrase=resolved_passphrase,
        ):
            self.output.on_stderr(line)

        logger.info("Pruning completed", repo_name=resolved_repo.name)
        self.output.on_log("info", "Pruning completed")

    def compact(
        self,
        repo: BorgBoiRepo | str,
        passphrase: str | None = None,
    ) -> None:
        """Compact a repository to reclaim space.

        Args:
            repo: Repository or repository name
            passphrase: Optional passphrase override
        """
        resolved_repo = self._resolve_repo(repo)
        resolved_passphrase = self.resolve_passphrase(resolved_repo, passphrase)
        logger.info("Compacting repository", repo_name=resolved_repo.name, repo_path=resolved_repo.path)

        for line in self.borg.compact(
            resolved_repo.path,
            passphrase=resolved_passphrase,
        ):
            self.output.on_stderr(line)

        logger.info("Compacting completed", repo_name=resolved_repo.name)
        self.output.on_log("info", "Compacting completed")

    def sync_to_s3(self, repo: BorgBoiRepo | str) -> None:
        """Sync a repository to S3.

        Args:
            repo: Repository or repository name
        """
        from borgboi.lib.colors import COLOR_HEX

        resolved_repo = self._resolve_repo(repo)

        if self.s3 is None:
            logger.warning("S3 client not configured, cannot sync to S3", repo_name=resolved_repo.name)
            self.output.on_log("warning", "S3 client not configured")
            return

        logger.info("Syncing repository to S3", repo_name=resolved_repo.name, repo_path=resolved_repo.safe_path)
        log_stream = self.s3.sync_to_bucket(resolved_repo.safe_path, resolved_repo.name)
        render_command_with_fallback(
            self.output,
            "Syncing repo with S3 bucket",
            "S3 sync completed successfully",
            log_stream,
            spinner="arrow",
            ruler_color=COLOR_HEX.green,
        )
        logger.info("S3 sync completed successfully", repo_name=resolved_repo.name)
        self.output.on_log("info", "S3 sync completed successfully", repo=resolved_repo.name)

    def delete_from_s3(
        self,
        repo: BorgBoiRepo | str,
        dry_run: bool = False,
    ) -> None:
        """Delete a repository from S3.

        Args:
            repo: Repository or repository name
            dry_run: If True, only simulate deletion
        """
        from borgboi.lib.colors import COLOR_HEX

        resolved_repo = self._resolve_repo(repo)

        if self.s3 is None:
            logger.warning("S3 client not configured, cannot delete from S3", repo_name=resolved_repo.name)
            self.output.on_log("warning", "S3 client not configured")
            return

        logger.info(
            "Deleting repository from S3",
            repo_name=resolved_repo.name,
            dry_run=dry_run,
        )
        status = "Performing dry run of S3 delete..." if dry_run else "Deleting repo from S3..."
        success_msg = "S3 delete dry run completed successfully" if dry_run else "S3 delete completed successfully"
        log_stream = self.s3.delete_from_bucket(resolved_repo.name, dry_run=dry_run)
        render_command_with_fallback(
            self.output,
            status,
            success_msg,
            log_stream,
            spinner="arrow",
            ruler_color=COLOR_HEX.red,
        )
        logger.info("S3 delete completed", repo_name=resolved_repo.name, dry_run=dry_run)
        self.output.on_log("info", success_msg, repo=resolved_repo.name)

    def restore_from_s3(
        self,
        repo: BorgBoiRepo | str,
        dry_run: bool = False,
        force: bool = False,
    ) -> None:
        """Restore a repository from S3.

        Args:
            repo: Repository or repository name
            dry_run: If True, only simulate restoration
            force: If True, restore even if the repository exists locally

        Raises:
            ValidationError: If repository exists locally and force is not set
        """
        resolved_repo = self._resolve_repo(repo)

        is_local = self._is_local(resolved_repo)
        logger.info(
            "Restoring repository from S3",
            repo_name=resolved_repo.name,
            repo_path=resolved_repo.safe_path,
            is_local=is_local,
            dry_run=dry_run,
            force=force,
        )

        if not force and is_local:
            logger.error(
                "Repository already exists locally, restore aborted",
                repo_name=resolved_repo.name,
                repo_path=resolved_repo.path,
            )
            raise ValidationError("Repository already exists locally", field="repository")

        if self.s3 is None:
            logger.warning("S3 client not configured, cannot restore from S3", repo_name=resolved_repo.name)
            self.output.on_log("warning", "S3 client not configured")
            return

        status = "Performing dry run of S3 restore..." if dry_run else "Restoring repo from S3..."
        log_stream = self.s3.sync_from_bucket(resolved_repo.safe_path, resolved_repo.name, dry_run=dry_run)
        render_command_with_fallback(self.output, status, "S3 restore completed successfully", log_stream)
        logger.info("S3 restore completed successfully", repo_name=resolved_repo.name, dry_run=dry_run)

    # Archive Operations

    def list_archives(
        self,
        repo: BorgBoiRepo | str,
        passphrase: str | None = None,
    ) -> list[RepoArchive]:
        """List archives in a repository.

        Args:
            repo: Repository or repository name
            passphrase: Optional passphrase override

        Returns:
            List of archives
        """
        resolved_repo = self._resolve_repo(repo)
        resolved_passphrase = self.resolve_passphrase(resolved_repo, passphrase)

        return self.borg.list_archives(resolved_repo.path, passphrase=resolved_passphrase)

    def get_repo_info(
        self,
        repo: BorgBoiRepo | str,
        passphrase: str | None = None,
    ) -> RepoInfo:
        """Get detailed repository information.

        Args:
            repo: Repository or repository name
            passphrase: Optional passphrase override

        Returns:
            RepoInfo from Borg
        """
        with tracer.start_as_current_span("orchestrator.get_repo_info") as span:
            resolved_repo = self._resolve_repo(repo)
            resolved_passphrase = self.resolve_passphrase(resolved_repo, passphrase)
            set_span_attributes(
                span,
                {
                    "borgboi.repo.name": resolved_repo.name,
                    "borgboi.repo.path": resolved_repo.path,
                },
            )
            return self.borg.info(resolved_repo.path, passphrase=resolved_passphrase)

    def get_two_most_recent_archives(
        self,
        repo: BorgBoiRepo | str,
        passphrase: str | None = None,
    ) -> tuple[RepoArchive, RepoArchive]:
        """Return the two most recent archives as older/newer."""
        resolved_repo = self._resolve_repo(repo)
        if not self._is_local(resolved_repo):
            logger.error("Cannot diff archives from remote repository", repo_name=resolved_repo.name)
            raise ValidationError("Repository must be local to compare archives", field="repository")

        archives = self.list_archives(resolved_repo, passphrase=passphrase)
        if len(archives) < 2:
            raise ValidationError("Repository must contain at least two archives to compare", field="archives")

        by_time = sorted(archives, key=self._archive_sort_key)
        return by_time[-2], by_time[-1]

    def diff_archives(
        self,
        repo: BorgBoiRepo | str,
        archive1: str,
        archive2: str,
        options: DiffOptions | None = None,
        passphrase: str | None = None,
        *,
        validated: bool = False,
    ) -> DiffResult:
        """Compare two archives in a local repository."""
        resolved_repo = self._resolve_repo(repo)
        logger.info(
            "Diffing repository archives",
            repo_name=resolved_repo.name,
            repo_path=resolved_repo.path,
            archive1=archive1,
            archive2=archive2,
        )

        if not self._is_local(resolved_repo):
            logger.error("Cannot diff archives from remote repository", repo_name=resolved_repo.name)
            raise ValidationError("Repository must be local to compare archives", field="repository")
        if archive1 == archive2:
            raise ValidationError("Select two different archives to compare", field="archive2", value=archive2)

        if not validated:
            available_archives = {archive.name for archive in self.list_archives(resolved_repo, passphrase=passphrase)}
            if archive1 not in available_archives:
                raise ValidationError(f"Archive not found: {archive1}", field="archive1", value=archive1)
            if archive2 not in available_archives:
                raise ValidationError(f"Archive not found: {archive2}", field="archive2", value=archive2)

        resolved_passphrase = self.resolve_passphrase(resolved_repo, passphrase)
        return self.borg.diff_archives(
            resolved_repo.path,
            archive1,
            archive2,
            options=options,
            passphrase=resolved_passphrase,
        )

    def extract_archived_file(
        self,
        repo: BorgBoiRepo | str,
        archive_name: str,
        file_path: str,
        passphrase: str | None = None,
    ) -> bytes:
        """Extract a single archived file to memory for inspection (e.g. content diff).

        Callers must cap file size and detect binary content before rendering.
        """
        resolved_repo = self._resolve_repo(repo)
        if not self._is_local(resolved_repo):
            logger.error("Cannot extract archived file from remote repository", repo_name=resolved_repo.name)
            raise ValidationError("Repository must be local to extract archived files", field="repository")

        resolved_passphrase = self.resolve_passphrase(resolved_repo, passphrase)
        return self.borg.extract_file_to_stdout(
            resolved_repo.path,
            archive_name,
            file_path,
            passphrase=resolved_passphrase,
        )

    def extract_archived_file_capped(
        self,
        repo: BorgBoiRepo | str,
        archive_name: str,
        file_path: str,
        *,
        max_bytes: int,
        passphrase: str | None = None,
    ) -> ExtractedFileContent:
        """Extract a single archived file up to a byte cap for preview-style reads."""
        resolved_repo = self._resolve_repo(repo)
        if not self._is_local(resolved_repo):
            logger.error("Cannot extract archived file from remote repository", repo_name=resolved_repo.name)
            raise ValidationError("Repository must be local to extract archived files", field="repository")

        resolved_passphrase = self.resolve_passphrase(resolved_repo, passphrase)
        return self.borg.extract_file_to_stdout_capped(
            resolved_repo.path,
            archive_name,
            file_path,
            max_bytes=max_bytes,
            passphrase=resolved_passphrase,
        )

    # Exclusions Management

    def create_exclusions(
        self,
        repo: BorgBoiRepo | str,
        source_file: str,
    ) -> Path:
        """Create exclusions file for a repository.

        Args:
            repo: Repository or repository name
            source_file: Path to source file with exclusion patterns

        Returns:
            Path to the created exclusions file
        """
        resolved_repo = self._resolve_repo(repo)
        excludes_path = self._get_excludes_path(resolved_repo.name)

        if excludes_path.exists():
            logger.info(
                "Exclusion list already created", repo_name=resolved_repo.name, excludes_path=str(excludes_path)
            )
            raise ValidationError("Exclude list already created", field="excludes")

        excludes_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(source_file, excludes_path.as_posix())

        if not excludes_path.exists():
            logger.error("Failed to create exclusion list", repo_name=resolved_repo.name, source_file=source_file)
            raise StorageError("Excludes list not created", operation="create_exclusions")

        logger.info(
            "Exclusion list created",
            repo_name=resolved_repo.name,
            excludes_path=str(excludes_path),
            source_file=source_file,
        )
        self.output.on_log("info", f"Exclude list created at {excludes_path}")
        return excludes_path

    def get_exclusions(self, repo: BorgBoiRepo | str) -> list[str]:
        """Get exclusion patterns for a repository.

        Args:
            repo: Repository or repository name

        Returns:
            List of exclusion patterns
        """
        resolved_repo = self._resolve_repo(repo)
        excludes_path = self._resolve_excludes_path_for_read(resolved_repo.name)

        if excludes_path is None:
            logger.debug("No exclusions file found for repository", repo_name=resolved_repo.name)
            return []

        logger.debug("Reading exclusions from file", repo_name=resolved_repo.name, excludes_path=str(excludes_path))
        content = excludes_path.read_text()
        patterns = [line.strip() for line in content.splitlines() if line.strip()]
        logger.debug("Retrieved exclusion patterns", repo_name=resolved_repo.name, count=len(patterns))
        return patterns

    def add_exclusion(self, repo: BorgBoiRepo | str, pattern: str) -> None:
        """Add an exclusion pattern.

        Args:
            repo: Repository or repository name
            pattern: Exclusion pattern to add
        """
        resolved_repo = self._resolve_repo(repo)
        excludes_path = self._get_excludes_path(resolved_repo.name)

        if not excludes_path.exists():
            logger.info("Cannot add exclusion, list not created", repo_name=resolved_repo.name)
            raise ValidationError("Exclude list not created", field="excludes")

        logger.debug("Adding exclusion pattern", repo_name=resolved_repo.name, pattern=pattern)
        with excludes_path.open("a") as f:
            f.write(pattern + "\n")

        logger.info("Added exclusion pattern", repo_name=resolved_repo.name, pattern=pattern)
        self.output.on_log("info", f"Added exclusion pattern: {pattern}")

    def remove_exclusion(self, repo: BorgBoiRepo | str, line_number: int) -> None:
        """Remove an exclusion pattern by line number.

        Args:
            repo: Repository or repository name
            line_number: 1-based line number to remove
        """
        resolved_repo = self._resolve_repo(repo)
        excludes_path = self._get_excludes_path(resolved_repo.name)

        if not excludes_path.exists():
            logger.info("Cannot remove exclusion, list not created", repo_name=resolved_repo.name)
            raise ValidationError("Exclude list not created", field="excludes")

        with excludes_path.open("r") as f:
            lines = f.readlines()

        if line_number < 1 or line_number > len(lines):
            logger.error(
                "Invalid line number for exclusion removal",
                repo_name=resolved_repo.name,
                line_number=line_number,
                total_lines=len(lines),
            )
            raise ValidationError(f"Invalid line number: {line_number}", field="line_number")

        removed_pattern = lines[line_number - 1].strip()
        lines.pop(line_number - 1)

        with excludes_path.open("w") as f:
            f.writelines(lines)

        logger.info(
            "Removed exclusion pattern",
            repo_name=resolved_repo.name,
            line_number=line_number,
            pattern=removed_pattern,
        )
        self.output.on_log("info", f"Removed exclusion at line {line_number}")

    # Passphrase Operations

    def resolve_passphrase(
        self,
        repo: BorgBoiRepo,
        cli_passphrase: str | None = None,
    ) -> str | None:
        """Resolve the passphrase for a repository.

        Args:
            repo: Repository
            cli_passphrase: Optional CLI-provided passphrase

        Returns:
            Resolved passphrase or None
        """
        return resolve_passphrase(
            repo_name=repo.name,
            cli_passphrase=cli_passphrase,
            db_passphrase=repo.passphrase,
            allow_env_fallback=True,
        )

    # Internal Helpers

    def _resolve_repo(self, repo: BorgBoiRepo | str) -> BorgBoiRepo:
        """Resolve a repository reference to a BorgBoiRepo object.

        Args:
            repo: Repository object or name string

        Returns:
            BorgBoiRepo instance
        """
        if isinstance(repo, str):
            return self.get_repo(name=repo)
        return repo

    def _normalize_existing_directory_path(self, path: str, *, field: str, label: str) -> str:
        """Normalize an existing directory path for safe comparisons and storage."""
        normalized_path = path.strip()
        if not normalized_path:
            raise ValidationError(f"{label} cannot be empty", field=field)

        path_obj = Path(normalized_path).expanduser()
        if not path_obj.exists():
            raise ValidationError(f"{label} does not exist: {normalized_path}", field=field, value=normalized_path)
        if not path_obj.is_dir():
            raise ValidationError(f"{label} is not a directory: {normalized_path}", field=field, value=normalized_path)

        try:
            return path_obj.resolve(strict=True).as_posix()
        except OSError as error:
            raise ValidationError(
                f"Unable to resolve {label.lower()}: {normalized_path}", field=field, value=normalized_path
            ) from error

    def _should_skip_additional_free_space(self, repo_path: Path) -> bool:
        """Return whether additional free space should be skipped for this repository path."""
        return "/private/var/" in str(repo_path) or "tmp" in repo_path.parts

    def _get_directory_size_bytes(self, directory: Path) -> int:
        """Return the total size in bytes for all files under a directory."""
        try:
            return sum(file_path.stat().st_size for file_path in self._iter_directory_files(directory))
        except OSError as error:
            raise ValidationError(
                f"Unable to inspect repository size at {directory}",
                field="path",
                value=directory.as_posix(),
            ) from error

    def _iter_directory_files(self, directory: Path) -> Iterator[Path]:
        """Yield each file under a directory recursively."""
        for child in directory.iterdir():
            if child.is_symlink():
                continue
            if child.is_dir():
                yield from self._iter_directory_files(child)
                continue
            if child.is_file():
                yield child

    def _ensure_repo_name_available(self, name: str) -> None:
        """Ensure a repository name is not already registered."""
        if self.storage.exists(name):
            raise ValidationError(f"Repository name '{name}' is already registered", field="name", value=name)

    def _ensure_repo_path_available(self, path: str) -> None:
        """Ensure a repository path is not already registered on this host."""
        try:
            self.storage.get_by_path(path, hostname=socket.gethostname())
        except RepositoryNotFoundError:
            return

        raise ValidationError(f"Repository path is already registered: {path}", field="path", value=path)

    def _verify_repokey_accessible(self, repo_path: str, passphrase: str | None) -> None:
        """Verify that the repository encryption key can be exported.

        Raises:
            ValidationError: If the key cannot be exported
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "key-verify.txt"
            try:
                logger.debug("Verifying repokey accessibility", repo_path=repo_path)
                self.borg.export_key(repo_path, export_path, paper=True, passphrase=passphrase)
                logger.debug("Repokey is accessible", repo_path=repo_path)
            except Exception as error:
                logger.error("Repository encryption key is not accessible", repo_path=repo_path, error=str(error))
                raise ValidationError(
                    f"Repository encryption key is not accessible at {repo_path}: {error}",
                    field="path",
                    value=repo_path,
                ) from error

    def _cleanup_import_passphrase_file(
        self,
        passphrase_file_path: Path | None,
        repo_name: str,
        previous_passphrase: str | None = None,
    ) -> None:
        """Restore or remove a passphrase file when import persistence fails.

        If a passphrase file existed before the import, its contents are restored.
        Otherwise the newly created file is deleted.
        """
        if passphrase_file_path is None:
            return

        try:
            if previous_passphrase is not None:
                logger.debug(
                    "Restoring previous passphrase file", repo_name=repo_name, passphrase_file=str(passphrase_file_path)
                )
                passphrase_file_path.write_text(previous_passphrase, encoding="utf-8")
                passphrase_file_path.chmod(0o600)
                logger.info(
                    "Restored previous passphrase file", repo_name=repo_name, passphrase_file=str(passphrase_file_path)
                )
            else:
                logger.debug(
                    "Deleting passphrase file after failed import",
                    repo_name=repo_name,
                    passphrase_file=str(passphrase_file_path),
                )
                passphrase_file_path.unlink(missing_ok=True)
                logger.info(
                    "Deleted passphrase file after failed import",
                    repo_name=repo_name,
                    passphrase_file=str(passphrase_file_path),
                )
        except OSError as error:
            logger.warning(
                "Failed to clean up passphrase file",
                repo_name=repo_name,
                passphrase_file=str(passphrase_file_path),
                error=str(error),
            )
            self.output.on_log(
                "warning",
                f"Failed to clean up passphrase file for repo '{repo_name}': {error}",
            )

    def _is_local(self, repo: BorgBoiRepo) -> bool:
        """Check if a repository is on the local machine.

        Args:
            repo: Repository to check

        Returns:
            True if local
        """
        return repo.hostname == socket.gethostname()

    def _archive_sort_key(self, archive: RepoArchive) -> datetime:
        """Parse archive timestamps for ordering comparisons."""
        return datetime.fromisoformat(archive.start)

    def _get_excludes_path(self, repo_name: str) -> Path:
        """Get the path to a repository's excludes file.

        Args:
            repo_name: Repository name

        Returns:
            Path to excludes file
        """
        return self.config.borgboi_dir / f"{repo_name}_{self.config.excludes_filename}"

    def _get_default_excludes_path(self) -> Path:
        """Get the default shared excludes file path."""
        return self.config.borgboi_dir / self.config.excludes_filename

    def _resolve_excludes_path_for_backup(self, repo_name: str) -> Path:
        """Resolve excludes file for backup.

        Resolution order:
        1. Repo-specific excludes file (~/.borgboi/{repo}_excludes.txt)
        2. Default shared excludes file (~/.borgboi/excludes.txt)
        """
        excludes_path = self._resolve_excludes_path_for_read(repo_name)
        if excludes_path is None:
            logger.info(
                "Exclude list must be created before performing a backup",
                repo_name=repo_name,
            )
            raise ValidationError("Exclude list must be created before performing a backup", field="excludes")

        logger.debug("Resolved excludes path for backup", repo_name=repo_name, excludes_path=str(excludes_path))
        return excludes_path

    def _resolve_excludes_path_for_read(self, repo_name: str) -> Path | None:
        """Resolve existing excludes file for read operations.

        Resolution order:
        1. Repo-specific excludes file (~/.borgboi/{repo}_excludes.txt)
        2. Default shared excludes file (~/.borgboi/excludes.txt)

        Returns:
            Path to the first existing excludes file, or None if no file exists.
        """
        excludes_path = self._get_excludes_path(repo_name)
        if excludes_path.exists():
            return excludes_path

        default_excludes_path = self._get_default_excludes_path()
        if default_excludes_path.exists():
            return default_excludes_path

        return None

    def _delete_excludes_file(self, repo_name: str) -> None:
        """Delete a repository's excludes file.

        Args:
            repo_name: Repository name
        """
        excludes_path = self._get_excludes_path(repo_name)
        if excludes_path.exists():
            excludes_path.unlink()
            logger.info("Deleted excludes file", repo_name=repo_name, excludes_path=str(excludes_path))
            self.output.on_log("info", f"Deleted excludes file for {repo_name}")

    def _handle_passphrase_file(self, repo_name: str, *, delete: bool) -> None:
        """Delete a deleted repository's passphrase file, or report that it was kept.

        A failure to delete the file is reported as a warning: by this point the
        repository itself is already gone, so the delete as a whole succeeded.

        Args:
            repo_name: Repository name
            delete: Whether the caller asked to delete the passphrase file
        """
        passphrase_path = get_passphrase_file_path(repo_name)
        if not delete:
            if passphrase_path.exists():
                logger.info("Kept passphrase file", repo_name=repo_name, passphrase_file=str(passphrase_path))
                self.output.on_log(
                    "info",
                    f"Kept passphrase file {passphrase_path}: delete it once no copy of {repo_name} needs it",
                )
            return

        try:
            deleted_path = delete_passphrase_file(repo_name)
        except OSError as error:
            logger.warning(
                "Failed to delete passphrase file",
                repo_name=repo_name,
                passphrase_file=str(passphrase_path),
                error=str(error),
            )
            self.output.on_log("warning", f"Failed to delete passphrase file {passphrase_path}: {error}")
            return

        if deleted_path is not None:
            logger.info("Deleted passphrase file", repo_name=repo_name, passphrase_file=str(deleted_path))
            self.output.on_log("info", f"Deleted passphrase file for {repo_name}")

    def _auto_migrate_passphrase(self, repo: BorgBoiRepo) -> BorgBoiRepo:
        """Auto-migrate passphrase to file storage if needed.

        Args:
            repo: Repository to potentially migrate

        Returns:
            Updated repository (may be same if no migration needed)
        """
        if repo.passphrase_migrated or repo.passphrase is None:
            logger.debug(
                "Skipping passphrase migration",
                repo_name=repo.name,
                passphrase_migrated=repo.passphrase_migrated,
                has_passphrase=repo.passphrase is not None,
            )
            return repo

        logger.info("Auto-migrating passphrase for repo to file storage", repo_name=repo.name)
        self.output.on_log("warning", f"Auto-migrating passphrase for repo '{repo.name}' to file storage...")

        try:
            passphrase_file_path = migrate_repo_passphrase(repo.name, repo.passphrase)
            repo.passphrase_file_path = passphrase_file_path.as_posix()
            repo.passphrase_migrated = True

            self.storage.save(repo)
            logger.info(
                "Passphrase migrated successfully", repo_name=repo.name, passphrase_file=str(passphrase_file_path)
            )
            self.output.on_log("info", f"Passphrase migrated to {passphrase_file_path}")
        except Exception as e:
            logger.exception("Failed to auto-migrate passphrase", repo_name=repo.name, error=str(e))
            self.output.on_log("error", f"Failed to auto-migrate passphrase: {e}")
            self.output.on_log("warning", "Run 'bb migrate-passphrases' to migrate manually")

        return repo
