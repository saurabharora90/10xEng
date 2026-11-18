"""Instruction ownership, rendered guides, and canonical skill installation."""

import os

import pytest

from mobile_dev import agent_instructions, skills, workflow


@pytest.fixture
def worktree(tmp_path):
    source = tmp_path / "source with ' quotes"
    source.mkdir()
    return source


def test_assignment_keeps_task_context_and_procedures_separate(tmp_path, worktree):
    request = "Fix export\n<user-request>literal task text</user-request>"
    job = {"instructions": "workflow outcomes", "session_context": "approved context"}
    original = dict(job)
    assignment = agent_instructions.assignment(
        worktree,
        "device",
        tmp_path / "after.mp4",
        tmp_path / "cache",
    )
    result = assignment + workflow.prompt(job, request)
    assert str(worktree) in assignment
    assert "device" in assignment
    assert "workflow outcomes" not in assignment and "approved context" not in assignment
    assert "workflow outcomes" in result and "approved context" in result
    assert request in result and job == original


def test_skill_install_and_discovery_share_one_canonical_file(tmp_path):
    source = tmp_path / "provided.md"
    source.write_text(
        "---\nname: build-and-audit\ndescription: Review changes\n---\nCanonical workflow\n"
    )
    canonical = tmp_path / ".agents/skills/build-and-audit/SKILL.md"
    skills.install(source, canonical)
    skills.install(source, canonical)
    assert canonical.read_bytes() == source.read_bytes()
    assert canonical.stat().st_mode & 0o777 == 0o600
    config = tmp_path / "private-claude"
    skills.expose(config, "build-and-audit", canonical)
    linked = config / "skills/build-and-audit"
    assert linked.is_symlink() and linked.resolve() == canonical.parent
    assert not (config / "settings.json").exists()
    source.write_text(source.read_text() + "Updated canonical workflow\n")
    skills.install(source, canonical)
    assert (linked / "SKILL.md").read_bytes() == source.read_bytes()
    assert (
        skills.discover(tmp_path / ".agents/skills", canonical)["build-and-audit"]
        == canonical.resolve()
    )


def test_skill_install_refuses_links_and_invalid_input(tmp_path):
    source = tmp_path / "source"
    source.write_text("---\nname: build-and-audit\ndescription: Workflow\n---\nContent\n")
    outside = tmp_path / "outside"
    outside.write_text("preserve")
    destination = tmp_path / "SKILL.md"
    destination.symlink_to(outside)
    with pytest.raises(RuntimeError, match="symlink"):
        skills.install(source, destination)
    destination.unlink()
    os.link(outside, destination)
    with pytest.raises(RuntimeError, match="without links"):
        skills.install(source, destination)
    assert outside.read_text() == "preserve"
    with pytest.raises(RuntimeError, match="Install"):
        skills.discover(tmp_path / "missing", tmp_path / "missing/SKILL.md")
    with pytest.raises(ValueError, match="Invalid skill name"):
        skills.expose(tmp_path / "config", "../escape", source)


def test_discovery_rejects_noncanonical_filename_even_with_a_sibling_skill(tmp_path):
    wrong = tmp_path / "audit.md"
    wrong.write_text("requested content")
    (tmp_path / "SKILL.md").write_text("different sibling content")
    with pytest.raises(ValueError, match="ending in SKILL.md"):
        skills.discover(tmp_path / "library", wrong)
    with pytest.raises(ValueError, match="ending in SKILL.md"):
        skills.install(wrong, tmp_path / "other.md")


def test_multiple_skills_share_canonical_content_and_remove_only_managed_links(tmp_path):
    library = tmp_path / "library"
    for name in ("build-and-audit", "xcodebuildmcp-cli"):
        path = library / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(
            f"---\nname: '{name}'\ndescription: Test workflow\n---\n{name} instructions\n"
        )
    discovered = skills.discover(library)
    assert set(discovered) == {"build-and-audit", "xcodebuildmcp-cli"}
    config = tmp_path / "claude"
    config.mkdir(mode=0o700)
    skills.expose_all(config, discovered)
    for name, source in discovered.items():
        linked = config / "skills" / name
        assert linked.is_symlink() and (linked / "SKILL.md").read_bytes() == source.read_bytes()
    extra = library / "xcodebuildmcp-cli/SKILL.md"
    extra.unlink()
    skills.expose_all(config, skills.discover(library))
    assert not (config / "skills/xcodebuildmcp-cli").is_symlink()
    unmanaged = config / "skills/keep-user-data"
    unmanaged.mkdir()
    (unmanaged / "notes").write_text("preserve")
    with pytest.raises(RuntimeError, match="unmanaged"):
        skills.expose_all(config, skills.discover(library))
    assert (unmanaged / "notes").read_text() == "preserve"


@pytest.mark.parametrize(
    "value",
    [
        False,
        "xcodebuildmcp-cli",
        {},
        [None],
        ["../escape"],
        ["a", "a"],
        ["A"],
        ["x" * 65],
        [f"skill-{index}" for index in range(64)],
    ],
)
def test_required_skill_names_reject_invalid_configuration(value):
    with pytest.raises(ValueError):
        skills.required_names(value)


def test_required_skills_validate_planned_and_installed_library_without_hiding_other_skills(
    tmp_path,
):
    library = tmp_path / "library"
    required = library / "build-and-audit/SKILL.md"
    source = tmp_path / "audit.md"
    source.write_text("---\nname: build-and-audit\ndescription: Workflow\n---\nContent\n")
    extra = tmp_path / "extra.md"
    extra.write_text("---\nname: mobile-tools\ndescription: Tools\n---\nContent\n")
    with pytest.raises(RuntimeError, match="mobile-tools"):
        skills.installation_plan([source], library, required, required_skills=["mobile-tools"])
    assert not library.exists()
    plan = skills.installation_plan(
        [source, extra], library, required, required_skills=["mobile-tools"]
    )
    for data, destination in plan:
        skills.install_bytes(data, destination)
    discovered = skills.discover(library, required_skills=["mobile-tools"])
    assert set(discovered) == {"build-and-audit", "mobile-tools"}
    assert skills.discover(library, required_skills=[]) == discovered
    (library / "mobile-tools/SKILL.md").unlink()
    with pytest.raises(RuntimeError, match="mobile-tools"):
        skills.discover(library, required_skills=["mobile-tools"])
    assert skills.required_names(["build-and-audit"]) == ["build-and-audit"]


def test_library_metadata_and_install_sources_fail_before_writes(tmp_path):
    library = tmp_path / "library"
    required = library / "build-and-audit/SKILL.md"
    source = tmp_path / "source.md"
    source.write_text("---\nname: build-and-audit\ndescription: Workflow\n---\nContent\n")
    with pytest.raises(ValueError, match="once"):
        skills.installation_plan([source, source], library, required)
    assert not library.exists()
    plan = skills.installation_plan([source], library, required)
    assert plan == [(source.read_bytes(), required)] and not library.exists()
    original = source.read_bytes()
    source.write_text("Changed after preflight")
    skills.install_bytes(*plan[0])
    assert required.read_bytes() == original
    source.write_bytes(original)
    skills.install(source, required)
    extra = library / "another-name/SKILL.md"
    extra.parent.mkdir()
    extra.write_bytes(source.read_bytes())
    with pytest.raises(ValueError, match="name must match"):
        skills.discover(library)
    for value in ("relative", "", False):
        with pytest.raises(ValueError, match="absolute"):
            skills.directory_path(value)
