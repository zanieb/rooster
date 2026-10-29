import dataclasses
import functools
import os
import re
import shutil
import subprocess
import sys
import textwrap
from collections.abc import Iterator, Sequence
from typing import Protocol, Self
from urllib.parse import unquote, urlsplit

import httpx2

from rooster._cache import cached_graphql_client

NUMBER_REGEX = re.compile(r"\(#([1-9][0-9]*)\)\s*$")


class Commit(Protocol):
    @property
    def id(self) -> object: ...


@dataclasses.dataclass(frozen=True, unsafe_hash=True)
class PullRequest:
    title: str
    number: int
    labels: frozenset[str]
    author: str
    repo_name: str
    repo_owner: str
    url: str

    def __lt__(self, other):
        return self.number < other.number

    def with_title(self, title: str) -> Self:
        return dataclasses.replace(self, title=title)


@dataclasses.dataclass(frozen=True, unsafe_hash=True)
class Release:
    id: str
    name: str
    tag: str
    body: str
    draft: bool
    prerelease: bool


class GitHubGraphQLError(RuntimeError):
    def __init__(self, errors: list[dict]):
        self.errors = errors
        super().__init__(f"GraphQL server responded with error: {errors}")


@functools.cache
def get_github_token() -> str:
    """
    Retrieve the current GitHub token from the environment or the `gh` CLI.

    This function is cached and should only run once invocation of `rooster`.
    """
    if "GITHUB_TOKEN" in os.environ:
        return os.environ["GITHUB_TOKEN"]
    if "GH_TOKEN" in os.environ:
        return os.environ["GH_TOKEN"]

    if not shutil.which("gh"):
        raise RuntimeError("Provide GITHUB_TOKEN or GH_TOKEN, or install the gh CLI")

    result = subprocess.run(
        ["gh", "auth", "token", "--hostname", "github.com"],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError("Failed to retrieve a GitHub token using gh auth token")
    token = result.stdout.decode().strip()
    if not token:
        raise RuntimeError("The gh CLI returned an empty GitHub token")
    return token


def _graphql(client: httpx2.Client, query: str, variables: dict[str, object]):
    """
    Perform a GitHub GraphQL request.
    """
    github_token = get_github_token()

    response = (
        client.post(
            "https://api.github.com/graphql",
            json={"query": query, "variables": variables},
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {github_token}",
            },
        )
        .raise_for_status()
        .json()
    )
    if errors := response.get("errors"):
        raise GitHubGraphQLError(errors)
    return response


def parse_remote_url(remote_url: str) -> tuple[str, str]:
    """
    Parse a Git remote URL into owner and repository components.
    """
    if remote_url.lower().startswith("git@github.com:"):
        remote_url = "ssh://git@github.com/" + remote_url.split(":", 1)[1]
    message = "Expected a GitHub remote URL with an owner and repository"
    try:
        parsed = urlsplit(remote_url)
        host = parsed.hostname
    except ValueError:
        raise ValueError(message) from None
    valid_host = host == "github.com" or (
        host == "ssh.github.com" and parsed.scheme == "ssh"
    )
    parts = parsed.path.strip("/").split("/")
    if (
        parsed.scheme not in {"https", "http", "ssh", "git"}
        or not valid_host
        or parsed.query
        or parsed.fragment
        or len(parts) != 2
    ):
        raise ValueError(message)
    owner, repo = (unquote(part) for part in parts)
    repo = repo.removesuffix(".git")
    if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in (owner, repo)):
        raise ValueError(message)
    if owner in {".", ".."} or repo in {".", ".."}:
        raise ValueError(message)
    return owner, repo


