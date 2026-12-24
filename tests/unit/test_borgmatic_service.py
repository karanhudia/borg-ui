"""
Tests for borgmatic export/import service.
"""

from datetime import datetime
import io
import zipfile

import pytest
import yaml
from app.services.borgmatic_service import (
    BorgmaticExportService,
    BorgmaticImportService,
    build_borgmatic_export_artifact,
)
from app.database.models import Repository, ScheduledJob


class TestBorgmaticExportService:
    """Tests for exporting Borg UI configurations to borgmatic format."""

    def test_export_local_repository(self, db_session, sample_repository):
        """Test exporting a local repository."""
        export_service = BorgmaticExportService(db_session)

        config = export_service.export_repository(
            sample_repository, include_schedule=False
        )

        # New flat format (v1.8.0+)
        assert "repositories" in config
        assert config["repositories"] == [sample_repository.path]
        assert config["compression"] == sample_repository.compression

    def test_export_with_source_directories(self, db_session, sample_repository):
        """Test exporting repository with source directories."""
        import json

        sample_repository.source_directories = json.dumps(["/home/user", "/etc"])
        db_session.commit()

        export_service = BorgmaticExportService(db_session)
        config = export_service.export_repository(
            sample_repository, include_schedule=False
        )

        # New flat format
        assert config["source_directories"] == ["/home/user", "/etc"]

    def test_export_with_exclude_patterns(self, db_session, sample_repository):
        """Test exporting repository with exclude patterns."""
        import json

        sample_repository.exclude_patterns = json.dumps(["*.pyc", "*.tmp"])
        db_session.commit()

        export_service = BorgmaticExportService(db_session)
        config = export_service.export_repository(
            sample_repository, include_schedule=False
        )

        # New flat format
        assert config["exclude_patterns"] == ["*.pyc", "*.tmp"]

    def test_export_with_hooks(self, db_session, sample_repository):
        """Test exporting repository with pre/post backup hooks."""
        sample_repository.pre_backup_script = 'echo "Starting backup"'
        sample_repository.post_backup_script = 'echo "Backup completed"'
        db_session.commit()

        export_service = BorgmaticExportService(db_session)
        config = export_service.export_repository(
            sample_repository, include_schedule=False
        )

        # Using deprecated but still supported borgmatic hook format for maximum compatibility
        assert "before_backup" in config
        assert config["before_backup"] == ['echo "Starting backup"']
        assert "after_backup" in config
        assert config["after_backup"] == ['echo "Backup completed"']

    def test_export_with_schedule(
        self, db_session, sample_repository, sample_scheduled_job
    ):
        """Test exporting repository with backup schedule."""
        export_service = BorgmaticExportService(db_session)
        config = export_service.export_repository(
            sample_repository, include_schedule=True
        )

        # New flat format - retention keys at top level
        assert "keep_daily" in config
        assert config["keep_daily"] == sample_scheduled_job.prune_keep_daily
        assert config["keep_within"] == "1d"
        assert "skip_actions" not in config

    def test_export_skips_prune_when_the_schedule_does_not_prune(
        self, db_session, sample_repository, sample_scheduled_job
    ):
        """borgmatic prunes with any keep_* option, so the export says not to."""
        sample_scheduled_job.run_prune_after = False
        db_session.commit()

        config = BorgmaticExportService(db_session).export_repository(sample_repository)

        assert config["keep_daily"] == 7
        assert config["skip_actions"] == ["prune"]

    def test_export_ssh_repository(self, db_session):
        """Test exporting SSH repository."""
        # Create SSH repository with full SSH URL as path
        ssh_url = "ssh://backupuser@backup.example.com:22/backup/repo.borg"
        repo = Repository(
            name="ssh-repo",
            path=ssh_url,
            repository_type="ssh",
            host="backup.example.com",
            port=22,
            username="backupuser",
            encryption="repokey",
            compression="lz4",
        )
        db_session.add(repo)
        db_session.commit()

        export_service = BorgmaticExportService(db_session)
        config = export_service.export_repository(repo, include_schedule=False)

        # New flat format - path is returned as-is (already full SSH URL)
        assert config["repositories"] == [ssh_url]


