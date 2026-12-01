import os
import sys
from unittest.mock import patch

import pytest

from app.utils import fs
from app.utils.fs import (
    active_mount_points,
    mount_points_covering,
    remove_tree_permission_aware,
    remove_tree_without_crossing_mounts,
)

root_bypasses_permissions = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root ignores directory permissions",
)


@pytest.mark.unit
class TestRemoveTreePermissionAware:
    @root_bypasses_permissions
    @pytest.mark.parametrize("mode", [0o500, 0o000])
    def test_removes_tree_with_restricted_directories(self, tmp_path, mode):
        root = tmp_path / "restore-check-1-x"
        private = root / "host" / "src" / "private-directory"
        private.mkdir(parents=True)
        (private / "nested.txt").write_text("x")
        (private / "nested.txt").chmod(0o600)
        private.chmod(mode)
        (root / "host").chmod(0o500)

        assert remove_tree_permission_aware(str(root)) is True
        assert not root.exists()

    @root_bypasses_permissions
    def test_symlink_outside_the_tree_is_not_chmodded_or_followed(self, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x")
        outside.chmod(0o500)
        root = tmp_path / "root"
        locked = root / "locked"
        locked.mkdir(parents=True)
        (locked / "link").symlink_to(outside, target_is_directory=True)
        locked.chmod(0o500)
        try:
            assert remove_tree_permission_aware(str(root)) is True
            assert not root.exists()
            assert (outside / "keep").exists()
            assert outside.stat().st_mode & 0o777 == 0o500
        finally:
            outside.chmod(0o700)

    @root_bypasses_permissions
    def test_foreign_owned_directories_are_reclaimed_before_chmod(self, tmp_path):
        root = tmp_path / "root"
        locked = root / "locked"
        locked.mkdir(parents=True)
        (locked / "f").write_text("x")
        (locked / "link").symlink_to(tmp_path, target_is_directory=True)
        locked.chmod(0o000)
        real_uid = os.geteuid()

        # Every directory looks owned by another UID, as after a full restore.
        with (
            patch("app.utils.fs.os.geteuid", return_value=real_uid + 1),
            patch("app.utils.fs.os.chown") as chown,
        ):
            assert remove_tree_permission_aware(str(root)) is True
        assert not root.exists()
        chowned = [call.args[0] for call in chown.call_args_list]
        assert str(locked) in chowned
        assert str(locked / "link") not in chowned
        for call in chown.call_args_list:
            assert call.args[1:] == (real_uid + 1, -1)
            assert call.kwargs == {"follow_symlinks": False}

    @root_bypasses_permissions
    def test_deep_chain_of_restricted_directories_is_removed(self, tmp_path):
        root = tmp_path / "root"
        chain = [root / "d"]
        for _ in range(299):
            chain.append(chain[-1] / "d")
        chain[-1].mkdir(parents=True)
        for directory in reversed(chain):
            directory.chmod(0o000)

        old_limit = sys.getrecursionlimit()
        sys.setrecursionlimit(1000)
        try:
            assert remove_tree_permission_aware(str(root)) is True
        finally:
            sys.setrecursionlimit(old_limit)
        assert not root.exists()

    def test_tree_too_deep_to_walk_is_reported_not_raised(self, tmp_path):
        root = tmp_path / "root"
        (root / "a").mkdir(parents=True)
        with patch("shutil.rmtree", side_effect=RecursionError):
            assert remove_tree_permission_aware(str(root)) is False

    def test_missing_path_counts_as_removed(self, tmp_path):
        assert remove_tree_permission_aware(str(tmp_path / "nope")) is True

    def test_persistent_failure_is_logged_and_reported(self, tmp_path):
        root = tmp_path / "root"
        (root / "a").mkdir(parents=True)
        (root / "a" / "f").write_text("x")
        with (
            patch("os.unlink", side_effect=OSError("I/O error")),
            patch.object(fs.logger, "warning") as warning,
        ):
            assert remove_tree_permission_aware(str(root)) is False
        assert (root / "a" / "f").exists()
        warned_paths = [call.kwargs.get("path") for call in warning.call_args_list]
        assert str(root) in warned_paths


@pytest.mark.unit
class TestRemoveTreeWithoutCrossingMounts:
    def _tree(self, tmp_path):
        root = tmp_path / "root"
        (root / "a" / "b").mkdir(parents=True)
        (root / "a" / "b" / "f").write_text("x")
        (root / "top").write_text("x")
        return root

    def test_removes_plain_tree(self, tmp_path):
        root = self._tree(tmp_path)
        with patch("app.utils.fs.active_mount_points", return_value=set()):
            assert remove_tree_without_crossing_mounts(str(root)) is True
        assert not root.exists()

    def test_missing_path_counts_as_removed(self, tmp_path):
        assert remove_tree_without_crossing_mounts(str(tmp_path / "nope")) is True

    def test_refuses_when_something_is_mounted_inside(self, tmp_path):
        root = self._tree(tmp_path)
        with patch("app.utils.fs.active_mount_points", return_value={str(root / "a")}):
            assert remove_tree_without_crossing_mounts(str(root)) is False
        assert (root / "a" / "b" / "f").exists() and (root / "top").exists()

    def test_refuses_when_mount_table_is_unreadable(self, tmp_path):
        root = self._tree(tmp_path)
        with patch("app.utils.fs.active_mount_points", return_value=None):
            assert remove_tree_without_crossing_mounts(str(root)) is False
        assert (root / "top").exists()

    def test_mount_elsewhere_does_not_block(self, tmp_path):
        root = self._tree(tmp_path)
        with patch(
            "app.utils.fs.active_mount_points",
            return_value={"/", str(tmp_path / "rootsibling")},
        ):
            assert remove_tree_without_crossing_mounts(str(root)) is True

    def test_walk_never_descends_into_another_device(self, tmp_path):
        # Stand-in for a mount the table missed: pretend the tree's device
        # differs, so every subdirectory looks like another filesystem.
        root = self._tree(tmp_path)
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            other_device = os.fstat(fd).st_dev + 1
            assert fs._remove_same_device_tree(fd, other_device, str(root)) is False
        finally:
            os.close(fd)
        assert (root / "a" / "b" / "f").exists()
        assert not (root / "top").exists()

    def test_symlinked_directory_is_removed_not_followed(self, tmp_path):
        root = self._tree(tmp_path)
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x")
        (root / "link").symlink_to(outside, target_is_directory=True)
        with patch("app.utils.fs.active_mount_points", return_value=set()):
            assert remove_tree_without_crossing_mounts(str(root)) is True
        assert (outside / "keep").exists()
        assert not root.exists()

    def test_active_mount_points_includes_root(self):
        points = active_mount_points()
        assert points is not None and "/" in points


@pytest.mark.unit
class TestMountPointsCovering:
    def _covering(self, mounts, path, root):
        with patch("app.utils.fs.active_mount_points", return_value=mounts):
            return mount_points_covering(path, root)

    def test_mount_at_root_covers_everything_under_it(self, tmp_path):
        root = str(tmp_path / "root")
        assert self._covering({root}, f"{root}/.borg-ui/x", root) == [root]

    def test_mount_above_target_under_root_covers_it(self, tmp_path):
        root = str(tmp_path / "root")
        mount = f"{root}/.borg-ui"
        assert self._covering({mount}, f"{mount}/x", root) == [mount]
        assert self._covering({mount}, mount, root) == [mount]

    def test_ignores_sibling_and_nested_mounts(self, tmp_path):
        root = str(tmp_path / "root")
        mounts = {f"{root}/etc", f"{root}/.borg-ui/x/inner", f"{root}/.borg-uix"}
        assert self._covering(mounts, f"{root}/.borg-ui/x", root) == []

    def test_ignores_mounts_above_root(self, tmp_path):
        root = str(tmp_path / "root")
        assert self._covering({"/", str(tmp_path)}, f"{root}/x", root) == []

    def test_unreadable_mount_table(self, tmp_path):
        root = str(tmp_path / "root")
        assert self._covering(None, f"{root}/x", root) is None
