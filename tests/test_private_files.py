"""Protected state files retain ownership, source-checkout and atomic replacement guards."""

import pytest

from mobile_dev import private_files


def test_permissions_links_and_explicit_replacement(tmp_path):
    public = tmp_path / "public"
    public.mkdir(mode=0o755)
    with pytest.raises(RuntimeError, match="0700"):
        private_files.save_private(public / "state", "never written")
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    original = directory / "state"
    private_files.save_private(original, "original")
    assert original.stat().st_mode & 0o777 == 0o600
    link = directory / "link"
    link.symlink_to(original)
    with pytest.raises(RuntimeError, match="regular"):
        private_files.read_private(link)
    with pytest.raises(FileExistsError):
        private_files.save_private(original, "replacement")
    assert private_files.read_private(original) == "original"
    private_files.save_private(original, "replacement", replace=True)
    assert private_files.read_private(original) == "replacement"


def test_symlinked_parent_cannot_hide_a_source_checkout(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    secrets = repo / "secrets"
    secrets.mkdir(mode=0o700)
    alias = tmp_path / "alias"
    alias.symlink_to(secrets, target_is_directory=True)
    with pytest.raises(RuntimeError, match="outside source"):
        private_files.save_private(alias / "nested/state", "never written")