class TestBorgmaticExportArtifact:
    """Tests for packaging exported borgmatic configs for download or CLI use."""

    def test_single_repository_artifact_is_yaml_with_timestamped_filename(self):
        artifact = build_borgmatic_export_artifact(
            [
                (
                    "Test Repo",
                    {
                        "source_directories": ["/srv/app"],
                        "repositories": ["/backups/test-repo"],
                    },
                )
            ],
            timestamp=datetime(2026, 5, 30, 7, 30, 0),
        )

        assert artifact.media_type == "application/x-yaml"
        assert artifact.filename == "2026-05-30_07-30-00_testrepo.yaml"
        assert yaml.safe_load(artifact.content) == {
            "source_directories": ["/srv/app"],
            "repositories": ["/backups/test-repo"],
        }

    def test_multiple_repository_artifact_is_zip_with_one_yaml_per_repository(self):
        artifact = build_borgmatic_export_artifact(
            [
                ("Repo One", {"repositories": ["/backups/one"]}),
                ("Repo Two", {"repositories": ["/backups/two"]}),
            ],
            timestamp=datetime(2026, 5, 30, 7, 30, 0),
        )

        assert artifact.media_type == "application/zip"
        assert artifact.filename == "2026-05-30_07-30-00_borgmatic-configs.zip"

        with zipfile.ZipFile(io.BytesIO(artifact.content)) as archive:
            assert sorted(archive.namelist()) == ["repoone.yaml", "repotwo.yaml"]
            assert yaml.safe_load(archive.read("repoone.yaml")) == {
                "repositories": ["/backups/one"]
            }
            assert yaml.safe_load(archive.read("repotwo.yaml")) == {
                "repositories": ["/backups/two"]
            }

    def test_multiple_repository_artifact_disambiguates_duplicate_safe_names(self):
        artifact = build_borgmatic_export_artifact(
            [
                ("Repo One", {"repositories": ["/backups/one"]}),
                ("RepoOne", {"repositories": ["/backups/two"]}),
            ],
            timestamp=datetime(2026, 5, 30, 7, 30, 0),
        )

        with zipfile.ZipFile(io.BytesIO(artifact.content)) as archive:
            assert sorted(archive.namelist()) == ["repoone-2.yaml", "repoone.yaml"]
            assert yaml.safe_load(archive.read("repoone.yaml")) == {
                "repositories": ["/backups/one"]
            }
            assert yaml.safe_load(archive.read("repoone-2.yaml")) == {
                "repositories": ["/backups/two"]
            }

    def test_empty_export_artifact_raises_value_error(self):
        with pytest.raises(ValueError, match="No repositories found to export"):
            build_borgmatic_export_artifact([])


