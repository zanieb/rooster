"""
Utilities for working with version numbers.
"""

import re
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import pygit2 as git
import tomlkit
from packaging.version import InvalidVersion, Version
from tomlkit.items import String

from rooster._config import BumpType, Config, VersionFile
from rooster._git import get_commit_for_tag, get_latest_commit, get_tags

CARGO_PRE_MAP = {"a": "alpha", "b": "beta", "rc": "rc"}
CARGO_PRE_MAP_REVERSE = {v: k for k, v in CARGO_PRE_MAP.items()}
CARGO_VERSION_PATTERN = re.compile(
    r"(?P<release>(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))"
    r"(?:-(?P<kind>alpha|beta|rc)\.(?P<number>0|[1-9][0-9]*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
)


def project_version_tags(
    config: Config, repo: git.repository.Repository
) -> dict[str, Version]:
    """Read the project tags by full name, including tags outside the current branch."""
    return {
        config.version_tag_prefix + tag: version
        for tag in get_tags(config, repo)
        if (version := parse_version(config, tag)) is not None
    }


def reachable_version_tags(
    tags: dict[str, Version], repo: git.repository.Repository
) -> dict[Version, str]:
    """Find release boundaries among the tags whose commits are reachable from HEAD."""
    tagged_versions = []
    for tag, version in tags.items():
        try:
            commit = get_commit_for_tag(repo, tag)
        except KeyError, git.InvalidSpecError:
            continue
        tagged_versions.append((version, tag, commit.id))
    if not tagged_versions:
        return {}

    unreachable = {commit_id for _, _, commit_id in tagged_versions}
    for commit in repo.walk(get_latest_commit(repo).id):
        unreachable.discard(commit.id)
        if not unreachable:
            break
    return {
        version: tag
        for version, tag, commit_id in tagged_versions
        if commit_id not in unreachable
    }


def parse_version(config: Config, version: str) -> Version | None:
    """
    Parse version strings typed, validated objects.

    Invalid versions will be silently ignored.
    """
    try:
        if config.version_format == "cargo":
            return from_cargo_version(version)
        else:
            return Version(version)
    except InvalidVersion:
        # Ignore tags that are not valid versions
        return None


def get_latest_version(versions: Iterable[Version]) -> Version | None:
    """
    Get the newest version from a collection of versions.
    """
    return max(versions, default=None)


def get_previous_version(versions: list[Version], version: Version) -> Version | None:
    """
    Get the version preceding a given version from a collection of versions.
    """
    if version not in versions:
        # Ensure the given version is included (but do not modify the given list)
        versions = [version] + versions
    versions = sorted(versions)
    index = versions.index(version) - 1
    if index < 0:
        return None
    return versions[index]


def bump_version(version: Version, bump_type: BumpType) -> Version:
    """
    Create a new version from a preceding one, increasing the given component.
    """
    # Pull the release section from the version and increment the appropriate number
    release = list(version.release)
    if bump_type != BumpType.pre:
        release.extend([0] * (3 - len(release)))
    pre = None

    match bump_type:
        case BumpType.patch:
            release[2] += 1
        case BumpType.minor:
            release[1] += 1
            release[2] = 0
        case BumpType.major:
            release[0] += 1
            # Reset minor and patch versions
            release[1] = 0
            release[2] = 0
        case BumpType.pre:
            if version.pre is None:
                pre = "a1"
            else:
                pre = f"{version.pre[0]}{version.pre[1] + 1}"
        case _:
            raise ValueError(f"Invalid bump type: {bump_type}")

    # Build a new  version string (`Version` is immutable)
    parts = []
    if version.epoch != 0:
        parts.append(f"{version.epoch}!")

    # Update release segment
    parts.append(".".join(str(x) for x in release))

    if pre:
        parts.append(pre)

    return Version("".join(parts))


def to_cargo_version(version: Version) -> str:
    """
    Convert a version to a string suitable for Cargo.toml.
    """
    if version.dev is not None:
        raise ValueError("Development releases cannot be converted to Cargo versions")
    if version.epoch or version.post is not None or len(version.release) > 3:
        raise ValueError(f"Version {version} cannot be converted to a Cargo version")
    release = f"{version.major}.{version.minor}.{version.micro}"
    build = f"+{version.local}" if version.local is not None else ""
    if version.pre is None:
        return release + build
    return f"{release}-{CARGO_PRE_MAP[version.pre[0]]}.{version.pre[1]}{build}"


