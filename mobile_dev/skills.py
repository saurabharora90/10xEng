"""Install canonical skills and expose them to isolated agent configurations."""

import os
import re
import stat
import tempfile
import uuid
from pathlib import Path

import yaml

from mobile_dev.private_files import private_directory


def skill_path(value):
    """Validate the lexical write destination before resolving any read alias."""
    path = Path(value).expanduser()
    if not path.is_absolute() or path.name != "SKILL.md":
        raise ValueError("Configure an absolute path ending in SKILL.md")
    if path.is_symlink():
        raise RuntimeError("Skill file cannot be a symlink")
    return path


def expose(config, name, skill):
    """Expose canonical skill content to one isolated agent configuration."""
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
        raise ValueError("Invalid skill name")
    directory = config / "skills"
    private_directory(directory)
    destination = directory / name
    if destination.exists() and not destination.is_symlink():
        raise RuntimeError("Refusing to replace an unrelated skill directory")
    temporary = directory / (".skill-" + uuid.uuid4().hex)
    try:
        temporary.symlink_to(skill.parent)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def install(source, destination):
    """Install or explicitly update the configured, operator-supplied skill."""
    install_bytes(read_skill(source), destination)


def install_bytes(data, destination):
    """Atomically install the exact skill bytes validated during preflight."""
    destination = skill_path(destination)
    metadata_name(data)
    validate_destination(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if destination.read_bytes() == data:
            return
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(data)
            output.flush()
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)


def validate_destination(destination):
    """Check existing write-path components without creating directories."""
    destination = skill_path(destination)
    parent = destination.parent
    while not parent.exists():
        if parent.is_symlink():
            raise RuntimeError("Skill directory cannot be a dangling symlink")
        parent = parent.parent
    if not parent.is_dir() or parent.stat().st_uid != os.getuid():
        raise RuntimeError("Skill directory must be an owned directory")
    if destination.exists():
        info = destination.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise RuntimeError("Skill must be an owned regular file without links")


class SkillMetadataLoader(yaml.SafeLoader):
    """Reject ambiguous duplicate metadata keys rather than silently taking the last."""

    def construct_mapping(self, node, deep=False):
        keys = set()
        for key, _value in node.value:
            name = self.construct_object(key, deep=deep)
            if not isinstance(name, str) or name in keys:
                raise ValueError("Skill metadata requires unique string keys")
            keys.add(name)
        return super().construct_mapping(node, deep=deep)


def directory_path(value=None):
    """Canonical user skill library shared by worker configurations."""
    if value is not None and (not isinstance(value, (str, Path)) or not str(value)):
        raise ValueError("Configure an absolute skills directory")
    path = Path(value if value is not None else Path.home() / ".agents/skills").expanduser()
    if not path.is_absolute() or any(c in str(path) for c in "\n\r\x00"):
        raise ValueError("Configure an absolute skills directory")
    if path.is_symlink():
        raise RuntimeError("Skills directory cannot be a symlink")
    if path.exists() and (not path.is_dir() or path.stat().st_uid != os.getuid()):
        raise RuntimeError("Skills directory must be an owned directory")
    return path


def read_skill(path):
    """Read bounded, self-contained skill text once."""
    path = Path(path)
    if not path.is_file():
        raise RuntimeError(f"Install the configured user-level skill first: {path}")
    with path.open("rb") as stream:
        data = stream.read(1024 * 1024 + 1)
    if not data or len(data) > 1024 * 1024:
        raise ValueError("Skill must contain between 1 byte and 1 MiB of UTF-8 text")
    return data


def skill_name(path):
    return metadata_name(read_skill(path))


def metadata_name(data):
    """Validate YAML discovery metadata from the exact bytes that will be installed."""
    text = data.decode("utf-8")
    header = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)", text, re.DOTALL)
    if header is None:
        raise ValueError("Skill needs YAML frontmatter with name and description")
    try:
        metadata = yaml.load(header[1], Loader=SkillMetadataLoader)
    except yaml.YAMLError as error:
        raise ValueError("Skill needs valid YAML frontmatter") from error
    if not isinstance(metadata, dict):
        raise ValueError("Skill frontmatter must be a mapping")
    name = metadata.get("name")
    if (
        not isinstance(name, str)
        or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name)
        or len(name) > 64
    ):
        raise ValueError("Invalid skill name")
    description = metadata.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError("Skill needs a frontmatter description")
    return name