class TestBorgmaticImportService:
    """Tests for importing borgmatic configurations into Borg UI."""

    def test_import_basic_borgmatic_config(self, db_session):
        """Test importing a basic borgmatic configuration."""
        yaml_content = """
location:
  source_directories:
    - /home/user
    - /etc
  repositories:
    - /backup/repo.borg
  exclude_patterns:
    - "*.pyc"
    - "*.tmp"

storage:
  compression: lz4

retention:
  keep_within: 1d
  keep_daily: 7
  keep_weekly: 4
"""

        import_service = BorgmaticImportService(db_session)
        result = import_service.import_from_yaml(
            yaml_content, merge_strategy="skip_duplicates", dry_run=False
        )

        assert result["success"]
        assert result["repositories_created"] == 1

        # Verify repository was created
        repo = db_session.query(Repository).filter(Repository.name == "repo").first()
        assert repo is not None
        assert repo.path == "/backup/repo.borg"
        assert repo.compression == "lz4"
        schedule = db_session.query(ScheduledJob).filter_by(repository=repo.path).one()
        assert schedule.prune_keep_within == "1d"

    def test_import_trims_keep_within_retention(self, db_session):
        """Test importing borgmatic retention trims keep_within."""
        yaml_content = """
location:
  source_directories:
    - /home/user
  repositories:
    - /backup/trimmed.borg

retention:
  keep_within: " 1d "
"""

        import_service = BorgmaticImportService(db_session)
        result = import_service.import_from_yaml(
            yaml_content, merge_strategy="skip_duplicates", dry_run=False
        )

        assert result["success"]
        repo = (
            db_session.query(Repository)
            .filter(Repository.path == "/backup/trimmed.borg")
            .one()
        )
        schedule = db_session.query(ScheduledJob).filter_by(repository=repo.path).one()
        assert schedule.prune_keep_within == "1d"

    def test_import_clears_blank_keep_within_retention(self, db_session):
        """Test importing borgmatic retention clears blank keep_within."""
        yaml_content = """
location:
  source_directories:
    - /home/user
  repositories:
    - /backup/blank.borg

retention:
  keep_within: "   "
"""

        import_service = BorgmaticImportService(db_session)
        result = import_service.import_from_yaml(
            yaml_content, merge_strategy="skip_duplicates", dry_run=False
        )

        assert result["success"]
        repo = (
            db_session.query(Repository)
            .filter(Repository.path == "/backup/blank.borg")
            .one()
        )
        schedule = db_session.query(ScheduledJob).filter_by(repository=repo.path).one()
        assert schedule.prune_keep_within is None

    @pytest.mark.parametrize(
        ("skip_actions", "run_prune_after"),
        [
            ("", True),
            ("skip_actions:", True),
            ("skip_actions: [compact]", True),
            ("skip_actions: [compact, prune]", False),
        ],
    )
    def test_import_reads_skipped_prune(
        self, db_session, skip_actions, run_prune_after
    ):
        """A configuration that skips prune creates a schedule that does not prune."""
        yaml_content = f"""
repositories:
  - path: /backup/skip-prune.borg
keep_daily: 3
{skip_actions}
"""

        result = BorgmaticImportService(db_session).import_from_yaml(yaml_content)

        assert result["schedules_created"] == 1
        schedule = db_session.query(ScheduledJob).one()
        assert schedule.prune_keep_daily == 3
        assert schedule.run_prune_after is run_prune_after

    @pytest.mark.parametrize("run_prune_after", [True, False])
    def test_round_trip_keeps_the_prune_setting(
        self, db_session, sample_repository, sample_scheduled_job, run_prune_after
    ):
        """An exported schedule prunes after the import only if it did before."""
        sample_scheduled_job.run_prune_after = run_prune_after
        db_session.commit()
        config = BorgmaticExportService(db_session).export_repository(sample_repository)
        config["borg_ui_name"] = "imported"
        config["repositories"] = ["/backup/imported.borg"]

        result = BorgmaticImportService(db_session).import_from_yaml(yaml.dump(config))

        assert result["schedules_created"] == 1
        schedule = (
            db_session.query(ScheduledJob)
            .filter(ScheduledJob.name == "imported-backup")
            .one()
        )
        assert schedule.run_prune_after is run_prune_after

    def test_import_with_hooks(self, db_session):
        """Test importing configuration with hooks."""
        yaml_content = """
location:
  repositories:
    - /backup/repo2.borg

hooks:
  before_backup:
    - echo "Starting"
  after_backup:
    - echo "Done"
"""

        import_service = BorgmaticImportService(db_session)
        result = import_service.import_from_yaml(
            yaml_content, merge_strategy="skip_duplicates", dry_run=False
        )

        assert result["success"]
        repo = db_session.query(Repository).filter(Repository.name == "repo2").first()
        assert repo.pre_backup_script == 'echo "Starting"'
        assert repo.post_backup_script == 'echo "Done"'

    def test_import_skip_duplicates(self, db_session, sample_repository):
        """Test skip_duplicates merge strategy."""
        yaml_content = f"""
location:
  repositories:
    - {sample_repository.path}
"""

        import_service = BorgmaticImportService(db_session)
        result = import_service.import_from_yaml(
            yaml_content, merge_strategy="skip_duplicates", dry_run=False
        )

        assert result["success"]
        assert result["repositories_created"] == 0
        assert len(result["warnings"]) > 0
        assert "duplicate" in result["warnings"][0].lower()

    def test_import_dry_run(self, db_session):
        """Test dry run mode doesn't create anything."""
        yaml_content = """
location:
  repositories:
    - /backup/dryrun.borg
"""

        initial_count = db_session.query(Repository).count()

        import_service = BorgmaticImportService(db_session)
        result = import_service.import_from_yaml(
            yaml_content, merge_strategy="skip_duplicates", dry_run=True
        )

        assert result["success"]
        assert result["repositories_created"] == 1

        # Verify no repository was actually created
        final_count = db_session.query(Repository).count()
        assert final_count == initial_count

    def test_import_ssh_repository(self, db_session):
        """Test importing SSH repository."""
        yaml_content = """
location:
  repositories:
    - user@backup.example.com:/backup/ssh-repo.borg

storage:
  compression: zstd
"""

        import_service = BorgmaticImportService(db_session)
        result = import_service.import_from_yaml(
            yaml_content, merge_strategy="skip_duplicates", dry_run=False
        )

        assert result["success"]
        assert result["repositories_created"] == 1

        repo = (
            db_session.query(Repository).filter(Repository.name == "ssh-repo").first()
        )
        assert repo is not None
        # SSH repository imported without connection_id - needs manual configuration
        assert repo.connection_id is None
        assert repo.path == "user@backup.example.com:/backup/ssh-repo.borg"

        # Check warning message about manual SSH configuration
        assert len(result["warnings"]) > 0
        assert any(
            "SSH connection must be configured manually" in w
            for w in result["warnings"]
        )

    def test_import_borg_ui_export(self, db_session):
        """Test importing Borg UI export format (round-trip) - new format."""
        yaml_content = """
location:
  source_directories:
    - /home/user
  repositories:
    - /backup/repo.borg

storage:
  compression: lz4

"""

        import_service = BorgmaticImportService(db_session)
        result = import_service.import_from_yaml(
            yaml_content, merge_strategy="skip_duplicates", dry_run=False
        )

        assert result["success"]
        assert result["repositories_created"] == 1

        repo = db_session.query(Repository).filter(Repository.name == "repo").first()
        assert repo is not None
        assert repo.compression == "lz4"
        assert repo.mode == "full"

    def test_import_invalid_yaml(self, db_session):
        """Test importing invalid YAML."""
        yaml_content = "invalid: yaml: content:"

        import_service = BorgmaticImportService(db_session)
        result = import_service.import_from_yaml(
            yaml_content, merge_strategy="skip_duplicates", dry_run=False
        )

        assert not result["success"]
        assert "error" in result

    def test_import_rename_strategy(self, db_session, sample_repository):
        """Test rename merge strategy."""
        # Use a different path to avoid path uniqueness constraint
        yaml_content = f"""
location:
  repositories:
    - /backup/another-repo.borg
"""

        import_service = BorgmaticImportService(db_session)
        result = import_service.import_from_yaml(
            yaml_content, merge_strategy="rename", dry_run=False
        )

        assert result["success"]
        assert result["repositories_created"] == 1

        # Verify renamed repository exists
        repos = (
            db_session.query(Repository)
            .filter(Repository.name.like("another-repo%"))
            .all()
        )
        assert len(repos) == 1  # Renamed repository

    @pytest.mark.parametrize("merge_strategy", ["skip_duplicates", "replace", "rename"])
    def test_import_repositories_with_the_same_directory_name(
        self, db_session, merge_strategy
    ):
        """The local and the remote copy of a backup are two repositories."""
        yaml_content = """
repositories:
  - path: /mnt/nas/backup.borg
  - path: ssh://borg@offsite.example.com/./backup.borg
keep_daily: 7
"""

        result = BorgmaticImportService(db_session).import_from_yaml(
            yaml_content, merge_strategy=merge_strategy
        )

        assert result["errors"] == []
        assert result["repositories_created"] == 2
        assert result["schedules_created"] == 2
        repos = db_session.query(Repository).order_by(Repository.id).all()
        assert [(repo.name, repo.path) for repo in repos] == [
            ("backup", "/mnt/nas/backup.borg"),
            ("backup-1", "ssh://borg@offsite.example.com/./backup.borg"),
        ]

    @pytest.mark.parametrize("merge_strategy", ["skip_duplicates", "replace"])
    def test_import_repositories_with_the_same_directory_name_again(
        self, db_session, merge_strategy
    ):
        """A second import finds both repositories again and keeps their names."""
        yaml_content = """
repositories:
  - path: /mnt/nas/backup.borg
  - path: /mnt/usb/backup.borg
"""
        BorgmaticImportService(db_session).import_from_yaml(yaml_content)

        result = BorgmaticImportService(db_session).import_from_yaml(
            yaml_content, merge_strategy=merge_strategy
        )

        assert result["errors"] == []
        assert result["repositories_created"] == 0
        repos = db_session.query(Repository).order_by(Repository.id).all()
        assert [(repo.name, repo.path) for repo in repos] == [
            ("backup", "/mnt/nas/backup.borg"),
            ("backup-1", "/mnt/usb/backup.borg"),
        ]

    @pytest.mark.parametrize(
        ("merge_strategy", "updated"),
        [("skip_duplicates", 0), ("rename", 0), ("replace", 1)],
    )
    def test_import_only_the_second_repository_again(
        self, db_session, merge_strategy, updated
    ):
        """The path finds the repository, although another one has its short name."""
        second = "  - path: /mnt/usb/backup.borg\n"
        BorgmaticImportService(db_session).import_from_yaml(
            "repositories:\n  - path: /mnt/nas/backup.borg\n" + second
        )

        result = BorgmaticImportService(db_session).import_from_yaml(
            "repositories:\n" + second, merge_strategy=merge_strategy
        )

        assert result["errors"] == []
        assert result["repositories_created"] == 0
        assert result["repositories_updated"] == updated
        repos = db_session.query(Repository).order_by(Repository.id).all()
        assert [(repo.name, repo.path) for repo in repos] == [
            ("backup", "/mnt/nas/backup.borg"),
            ("backup-1", "/mnt/usb/backup.borg"),
        ]

    @pytest.mark.parametrize("dry_run", [True, False])
    def test_dry_run_counts_repositories_with_the_same_directory_name(
        self, db_session, dry_run
    ):
        """The preview shows the same numbers as the import."""
        first = "repositories:\n  - path: /mnt/nas/backup.borg\n"
        BorgmaticImportService(db_session).import_from_yaml(first)

        result = BorgmaticImportService(db_session).import_from_yaml(
            first + "  - path: /mnt/usb/backup.borg\n",
            merge_strategy="replace",
            dry_run=dry_run,
        )

        assert result["errors"] == []
        assert result["repositories_updated"] == 1
        assert result["repositories_created"] == 1

    def test_import_adds_the_repository_an_earlier_import_missed(self, db_session):
        """An existing first repository does not hide the second one."""
        first = "repositories:\n  - path: /mnt/nas/backup.borg\n"
        BorgmaticImportService(db_session).import_from_yaml(first)

        result = BorgmaticImportService(db_session).import_from_yaml(
            first + "  - path: /mnt/usb/backup.borg\n"
        )

        assert result["repositories_created"] == 1
        paths = [repo.path for repo in db_session.query(Repository)]
        assert sorted(paths) == ["/mnt/nas/backup.borg", "/mnt/usb/backup.borg"]


# Fixtures
@pytest.fixture
def sample_repository(db_session):
    """Create a sample repository for testing."""
    repo = Repository(
        name="test-repo",
        path="/backup/test-repo.borg",
        encryption="repokey",
        compression="lz4",
        repository_type="local",
    )
    db_session.add(repo)
    db_session.commit()
    return repo


@pytest.fixture
def sample_scheduled_job(db_session, sample_repository):
    """Create a sample scheduled job for testing."""
    job = ScheduledJob(
        name="test-job",
        cron_expression="0 2 * * *",
        repository=sample_repository.path,
        enabled=True,
        prune_keep_daily=7,
        prune_keep_weekly=4,
        prune_keep_monthly=6,
        prune_keep_yearly=1,
        prune_keep_within="1d",
        run_prune_after=True,
        run_compact_after=False,
    )
    db_session.add(job)
    db_session.commit()
    return job
