"""Rewrites the history of a fresh clone of a legacy Sirius repo for the import into the monorepo.

Called by sync-legacy-repos.sh, once per legacy repo and sync. Runs git-filter-repo with the
fixed settings of the import:

* every path moves below the given subdirectory,
* bare PR references in messages are qualified with the legacy repo (see PR_REFERENCE_RE),
* commit hashes quoted in messages are translated to the new IDs, but only where the quoted
  commit is an ancestor of the quoting commit (see below).

Why only ancestors: git-filter-repo's built-in hash translation only knows commits it has
already processed, so its result depends on the processing order. That order can change when
a side branch is merged later, which would give an already imported commit a new ID. Ancestors
are always processed first and the set of a commit's ancestors never changes, so translating
only those is deterministic by construction. Quotes of other commits keep the legacy hash,
which still resolves in the legacy repo.

Usage: python3 -I rewrite-legacy-history.py <clone-dir> <subdirectory>

verify-legacy-history.py imports this file to check the result against the same rules.
"""

import importlib.metadata
import os
import re
import subprocess
import sys
import tempfile

# The git-filter-repo version this script and all imports are tied to. It uses internals of
# git-filter-repo, and any other version might rewrite differently.
EXPECTED_FILTER_REPO_VERSION = "2.47.0"

# What git-filter-repo itself considers a quoted commit hash.
HASH_RE = re.compile(rb"\b[0-9a-f]{7,40}\b")

# The organization all legacy repos belong to.
GITHUB_ORG = "scireum"

# A bare PR or issue reference such as "#123" in a legacy commit message.
#
# It refers to a PR or issue of that legacy repo. In the monorepo, GitHub would link it to the
# monorepo's own #123, so it is qualified as "scireum/<repo>#123". Not matched: already qualified
# references ("scireum/sirius-web#1797", "sirius-kernel#423"), Unicode standards ("UAX #29",
# "UTS #51"), number formats ("#,##0.00") and colour codes with six digits ("#646464").
PR_REFERENCE_RE = re.compile(rb"(?<![\w/#])(?<!UAX )(?<!UTS )#([0-9]{1,5})\b")


def pr_reference_replacement(repo):
    """Builds the replacement for PR_REFERENCE_RE, which qualifies the reference with the given repo."""
    return f"{GITHUB_ORG}/{repo}#".encode() + rb"\1"


def qualify_pr_references(message, repo):
    """Qualifies the bare PR references in the given message exactly as the rewrite does."""
    return PR_REFERENCE_RE.sub(pr_reference_replacement(repo), message)


def git(repo, *args):
    """Runs git in the given repo and returns its stdout as bytes."""
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, check=True).stdout


def is_ancestor(repo, ancestor, descendant):
    """Determines whether the first commit is a proper ancestor of the second one."""
    if ancestor == descendant:
        return False
    return subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", ancestor, descendant]).returncode == 0


def ancestor_quotes(repo):
    """Finds the commit hashes quoted in commit messages that may be translated.

    Returns a dict from the full hash of each quoting commit to a dict from each quoted hash, as
    written in the message, to the full hash of the quoted commit. A quote is included only if
    exactly one ancestor of the quoting commit starts with it, which never changes over time.
    """
    log = git(repo, "log", "--format=%H%x00%B%x01", "HEAD")
    quotes = {}
    for entry in log.split(b"\x01"):
        entry = entry.strip(b"\n")
        if b"\x00" not in entry:
            continue
        quoting, message = entry.split(b"\x00", 1)
        for quoted in set(HASH_RE.findall(message)):
            candidates = subprocess.run(["git", "-C", repo, "rev-parse", "--disambiguate=" + quoted.decode()],
                                        capture_output=True).stdout.split()
            ancestors = [c for c in candidates
                         if git(repo, "cat-file", "-t", c.decode()).strip() == b"commit"
                         and is_ancestor(repo, c.decode(), quoting.decode())]
            if len(ancestors) == 1:
                quotes.setdefault(quoting, {})[quoted] = ancestors[0]
    return quotes


def main():
    import git_filter_repo as fr

    clone, subdirectory = sys.argv[1:3]

    version = importlib.metadata.version("git-filter-repo")
    if version != EXPECTED_FILTER_REPO_VERSION:
        sys.exit(f"git-filter-repo is {version}, expected {EXPECTED_FILTER_REPO_VERSION}")

    quotes = ancestor_quotes(clone)
    print(f"Translating {sum(len(q) for q in quotes.values())} quoted ancestor hashes")

    repo_filter = None

    def translate_quotes(commit, _metadata):
        """Replaces the quoted ancestor hashes in the commit's message with their new IDs."""
        translations = quotes.get(commit.original_id)
        if not translations:
            return

        def replace(match):
            quoted = match.group(0)
            if quoted not in translations:
                return quoted
            new_hash = repo_filter._get_rename(translations[quoted])
            if new_hash is None:
                raise RuntimeError(f"ancestor {translations[quoted]} of {commit.original_id} was not processed yet")
            return new_hash[:len(quoted)]

        commit.message = HASH_RE.sub(replace, commit.message)

    # git-filter-repo applies these rules with the same re.sub as qualify_pr_references.
    rules = tempfile.NamedTemporaryFile(prefix="sirius-rules.", delete=False)
    rules.write(b"regex:" + PR_REFERENCE_RE.pattern + b"==>" + pr_reference_replacement(subdirectory) + b"\n")
    rules.close()

    # --force: the clone was just made by the caller; a dry-run reset makes it look "not fresh".
    # --preserve-commit-hashes: replaced by the ancestor-only translation above.
    args = fr.FilteringOptions.parse_args(["--quiet", "--force",
                                           "--to-subdirectory-filter", subdirectory,
                                           "--replace-message", rules.name,
                                           "--preserve-commit-hashes"])
    os.chdir(clone)
    repo_filter = fr.RepoFilter(args, commit_callback=translate_quotes)
    try:
        repo_filter.run()
    finally:
        os.unlink(rules.name)


if __name__ == "__main__":
    main()
