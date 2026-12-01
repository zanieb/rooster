import subprocess
import tomllib

import pytest
import typer

from rooster._cli import release
from rooster._config import BumpType
from rooster._github import PullRequest
from rooster._testing import empty_commit, git_directory
from tests.test_git import commit, git


def project_with_change(directory, github_api, *, labels=(), config=""):
    (directory / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "1.2.3"\n' + config
    )
    subprocess.check_call(
        ["git", "remote", "add", "origin", "https://github.com/owner/repo"],
        cwd=directory,
    )
    empty_commit(directory, "Released")
    subprocess.check_call(["git", "tag", "1.2.3"], cwd=directory)
    empty_commit(directory, "Change 1 (#1)")
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=directory, text=True
    ).strip()
    github_api.commit(
        "Change 1 (#1)", github_api.pull_request(1, labels=labels), oid=head
    )


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        (("breaking", "feature"), "2.0.0"),
        (("breaking",), "2.0.0"),
        (("feature",), "1.3.0"),
        (("fix",), "1.2.4"),
    ],
)
def test_largest_label_bump_wins(git_directory, github_api, labels, expected, capsys):
    project_with_change(git_directory, github_api, labels=labels)

    release(directory=git_directory, update_version_files=False)

    assert f"Using new version {expected}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("other_labels", "expected_version"),
    [
        (("bug",), "1.2.4"),
        (("fix", "cli"), "1.2.4"),
        (("internal",), "1.2.4"),
        (("cli",), "1.3.0"),
        ((), "1.3.0"),
        (("bug", "feature"), "1.3.0"),
        (("bug", "breaking"), "2.0.0"),
    ],
)
def test_patch_labels(git_directory, github_api, other_labels, expected_version):
    project_with_change(
        git_directory,
        github_api,
        labels=("bug",),
        config="""
[tool.rooster]
default-bump-type = "minor"
patch-labels = ["bug", "fix"]
ignore-labels = ["internal"]
""",
    )
    change = commit(git_directory, "Change 2 (#2)")
    github_api.commit(
        change.message,
        github_api.pull_request(2, labels=other_labels),
        oid=str(change.id),
    )

    release(directory=git_directory, update_version_files=False)

    assert f"## {expected_version}" in (git_directory / "CHANGELOG.md").read_text()


@pytest.mark.parametrize(
    "config",
    [
        "",
        '[tool.rooster]\nversion-files = ["pyproject.toml"]\n',
        '[tool.rooster]\nversion-files = [{path = "pyproject.toml", format = "toml", field = "project.version"}]\n',
    ],
)
def test_version_files_are_relative_to_project(
    git_directory, github_api, monkeypatch, config
):
    project_with_change(git_directory, github_api, config=config)
    caller = git_directory / "caller"
    caller.mkdir()
    unrelated = caller / "pyproject.toml"
    unrelated.write_text('[project]\nversion = "1.2.3"\n')
    monkeypatch.chdir(caller)

    release(directory=git_directory)

    project = tomllib.loads((git_directory / "pyproject.toml").read_text())
    assert project["project"]["version"] == "1.2.4"
    assert tomllib.loads(unrelated.read_text())["project"]["version"] == "1.2.3"


@pytest.mark.parametrize("cargo_version", ["1.2.3+ABC-007", "1.2.3+abc.7"])
def test_cargo_versions_keep_their_spelling_across_releases(
    git_directory, github_api, cargo_version
):
    project_with_change(
        git_directory,
        github_api,
        config=(
            '[tool.rooster]\nversion-format = "cargo"\nversion-tag-prefix = "release/"\n'
            'version-files = ["pyproject.toml", "Cargo.toml"]\n'
        ),
    )
    git(git_directory, "tag", "-d", "1.2.3")
    git(git_directory, "tag", "release/1.2.3+ABC-007", "HEAD^")
    project = git_directory / "pyproject.toml"
    project.write_text(project.read_text().replace('"1.2.3"', '"1.2.3+abc.7"'))
    cargo = git_directory / "Cargo.toml"
    cargo.write_text(f'[package]\nversion = "{cargo_version}"\n')
    changelog = git_directory / "CHANGELOG.md"

    release(directory=git_directory, version="1.2.4+XYZ-008")

    assert tomllib.loads(project.read_text())["project"]["version"] == "1.2.4+xyz.8"
    assert tomllib.loads(cargo.read_text())["package"]["version"] == "1.2.4+XYZ-008"
    assert "## 1.2.4+XYZ-008" in changelog.read_text()

    git(git_directory, "tag", "release/1.2.4+XYZ-008")
    new_commit = commit(git_directory, "Change 2 (#2)")
    github_api.commit(
        "Change 2 (#2)", github_api.pull_request(2), oid=str(new_commit.id)
    )
    release(directory=git_directory)

    assert tomllib.loads(project.read_text())["project"]["version"] == "1.2.5"
    assert tomllib.loads(cargo.read_text())["package"]["version"] == "1.2.5"
    assert "## 1.2.5" in changelog.read_text()