def get_pull_requests_for_commits(
    owner, repo_name, commits: Sequence[Commit]
) -> list[PullRequest]:
    """
    Retrieve the corresponding pull requests for a list of commits.

    Pull requests are retrieved in bulk, but GitHub enforces a page size of ~100 items
    so multiple HTTP requests may be made to retrieve all pull requests.

    This method [caches](`rooster._cache`) responses from GitHub to disk to avoid
    excessive requests on repeated invocations of `rooster`.
    """
    if not commits:
        return []

    pull_requests = []
    referenced_pull_requests: dict[tuple[int, str], PullRequest | None] = {}
    expanded_pull_requests: set[int] = set()
    unresolved_commits: list[tuple[str, PullRequest]] = []
    remaining_commits = {str(commit.id) for commit in commits}

    # Note we use `first: 10` on `history` because GitHub can otherwise
    # encounter an internal timeout and return a 502
    query = textwrap.dedent(
        """
        query associatedPullRequest(
            $repo: String!, $owner: String!, $commit: String!, $after: String
        ) {
            repository(name: $repo, owner: $owner) {
                commit: object(expression: $commit) {
                    ... on Commit {
                        id
                        history(first: 10, after: $after) {
                            nodes {
                                oid
                                message
                                associatedPullRequests(first: 1) {
                                    edges {
                                        node {
                                            title
                                            number
                                            url
                                            author {
                                                login
                                            }
                                            labels(first: 100) {
                                                edges {
                                                    node {
                                                        name
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                            pageInfo {
                                hasNextPage
                                endCursor
                            }
                        }
                    }
                }
            }
        }
        """
    )

    def history_pages(client: httpx2.Client) -> Iterator[list[dict]]:
        # An unpublished merge can leave requested commits on multiple published branches.
        for start_commit in commits:
            start_id = str(start_commit.id)
            if start_id not in remaining_commits:
                continue

            cursor = None
            while remaining_commits:
                response = _graphql(
                    client,
                    query,
                    variables={
                        "owner": owner,
                        "repo": repo_name,
                        "commit": start_id,
                        "after": cursor,
                    },
                )
                remote_commit = response["data"]["repository"]["commit"]
                if not remote_commit:
                    if cursor is None:
                        remaining_commits.discard(start_id)
                        print(
                            f"warning: commit {start_id} is not available on GitHub "
                            f"in {owner}/{repo_name}; it will be omitted from the changelog.",
                            file=sys.stderr,
                        )
                    break

                history = remote_commit["history"]
                unresolved_count = len(remaining_commits)
                yield history["nodes"]
                # A page without a requested commit can be part of already released history.
                # Try the next unresolved SHA directly instead of scanning older pages.
                if len(remaining_commits) == unresolved_count:
                    break
                if not history["pageInfo"]["hasNextPage"]:
                    break
                cursor = history["pageInfo"]["endCursor"]

    with cached_graphql_client() as client:
        for response_commits in history_pages(client):
            for commit in response_commits:
                if commit["oid"] not in remaining_commits:
                    continue
                remaining_commits.remove(commit["oid"])

                associated = next(
                    (
                        item["node"]
                        for item in commit["associatedPullRequests"]["edges"]
                        if item["node"]
                    ),
                    None,
                )
                pull_request = (
                    _pull_request_from_node(associated, owner, repo_name)
                    if associated
                    else None
                )

                # A rebase can associate a squash commit with the PR that
                # integrated its branch. The subject still identifies the
                # original PR; references in the body may describe other work.
                subject = commit["message"].partition("\n")[0]
                match = NUMBER_REGEX.search(subject)
                if match:
                    number = int(match[1])
                    if pull_request and pull_request.number == number:
                        pull_requests.append(pull_request)
                        continue
                    reference = (number, subject)
                    if reference not in referenced_pull_requests:
                        referenced_pull_requests[reference] = (
                            get_pull_request_by_number(
                                client, owner, repo_name, number, subject
                            )
                        )
                    original = referenced_pull_requests[reference]
                    if original:
                        pull_requests.append(original)
                        if pull_request:
                            expanded_pull_requests.add(pull_request.number)
                        continue
                    print(
                        f"warning: could not match commit {commit['oid']} to merged "
                        f"pull request #{number} in {owner}/{repo_name}.",
                        file=sys.stderr,
                    )

                if pull_request:
                    pull_requests.append(pull_request)
                    if not match:
                        unresolved_commits.append((commit["oid"], pull_request))
                elif not match:
                    print(
                        f"warning: no pull request found for commit {commit['oid']} "
                        f"in {owner}/{repo_name}; it will be omitted from the changelog.",
                        file=sys.stderr,
                    )

    for commit_id in sorted(remaining_commits):
        print(
            f"warning: commit {commit_id} was not found in GitHub history for "
            f"{owner}/{repo_name}; it will be omitted from the changelog.",
            file=sys.stderr,
        )

    for commit_id, pull_request in unresolved_commits:
        if pull_request.number in expanded_pull_requests:
            print(
                f"warning: could not identify the original pull request for "
                f"commit {commit_id}; using {pull_request.url}. "
                "Check this commit when reviewing the changelog.",
                file=sys.stderr,
            )

    return pull_requests