def installed(directory):
    """Find canonical, directly installed skill directories without reading their bodies."""
    directory = directory_path(directory)
    result = {}
    if not directory.exists():
        return result
    for child in sorted(directory.iterdir()):
        path = child / "SKILL.md"
        if child.name.startswith(".") or not child.is_dir() or not path.exists():
            continue
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", child.name) or len(child.name) > 64:
            raise ValueError("Invalid skill directory name")
        result[child.name] = skill_path(path)
        if len(result) > 64:
            raise ValueError("Configure at most 64 user-level skills")
    return result


def required_names(value=None):
    """Deployment prerequisites, independent of the discovered skill library."""
    if value is None:
        return []
    if (
        not isinstance(value, list)
        or len(value) > 64
        or any(
            not isinstance(name, str)
            or len(name) > 64
            or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name)
            for name in value
        )
    ):
        raise ValueError("Required skills must be a list of valid skill names")
    if len(set(value)) != len(value) or len(set(value) | {"build-and-audit"}) > 64:
        raise ValueError("Configure at most 64 distinct required skills, including build-and-audit")
    return value.copy()


def require(library, names):
    missing = sorted(set(required_names(names)) - library.keys())
    if missing:
        raise RuntimeError("Install required user-level skills: " + ", ".join(missing))


def discover(directory=None, required=None, *, required_skills=None):
    """Discover installed skills, including the configured required workflow override."""
    result = installed(directory)
    result["build-and-audit"] = skill_path(
        required or directory_path(directory) / "build-and-audit/SKILL.md"
    )
    if len(result) > 64:
        raise ValueError("Configure at most 64 user-level skills")
    for name, path in result.items():
        if skill_name(path) != name:
            raise ValueError(f"Skill frontmatter name must match {name}")
    require(result, required_skills)
    return {name: path.resolve() for name, path in result.items()}


def installation_plan(sources, directory, required, *, required_skills=None):
    """Validate the proposed library without writing skills or interrupting a worker."""
    directory, required = directory_path(directory), skill_path(required)
    supplied = {}
    for source in sources:
        data = read_skill(source)
        name = metadata_name(data)
        if name in supplied:
            raise ValueError(f"Supply each skill once: {name}")
        supplied[name] = (Path(source), data)
    targets = installed(directory)
    targets["build-and-audit"] = required
    for name in supplied:
        targets[name] = required if name == "build-and-audit" else directory / name / "SKILL.md"
    if len(targets) > 64:
        raise ValueError("Configure at most 64 user-level skills")
    require(targets, required_skills)
    destinations = set()
    source_names = {source.resolve(): name for name, (source, _) in supplied.items()}
    for name, path in targets.items():
        skill_path(path)
        resolved = path.resolve()
        if any(
            resolved == other or resolved in other.parents or other in resolved.parents
            for other in destinations
        ):
            raise ValueError("Skill destinations must be distinct files without ancestor conflicts")
        destinations.add(resolved)
        if resolved in source_names and source_names[resolved] != name:
            raise ValueError("Skill destination overlaps another supplied source")
        if name in supplied:
            validate_destination(path)
        elif skill_name(path) != name:
            raise ValueError(f"Skill frontmatter name must match {name}")
    return [(data, targets[name]) for name, (_, data) in supplied.items()]


def expose_all(config, library):
    """Reconcile worker-owned discovery links without copying skill instructions."""
    directory = config / "skills"
    private_directory(directory)
    stale = [path for path in directory.iterdir() if path.name not in library]
    if any(not path.is_symlink() for path in stale):
        raise RuntimeError("Refusing to remove an unmanaged skill directory")
    for path in stale:
        path.unlink()
    for name, path in library.items():
        expose(config, name, path)