def from_cargo_version(version: str) -> Version:
    """
    Convert a version string from Cargo.toml to a Version object.
    """
    match = CARGO_VERSION_PATTERN.fullmatch(version)
    if match is None:
        raise InvalidVersion(f"Unsupported Cargo version: {version!r}")
    release = match["release"]
    build = f"+{match['build']}" if match["build"] else ""
    if match["kind"] is None:
        return Version(release + build)
    pre = CARGO_PRE_MAP_REVERSE[match["kind"]]
    return Version(f"{release}{pre}{match['number']}{build}")


def update_version_file(
    version_file: Path | VersionFile,
    old_version: Version,
    new_version: Version,
    *,
    old_cargo_version: str | None = None,
    new_cargo_version: str | None = None,
) -> None:
    if isinstance(version_file, Path):
        path = version_file
        format = None
        field = None
    else:
        path = version_file.path
        format = version_file.format
        field = version_file.field

    if format is None:
        if path.name.lower() == "cargo.toml":
            format = "cargo"
        elif path.name.lower() == "pyproject.toml":
            format = "pyproject"
        elif path.suffix.lower() in {".md", ".txt"}:
            format = "text"

    if format == "cargo":
        normalized_old_version = to_cargo_version(old_version)
        update_toml_version(
            path,
            field or "package.version",
            old_cargo_version or normalized_old_version,
            new_cargo_version or to_cargo_version(new_version),
            alternate_old_version=normalized_old_version if old_cargo_version else None,
        )
    elif format in {"pyproject", "toml"}:
        update_toml_version(
            path, field or "project.version", str(old_version), str(new_version)
        )
    elif format == "text":
        if old_version is None:
            raise ValueError(
                f"Cannot update version in file {path.name} without a previous version"
            )
        update_text_version(path, str(old_version), str(new_version))
    else:
        raise ValueError(
            f"Unsupported version update file {path.name}; expected 'Cargo.toml', 'pyproject.toml', '*.txt', or '*.md' file"
        )


def process_substitutions(
    match: Path,
    old_version: Version,
    new_version: Version,
    replacement: str | None = None,
) -> None:
    """Process substitutions in a matched file.

    When the replacement is None it will replace instances
    of the last version with the new version.
    """
    new_version_str = str(new_version)
    contents = match.read_text()
    if replacement is None:
        contents = contents.replace(str(old_version), new_version_str)
    else:
        contents = contents.replace(replacement, new_version_str)
    match.write_text(contents)


def update_text_version(path: Path, old_version: str, new_version: str) -> None:
    """
    Update the version in a basic text file.
    """
    contents = path.read_text()
    path.write_text(contents.replace(old_version, new_version))


def update_toml_version(
    path: Path,
    key: str,
    old_version: str,
    new_version: str,
    *,
    alternate_old_version: str | None = None,
) -> None:
    """
    Update the version in a toml file.
    """
    contents = path.read_text()
    parsed = tomllib.loads(contents)

    # First check for the key to avoid replacing the wrong thing
    try:
        found_old_version = _get_nested_key(parsed, key)
    except KeyError:
        raise KeyError(f"{key} not found in {path}")

    # Ensure the contents matches the expected old version
    if alternate_old_version is not None and found_old_version == alternate_old_version:
        old_version = alternate_old_version
    if found_old_version != old_version:
        raise ValueError(
            f"Mismatched version in {path}::{key}; expected {old_version} found {found_old_version}"
        )

    document = tomlkit.parse(contents)
    parent_key, _, last_key = key.rpartition(".")
    parent = _get_nested_key(document, parent_key) if parent_key else document
    previous = parent[last_key]
    assert isinstance(previous, String)
    parent[last_key] = String.from_raw(new_version, type_=previous.type)
    contents = tomlkit.dumps(document)

    # Confirm we updated the correct key
    new_parsed = tomllib.loads(contents)
    found_new_version = _get_nested_key(new_parsed, key)
    if found_new_version != new_version:
        raise RuntimeError(
            f"Failed safety check when updating version at {path}::{key}; expected {new_version} found {found_new_version}"
        )

    # Write the update
    path.write_text(contents)


def _get_nested_key(source: Mapping[str, Any], key: str):
    current = source
    for name in key.split("."):
        current = current[name]

    return current
