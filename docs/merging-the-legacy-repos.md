# Merging the legacy Sirius repositories

This repository unites the four libraries that used to live in their own repositories:
[sirius-kernel](https://github.com/scireum/sirius-kernel), [sirius-db](https://github.com/scireum/sirius-db),
[sirius-web](https://github.com/scireum/sirius-web) and [sirius-biz](https://github.com/scireum/sirius-biz).
This document records how they were merged, why, and how to run the sync until the cutover.

## Decisions

### One repository, four modules, one version

Each legacy repository becomes a Maven module in a subdirectory of the same name. The modules keep their
artifact IDs (`com.scireum:sirius-kernel`, …), and all of them share one version. In addition, a `sirius`
artifact depends on all four, so that products can pull in everything with a single dependency.

Why not one single jar: the modules keep separate test setups (each has its own `test.conf` and Docker
environment), the compiler keeps enforcing the module boundaries, and products can switch to the new
version without changing their dependency coordinates.

### Version numbers continue above all legacy versions

The last legacy versions were roughly kernel 56, db 72, web 114 and biz 141 (December 2026). Because the
artifact IDs stay the same, the new version must be higher than all of them. Otherwise Maven and Dependabot
would consider the old releases newer. The first version is planned to be 150.0.0 (not final yet).

### History is preserved by rewriting it into the subdirectories

Every legacy history is rewritten with [git-filter-repo](https://github.com/newren/git-filter-repo) so that
its files live below the module's subdirectory from the very first commit on. As a result, `git log`,
`git blame` and GitHub's history view work on `sirius-kernel/src/...` back to 2014 without `--follow`.

Consequences:

* Commits get new IDs. The old IDs remain valid in the legacy repositories, which stay available read-only.
* A bare PR or issue reference such as `#670` is rewritten to `scireum/sirius-kernel#670`. Otherwise GitHub
  would link it to an unrelated PR of this repository. Not rewritten: references that are already
  qualified, Unicode standards (`UAX #29`), number formats (`#,##0.00`) and six-digit colour codes.
  None of the legacy messages uses a closing keyword such as "Fixes #12", so the rewritten references
  cannot close anything. Pushing them will, however, add "referenced in commit" entries to the legacy PRs.
* A commit hash quoted in a message ("This reverts commit …", "cherry picked from commit …") is rewritten
  to the new ID if the quoted commit is an ancestor of the quoting one. That covers 113 of the 140 quotes
  that refer to a commit of the same repo. The others keep the legacy hash, which still resolves in the
  legacy repository. Translating them as well would make the rewrite depend on the order in which commits
  are processed, which can change when a side branch is merged later.
* Commit signatures of legacy commits are dropped, because `git fast-export`, which git-filter-repo uses,
  strips them by default.
* Legacy tags are not imported. They collide across the repositories, and pushing them here would trigger
  the release workflows. They remain in the legacy repositories.

### Rolling sync instead of a code freeze

Work continues in the legacy repositories until the cutover.
[`sync-legacy-repos.sh`](../scripts/sync-legacy-repos.sh) can be run at any time: it clones each legacy
repository fresh, rewrites it again with [`rewrite-legacy-history.py`](../scripts/rewrite-legacy-history.py)
and merges it. The rewrite is deterministic, so commits that were already imported keep their IDs and only
the new ones are merged. Before merging, the script checks this: if the commit imported by the previous sync
is not part of the new rewrite, it aborts instead of importing the history a second time.

The rewrite settings (subdirectory, message rules, hash translation and the pinned git-filter-repo version)
**must never change** after the first import. Changing them changes every commit ID, and the guard would
block every later sync.

Until the cutover, this repository changes only the files around the code: the root POM, the parent and
internal dependencies in the module POMs, CI workflows and documentation. Source changes happen in the legacy
repositories and arrive via the sync.

The module POMs are the exception: they are changed here and in the legacy repositories, where Dependabot
bumps versions every week. Expect conflicts in them during syncs. When resolving, take the legacy side for
third-party dependency versions, and keep this repository's side for the parent, the version and the
dependencies between the modules.

### Repository settings the sync depends on

* Merge commits must stay allowed, and "Require linear history" must stay off.
* A sync is merged with "Create a merge commit" only. Squash or rebase merging rewrites the imported commits,
  and the next sync would import the whole history again.

## Running the sync

The rewrite requires git-filter-repo 2.47.0 and refuses to run with any other version. Install it into a
virtual environment, so that it cannot be replaced by an update:

```bash
python3 -m venv ~/.venvs/git-filter-repo
~/.venvs/git-filter-repo/bin/pip install git-filter-repo==2.47.0
```

Then sync on a branch made from an up-to-date `main`, with a clean working tree:

```bash
git switch main && git pull
git switch -c sync/$(date +%F)
PYTHON=~/.venvs/git-filter-repo/bin/python scripts/sync-legacy-repos.sh .
```

A single repository can be synced by naming it: `scripts/sync-legacy-repos.sh . sirius-biz`. If a merge
conflicts, the script stops; resolve the conflict, commit, and run the script again.

Before pushing, verify the result. [`verify-legacy-history.py`](../scripts/verify-legacy-history.py) compares
every imported commit with its original in a fresh clone of the legacy repo: content, author, committer, dates,
parents and message, where only the rewritten PR references and commit hashes may differ. It also checks that no
imported commit contains anything outside its subdirectory, and exits with an error if anything differs:

```bash
python3 scripts/verify-legacy-history.py .
```

Push the branch, open a pull request and merge it with "Create a merge commit". Rules:

* Only one person syncs at a time.
* Never rebase a sync branch, also not via `git pull --rebase`. If it becomes outdated, delete it and run the
  sync again on a fresh branch.

## Cutover

1. Release a last version of each legacy repository.
2. Set the legacy repositories to read-only.
3. Run the sync a final time.
4. Move open branches over. They must be rewritten together with `main` in a single run, so that their
   commits match the imported ones. The procedure still has to be written.
5. Remove the leftover per-module files (`.github/`, `.run/`, …) that are inactive in subdirectories.
6. Release the first version of this repository and point the legacy READMEs here.
