from collections.abc import Generator
from pathlib import Path
from typing import cast

import pygit2 as git

from rooster._config import Config

TAG_PREFIX = "refs/tags/"


class GitLookupError(Exception):
    """
    Error when looking up a requested git object.
    """


def repo_from_path(
    target: Path, *, search_parent: bool = True
) -> git.repository.Repository:
    flags = (
        git.enums.RepositoryOpenFlag.DEFAULT
        if search_parent
        else git.enums.RepositoryOpenFlag.NO_SEARCH
    )
    return git.repository.Repository(target.absolute(), flags=flags)


def get_tags(config: Config, repo: git.repository.Repository) -> list[str]:
    references = repo.listall_references()
    return [
        _parse_tag_reference(config, ref)
        for ref in references
        if ref.startswith(TAG_PREFIX + config.version_tag_prefix)
    ]


def _parse_tag_reference(config: Config, reference: str) -> str:
    return reference[len(TAG_PREFIX + config.version_tag_prefix) :]


def get_commit_for_tag(
    repo: git.repository.Repository,
    tag: str,
) -> git.Commit:
    return repo.lookup_reference(TAG_PREFIX + tag).peel(git.Commit)


def get_initial_commit(repo: git.repository.Repository) -> git.Commit:
    """
    Get the initial commit of the repository.
    """
    # Walk the repository to find the initial commit
    for commit in repo.walk(repo.head.target):
        if commit.parents == []:
            return commit
    raise GitLookupError("Could not find initial commit")


def get_submodule_commit(
    repo: git.repository.Repository,
    at_commit: git.Commit | None,
    submodule: git.repository.Repository,
) -> git.Commit | None:
    if not at_commit:
        return None

    # Get the tree at that commit
    tree = at_commit.tree

    # Find the submodule entry in the tree
    try:
        path_parts = Path(submodule.workdir).relative_to(repo.workdir).parts
        current_tree = tree

        for i, part in enumerate(path_parts):
            if i == len(path_parts) - 1:
                entry = current_tree[part]
                if entry.type_str != "commit":
                    raise ValueError(f"{submodule.workdir} is not a submodule")
                break
            else:
                entry = current_tree[part]
                if entry.type_str != "tree":
                    raise ValueError(f"Path component {part} is not a directory")
                current_tree = cast(git.Tree, repo.get(entry.id))
    except KeyError:
        # A newly added submodule has no previous release boundary.
        return None
    else:
        # A gitlink stores an object ID from the submodule's object database.
        return submodule[entry.id].peel(git.Commit)

    raise ValueError(f"Could not find submodule {submodule.workdir}")


def get_staged_submodule_commit(
    repo: git.repository.Repository, submodule: git.repository.Repository
) -> git.Commit | None:
    """Read the gitlink staged for release, excluding unstaged checkout changes."""
    path = Path(submodule.workdir).relative_to(repo.workdir).as_posix()
    try:
        entry = repo.index[path]
    except KeyError:
        return None
    if entry.mode != git.enums.FileMode.COMMIT:
        return None
    return submodule[entry.id].peel(git.Commit)


def get_commits_between_commits(
    repo: git.repository.Repository,
    old_commit: git.Commit | None,
    new_commit: git.Commit | None,
) -> Generator[git.Commit]:
    """
    Yield all commits between two commits, inclusive of the new commit but not
    the old commit.

    If the old commit is `None`, all ancestors, including the root, are included.
    If the new commit is `None`, HEAD will be used.
    """
    new_commit = new_commit or get_latest_commit(repo)
    if old_commit:
        if old_commit.id == new_commit.id:
            return
        if not repo.descendant_of(new_commit.id, old_commit.id):
            raise GitLookupError(
                f"Could not find commit {old_commit.id} in ancestors of {new_commit.id}; is {old_commit.id} on a different branch?"
            )

    # Exclude the entire released history, including ancestors reached through
    # another parent of a merge commit.
    walker = repo.walk(new_commit.id, git.enums.SortMode.TOPOLOGICAL)
    if old_commit:
        walker.hide(old_commit.id)
    yield from walker


def get_remote_url(
    repo: git.repository.Repository, remote_name: str = "origin"
) -> str | None:
    names = {remote.name for remote in repo.remotes}
    if remote_name not in names:
        return None
    return repo.remotes[remote_name].url


def get_latest_commit(repo: git.repository.Repository) -> git.Commit:
    return repo.revparse_single("HEAD").peel(git.Commit)
