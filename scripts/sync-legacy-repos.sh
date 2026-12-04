#!/usr/bin/env bash
#
# Imports (first run) or syncs (every later run) the histories of the four legacy
# Sirius repositories into this monorepo, each one below its own subdirectory.
#
# How it works: every run clones the legacy repo fresh, rewrites its complete history
# with git-filter-repo, and merges the result. The rewrite is deterministic, so commits
# that were imported before come out with exactly the same IDs and git merges only the
# commits that are new since the previous run. Before merging, the script verifies this
# and aborts if a previously imported commit would be imported a second time.
#
# IMPORTANT: the rewrite settings (subdirectory here; message rules, hash translation and
# pinned git-filter-repo version in rewrite-legacy-history.py) must never change after the
# first import. Changing them changes every commit ID, and the next sync would import the
# whole history a second time.
#
# Usage: sync-legacy-repos.sh <monorepo-dir> [repo ...]
#
# Environment:
#   PYTHON       Python with git-filter-repo installed (default: python3)
#   WORK_DIR     directory for the clones, kept after the run; every run adds a new subdirectory
#                per repo (default: a temp dir, removed)
#   SIM_BEHIND   dry runs only: "repo=N ..." imports main~N (first parent) instead of main

set -euo pipefail

# The directory of this script, which also holds rewrite-legacy-history.py.
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# Legacy repos to import, in dependency order. Each lands in a subdirectory of the same name.
ALL_REPOS="sirius-kernel sirius-db sirius-web sirius-biz"

# The legacy repos' URLs, all on GitHub below the scireum organization.
GITHUB_ORG="scireum"

# Subject prefix of the merge commits made by this script; used to find the previous import.
SYNC_SUBJECT_PREFIX="Syncs"

# Prints an error message and exits.
fail() {
    echo "ERROR: $*" >&2
    exit 1
}

# Prints the number of first-parent commits to step back for the given repo (dry runs only).
behind_for() {
    local entry
    for entry in ${SIM_BEHIND:-}; do
        if [ "${entry%%=*}" = "$1" ]; then
            echo "${entry#*=}"
            return
        fi
    done
    echo 0
}

# Prints the legacy commit that the most recent sync of the given repo merged, if there was one.
previous_import() {
    local merge
    merge="$(git -C "$TARGET" log --merges --format=%H -1 \
        --grep="^$SYNC_SUBJECT_PREFIX $1 history up to " HEAD)"
    if [ -n "$merge" ]; then
        git -C "$TARGET" rev-parse "$merge^2"
    fi
}

[ $# -ge 1 ] || fail "usage: $0 <monorepo-dir> [repo ...]"
# Physical paths (pwd -P), so that symlinks cannot hide that WORK_DIR overlaps the target.
TARGET="$(cd "$1" && pwd -P)"
shift
REPOS="${*:-$ALL_REPOS}"
PYTHON="${PYTHON:-python3}"

for repo in $REPOS; do
    case " $ALL_REPOS " in
        *" $repo "*) ;;
        *) fail "unknown repo '$repo', expected one of: $ALL_REPOS" ;;
    esac
done

git -C "$TARGET" rev-parse --verify --quiet HEAD > /dev/null \
    || fail "$TARGET has no commits yet; the sync merges into an existing branch"
[ -z "$(git -C "$TARGET" status --porcelain)" ] \
    || fail "$TARGET has uncommitted changes"

if [ -n "${WORK_DIR:-}" ]; then
    mkdir -p "$WORK_DIR"
    WORK_DIR="$(cd "$WORK_DIR" && pwd -P)"
    # Clones inside the target would end up in its working tree. ${x%/}/ also handles WORK_DIR=/.
    case "${WORK_DIR%/}/" in
        "${TARGET%/}/"*) fail "WORK_DIR must not be inside $TARGET" ;;
    esac
    case "${TARGET%/}/" in
        "${WORK_DIR%/}/"*) fail "WORK_DIR must not contain $TARGET" ;;
    esac
else
    WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/sirius-sync.XXXXXX")"
    trap 'rm -rf "$WORK_DIR"' EXIT
fi

for repo in $REPOS; do
    # A new directory per clone, so that the script never deletes or reuses anything it did not create.
    clone="$(mktemp -d "$WORK_DIR/$repo.XXXXXX")"

    echo "### $repo: cloning"
    git clone --quiet --no-tags --single-branch --branch main \
        "https://github.com/$GITHUB_ORG/$repo.git" "$clone"

    behind="$(behind_for "$repo")"
    if [ "$behind" != "0" ]; then
        echo "### $repo: SIMULATION, stepping back $behind first-parent commits"
        git -C "$clone" reset --quiet --hard "HEAD~$behind"
    fi
    source_tip="$(git -C "$clone" rev-parse --short=10 HEAD)"

    echo "### $repo: rewriting history into $repo/"
    # -I: ignore PYTHONPATH and user site packages, so that only the pinned git-filter-repo is used.
    "$PYTHON" -I "$SCRIPT_DIR/rewrite-legacy-history.py" "$clone" "$repo"

    git -C "$TARGET" fetch --quiet --no-tags "$clone" "+main:refs/legacy/$repo"
    new_tip="$(git -C "$TARGET" rev-parse "refs/legacy/$repo")"

    previous="$(previous_import "$repo")"
    if [ -n "$previous" ] && ! git -C "$TARGET" merge-base --is-ancestor "$previous" "$new_tip"; then
        fail "$repo: the previously imported commit $previous is not part of the new rewrite." \
            "The rewrite is no longer deterministic or main was force-pushed in $repo;" \
            "merging would import its history a second time. $repo was not merged;" \
            "repos listed before it in this run may already have been merged."
    fi

    if git -C "$TARGET" merge-base --is-ancestor "$new_tip" HEAD; then
        echo "### $repo: already up to date"
        continue
    fi

    echo "### $repo: merging"
    git -C "$TARGET" merge --no-ff --allow-unrelated-histories --no-edit \
        -m "$SYNC_SUBJECT_PREFIX $repo history up to $source_tip 🔄" \
        -m "Merges the rewritten history of $GITHUB_ORG/$repo (main at $source_tip) into $repo/." \
        "$new_tip"
done
