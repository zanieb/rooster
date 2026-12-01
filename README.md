# Rooster

**This interface provided by this tool is unstable, we highly recommend pinning your version.**

## Usage

### Prepare a new release

Prepares a new release, which:

- Determines a new version number
- Generates a changelog entry for the release and adds to `CHANGELOG.md`
- Updates the version number in `pyproject.toml`

```
rooster release [<path>] [--bump major|minor|patch]
```

Use `--only-sections <name>` or `--without-sections <name>` to filter generated
changelog sections. Repeat either option for multiple sections. Changes are
assigned to the first matching configured section before filtering; the fallback
section can also be selected. `--without-sections` also accepts label names for
compatibility.

### Reserve patch releases for bug fixes

To default to a minor release and select a patch release only when every
included pull request has the `bug` label, add these settings to `pyproject.toml`.

```toml
[tool.rooster]
default-bump-type = "minor"
patch-labels = ["bug"]
```

Rooster applies the label filters for the project and its submodules before
checking for a patch release. If you list multiple patch labels, each pull
request must have at least one of them. A match on `major-labels` or
`minor-labels` takes precedence. Use `--bump` or `--version` to override
label detection.

### Rebased pull requests

GitHub can associate rebased commits with the pull request that integrated a
release branch instead of their original pull requests. Rooster uses the
`(#123)` suffix in a commit's subject to recover the original merged pull
request when its merge-commit subject matches. If GitHub no longer supplies the
merge commit, the pull request's title and number must match instead. This also
works when GitHub returns no associated pull request. No special labels are
required.

The recovered pull request supplies the changelog entry and version-bump labels;
normal label filtering still applies. References elsewhere in the commit message
are not used.

If some commits in an expanded pull request cannot be resolved, Rooster retains
their associated pull request and prints a warning. Review those commits when
preparing the changelog, especially if the associated pull request is excluded
by an ignored label.

Commits without an associated or recoverable pull request are omitted from the
generated changelog. Rooster warns with their commit IDs, including local commits
that are unavailable on GitHub, so those changes can be reviewed separately.

### Caching

Rooster caches responses from the GitHub GraphQL API in `$PWD/.cache`. You may disable this behavior with `ROOSTER_NO_CACHE=1`.

GraphQL requests allow 10 seconds to connect and 30 seconds of inactivity while
reading or writing. Transient network failures are retried up to five times.

## Development

Rooster supports Python 3.14 and newer. The development environment defaults to Python 3.15.

Install [uv](https://docs.astral.sh/uv/) 0.13 or later and sync the locked dependencies:

```sh
uv sync --locked
```

Run the checks and tests with the locked development tools.

```sh
uv run --locked ruff check
uv run --locked ruff format --check
uv check --locked
uv run --locked pytest tests
```
