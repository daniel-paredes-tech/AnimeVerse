# Applying dependency updates

Dependabot (`.github/dependabot.yml`) opens pull requests every week to update the pinned
versions. They are **not merged as they are**: their commits are authored by
`dependabot[bot]`, and merging them would make the bot a contributor of the repository.
Instead, each update is reapplied as a normal commit of mine, checked, and merged through
my own pull request.

This is the routine, step by step. It is the same every week.

## 1. Review each Dependabot pull request

```bash
gh pr list --author app/dependabot --state open
gh pr view N            # which packages, from which version to which
gh pr checks N          # CI on the bot's branch
```

For each package, read its release notes or changelog between the two versions, looking
for breaking changes, deprecations and anything that touches how we use it. Decide:

| Situation | Decision |
|---|---|
| Patch or minor update, nothing relevant in the notes | Apply it |
| Something changes behaviour we rely on | Apply it with the code change it needs, or skip it and explain why |
| A major update | Apply it only after reading its migration guide; if it breaks a tool we depend on, close it and add an `ignore` rule to `dependabot.yml` with the reason (as for TypeScript 7) |

## 2. Reapply the accepted updates as my own commits

```bash
git switch main && git pull
git switch -c update-dependencies
git fetch origin pull/N/head:dependabot-N
git cherry-pick -n dependabot-N      # -n: take the changes, don't copy the bot's commit
git commit -m "Update the Python dependencies"
```

One commit per source (Python, web UI, GitHub Actions, Docker image) keeps each one easy
to revert. The message says what was updated, in plain words; it has no Dependabot
trailers.

If a cherry-pick conflicts (two bot pull requests changed the same lock file), take the
newer versions and regenerate the lock file (`npm install` in `web/`).

## 3. Install and run every check

```bash
.venv/bin/python -m pip install -e ".[dev]"
(cd web && npm ci)
docker compose up -d
scripts/check-all.sh
```

`scripts/check-all.sh` runs every check that CI runs and prints a summary. If one fails,
find out why before going on: read the package's notes again, fix our code if the new
version is right, or drop that update if it isn't.

## 4. Open the pull request, then close the bot's ones

```bash
git push -u origin update-dependencies
gh pr create --title "Update the dependencies" --body "..."
```

The description lists each package with its old and new version, anything notable from
the release notes, the checks that ran, and the Dependabot pull requests it replaces
("Replaces #5 and #6").

After CI is green and the pull request is merged, close each Dependabot pull request with a
comment pointing to it:

```bash
gh pr close N --comment "Applied in #M."
```

Finally, check that the bot did not become a contributor:

```bash
gh api repos/{owner}/{repo}/contributors --jq '.[].login'
```