def test_first_release_includes_the_root_commit(git_directory, github_api, capsys):
    subprocess.check_call(
        ["git", "remote", "add", "origin", "https://github.com/owner/repo"],
        cwd=git_directory,
    )
    commits = []
    for number in [1, 2]:
        empty_commit(git_directory, f"Change {number} (#{number})")
        commits.append(
            subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=git_directory, text=True
            ).strip()
        )
    for number, oid in reversed(list(enumerate(commits, start=1))):
        github_api.commit(
            f"Change {number} (#{number})", github_api.pull_request(number), oid=oid
        )

    release(directory=git_directory, update_version_files=False)

    assert "Found 2 commits in the project" in capsys.readouterr().out
    changelog = (git_directory / "CHANGELOG.md").read_text()
    assert "[#1]" in changelog
    assert "[#2]" in changelog


@pytest.mark.parametrize("stage_update", [False, True])
def test_release_uses_staged_submodule_revision(
    git_directory, github_api, monkeypatch, stage_update
):
    project_with_change(
        git_directory,
        github_api,
        config='[tool.rooster]\nsubmodules = ["vendor/dep"]\n',
    )
    path = git_directory / "vendor" / "dep"
    path.mkdir(parents=True)
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Test User")
    git(path, "config", "user.email", "test@example.com")
    git(path, "remote", "add", "origin", "https://github.com/owner/dep")
    included = commit(path, "Included")
    git(
        git_directory,
        "update-index",
        "--add",
        "--cacheinfo",
        f"160000,{included.id},vendor/dep",
    )
    commit(git_directory, "Record submodule")
    expected = [included.id]
    if stage_update:
        staged = commit(path, "Staged update")
        git(git_directory, "add", "vendor/dep")
        expected.insert(0, staged.id)
    commit(path, "Not included")
    calls = {}

    def collect(owner, name, commits):
        calls[name] = [c.id for c in commits]
        return [
            PullRequest(
                "Change",
                1,
                frozenset(),
                "author",
                name,
                owner,
                f"https://github.com/{owner}/{name}/pull/1",
            )
        ]

    monkeypatch.setattr("rooster._cli.get_pull_requests_for_commits", collect)

    release(directory=git_directory, update_version_files=False)

    assert calls["dep"] == expected


def test_uninitialized_submodule_reports_how_to_initialize(
    git_directory, github_api, capsys
):
    project_with_change(
        git_directory,
        github_api,
        config='[tool.rooster]\nsubmodules = ["vendor/dep"]\n',
    )
    (git_directory / "vendor" / "dep").mkdir(parents=True)

    with pytest.raises(typer.Exit) as exc:
        release(directory=git_directory, update_version_files=False)

    assert exc.value.exit_code == 1
    assert "Could not open submodule `vendor/dep`" in capsys.readouterr().err


def test_rebased_breaking_change_bumps_minor_version(git_directory, github_api, capsys):
    (git_directory / "pyproject.toml").write_text(
        """
[tool.rooster]
major-labels = []
minor-labels = ["breaking"]
ignore-labels = ["release"]
"""
    )
    subprocess.check_call(
        ["git", "remote", "add", "origin", "https://github.com/owner/repo"],
        cwd=git_directory,
    )
    empty_commit(git_directory, "Previous release")
    subprocess.check_call(["git", "tag", "0.16.10"], cwd=git_directory)
    empty_commit(git_directory, "Change 1 (#1)")
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=git_directory, text=True
    ).strip()
    umbrella = github_api.pull_request(10, labels=("breaking", "release"))
    github_api.pull_request(1, labels=("breaking",))
    github_api.commit("Change 1 (#1)", umbrella, oid=head)

    release(
        directory=git_directory,
        update_version_files=False,
        only_sections=[],
        without_sections=[],
    )

    assert "Using new version 0.17.0" in capsys.readouterr().out
    changelog = (git_directory / "CHANGELOG.md").read_text()
    assert "## 0.17.0" in changelog
    assert "[#1](https://github.com/owner/repo/pull/1)" in changelog
    assert "[#10]" not in changelog


@pytest.mark.parametrize("bump", [None, BumpType.patch])
def test_automatic_release_checks_version_tags_on_other_branches(
    git_directory, github_api, capsys, monkeypatch, bump
):
    monkeypatch.chdir(git_directory)
    project = git_directory / "pyproject.toml"
    project.write_text(
        '[project]\nname = "example"\nversion = "1.2.3"\n'
        '[tool.rooster]\nversion-tag-prefix = "release/"\n'
    )
    git(git_directory, "remote", "add", "origin", "https://github.com/owner/repo")
    commit(git_directory, "Shared release")
    git(git_directory, "tag", "release/1.2.3")
    git(git_directory, "switch", "-c", "maintenance")
    commit(git_directory, "Maintenance release")
    git(git_directory, "tag", "release/1.2.04")
    git(git_directory, "switch", "main")
    change = commit(git_directory, "Change 1 (#1)")
    github_api.commit("Change 1 (#1)", github_api.pull_request(1), oid=str(change.id))
    original_project = project.read_text()
    changelog = git_directory / "CHANGELOG.md"
    original_changelog = "# Changelog\n\n## 1.2.3\n\nPrevious release.\n"
    changelog.write_text(original_changelog)

    with pytest.raises(typer.Exit) as exc:
        release(directory=git_directory, bump=bump)

    assert exc.value.exit_code == 1
    output = capsys.readouterr()
    assert "Found last version 1.2.3" in output.out
    assert "Calculated version 1.2.4 already has tag `release/1.2.04`" in output.err
    assert project.read_text() == original_project
    assert changelog.read_text() == original_changelog

    release(directory=git_directory, version="1.2.4")

    assert 'version = "1.2.4"' in project.read_text()
    assert "## 1.2.4" in changelog.read_text()