def _pull_request_from_node(node: dict, owner: str, repo_name: str) -> PullRequest:
    return PullRequest(
        title=node["title"],
        number=node["number"],
        labels=frozenset(edge["node"]["name"] for edge in node["labels"]["edges"]),
        author=node["author"]["login"] if node["author"] else "ghost",
        repo_name=repo_name,
        repo_owner=owner,
        url=node["url"],
    )


def get_release(repo_org: str, repo_name: str, tag_name: str) -> Release | None:
    github_token = get_github_token()
    try:
        release = (
            httpx2.get(
                f"https://api.github.com/repos/{repo_org}/{repo_name}/releases/tags/{tag_name}",
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {github_token}",
                },
            )
            .raise_for_status()
            .json()
        )
    except httpx2.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None
        raise

    return Release(
        id=release["id"],
        name=release["name"],
        tag=release["tag_name"],
        body=release["body"],
        draft=release["draft"],
        prerelease=release["prerelease"],
    )


def update_release_notes(
    repo_org: str, repo_name: str, release_id: str, content: str
) -> None:
    github_token = get_github_token()
    request = {"body": content}
    response = httpx2.patch(
        f"https://api.github.com/repos/{repo_org}/{repo_name}/releases/{release_id}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {github_token}",
        },
        json=request,
    )
    response.raise_for_status()


def get_pull_request_by_number(
    client: httpx2.Client, owner: str, repo_name: str, number: int, subject: str
) -> PullRequest | None:
    """
    Retrieve a merged pull request whose merge commit or title matches the subject.
    """
    query = textwrap.dedent(
        """
        query pullRequestByNumber($repo: String!, $owner: String!, $number: Int!) {
            repository(name: $repo, owner: $owner) {
                pullRequest(number: $number) {
                    title
                    number
                    url
                    merged
                    mergeCommit {
                        message
                    }
                    author {
                        login
                    }
                    labels(first: 100) {
                        edges {
                            node {
                                name
                            }
                        }
                    }
                }
            }
        }
        """
    )

    try:
        response = _graphql(
            client,
            query,
            variables={"owner": owner, "repo": repo_name, "number": number},
        )
    except GitHubGraphQLError as exc:
        if all(
            error.get("type") == "NOT_FOUND"
            and error.get("path") == ["repository", "pullRequest"]
            for error in exc.errors
        ):
            return None
        raise

    pull_request = response["data"]["repository"]["pullRequest"]
    if not pull_request or not pull_request["merged"]:
        return None
    merge_commit = pull_request["mergeCommit"]
    # GitHub may not resolve the merge commit of an older merged PR. Its title
    # still provides a check against references to unrelated pull requests.
    expected_subject = (
        merge_commit["message"].partition("\n")[0]
        if merge_commit
        else f"{pull_request['title']} (#{number})"
    )
    if expected_subject != subject:
        return None
    return _pull_request_from_node(pull_request, owner, repo_name)
