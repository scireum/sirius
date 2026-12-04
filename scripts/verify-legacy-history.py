"""Verifies that the imported history of each legacy Sirius repo matches its original, commit by commit.

For the most recent sync of each repo, this compares the imported commits with a fresh clone of the
legacy repo at the commit that sync imported. Every commit must match its original in:

* content: the original tree equals the tree of the repo's subdirectory,
* author, committer and both dates,
* parents: the commit graph is the same,
* message: it must equal the original with the PR references qualified by the same rule the
  rewrite uses, except that a quoted hash may be replaced by the new ID of exactly the commit
  it quoted,
* scope: no imported commit contains anything outside the repo's subdirectory.

Run it after every sync, before pushing. Exits with 1 if any difference is found.

Usage: python3 verify-legacy-history.py <monorepo-dir> [repo ...]

Environment:
  ORIGINALS_DIR  directory to keep the bare clones of the legacy repos in, reused by later runs
                 (default: a temp dir, removed)
"""

import importlib.util
import os
import subprocess
import sys
import tempfile

# Legacy repos; must match sync-legacy-repos.sh.
ALL_REPOS = ["sirius-kernel", "sirius-db", "sirius-web", "sirius-biz"]

# Fields per commit in the log output: hash, tree, parents, author, committer, then the message.
LOG_FORMAT = "%H%x00%T%x00%P%x00%an <%ae> %ad%x00%cn <%ce> %cd%x00%B%x01"

# How many differences to show per kind before only counting them.
MAX_SHOWN = 5


def load_rewrite():
    """Loads rewrite-legacy-history.py, so that messages are checked against the rules the rewrite uses."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rewrite-legacy-history.py")
    spec = importlib.util.spec_from_file_location("rewrite_legacy_history", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


REWRITE = load_rewrite()


def git(repo, *args, stdin=None):
    """Runs git in the given repo and returns its stdout as bytes."""
    return subprocess.run(["git", "-C", repo, *args], input=stdin, capture_output=True, check=True).stdout


def read_log(repo, tip):
    """Reads all commits reachable from the given tip, parents before children.

    Returns a list of dicts with the keys hash, tree, parents, author, committer and message.
    """
    log = git(repo, "log", "--topo-order", "--reverse", "--date=raw", "--format=" + LOG_FORMAT, tip)
    commits = []
    for entry in log.split(b"\x01"):
        entry = entry.lstrip(b"\n")
        if not entry:
            continue
        sha, tree, parents, author, committer, message = entry.split(b"\x00", 5)
        commits.append({"hash": sha, "tree": tree, "parents": parents.split(), "author": author,
                        "committer": committer, "message": message})
    return commits


def subdirectory_trees(repo, commits, subdirectory):
    """Looks up the tree of the given subdirectory in each of the given commits."""
    request = b"".join(c["hash"] + b":" + subdirectory.encode() + b"\n" for c in commits)
    return git(repo, "cat-file", "--batch-check=%(objectname)", stdin=request).split()


def root_entries(repo, commits):
    """Lists the names of the top-level entries of each of the given commits."""
    request = b"".join(c["tree"] + b"\n" for c in commits)
    output = git(repo, "cat-file", "--batch", stdin=request)
    result = []
    position = 0
    for _ in commits:
        header_end = output.index(b"\n", position)
        size = int(output[position:header_end].split()[2])
        data = output[header_end + 1:header_end + 1 + size]
        position = header_end + 1 + size + 1
        names = []
        offset = 0
        while offset < len(data):
            name_start = data.index(b" ", offset) + 1
            name_end = data.index(b"\x00", name_start)
            names.append(data[name_start:name_end])
            offset = name_end + 1 + 20
        result.append(names)
    return result


def message_matches(original, imported, repo, translate):
    """Determines whether an imported message is exactly what the rewrite makes of the original one.

    The original's PR references are qualified with the rewrite's own rule. Then both messages must
    be equal, except that a quoted hash may be replaced by translate(hash): the new ID, shortened to
    the same length, of the one ancestor of the quoting commit that the hash identifies. That is the
    rewrite's rule, which deliberately leaves quotes of all other commits untranslated.
    """
    expected = REWRITE.qualify_pr_references(original, repo)
    if REWRITE.HASH_RE.split(expected) != REWRITE.HASH_RE.split(imported):
        return False
    for old, new in zip(REWRITE.HASH_RE.findall(expected), REWRITE.HASH_RE.findall(imported)):
        if old != new and translate(old) != new:
            return False
    return True


def last_sync(monorepo, repo):
    """Finds the commit imported by the most recent sync of the given repo, and its legacy hash."""
    output = git(monorepo, "log", "--merges", "-1", "--format=%H %s",
                 f"--grep=^Syncs {repo} history up to ", "HEAD").decode().split()
    if not output:
        sys.exit(f"{repo}: no sync found in {monorepo}")
    return git(monorepo, "rev-parse", output[0] + "^2").strip(), output[6]


def verify(monorepo, repo, originals):
    """Compares the imported history of the given repo with its original and returns the number of problems."""
    imported_tip, legacy_tip = last_sync(monorepo, repo)
    original = os.path.join(originals, repo + ".git")
    if os.path.isdir(original):
        git(original, "fetch", "--quiet", "--no-tags", "origin", "+main:main")
    else:
        subprocess.run(["git", "clone", "--quiet", "--bare", "--single-branch", "--no-tags",
                        f"https://github.com/{REWRITE.GITHUB_ORG}/{repo}.git", original], check=True)

    originals_log = read_log(original, legacy_tip)
    imported_log = read_log(monorepo, imported_tip)
    problems = {}

    def report(kind, detail):
        problems.setdefault(kind, []).append(detail)

    if len(originals_log) != len(imported_log):
        report("commit count", f"original {len(originals_log)}, imported {len(imported_log)}")
    else:
        index_of_original = {c["hash"]: i for i, c in enumerate(originals_log)}
        index_of_imported = {c["hash"]: i for i, c in enumerate(imported_log)}
        trees = subdirectory_trees(monorepo, imported_log, repo)
        originals_by_prefix = {}
        for i, commit in enumerate(originals_log):
            originals_by_prefix.setdefault(commit["hash"][:7], []).append((commit["hash"], i))

        parent_indices = [[index_of_original[p] for p in c["parents"]] for c in originals_log]

        def is_ancestor(candidate, quoting):
            """Determines whether the original commit at index candidate is a proper ancestor of the one at quoting.

            The log lists parents before children, so every descendant of candidate has a higher index,
            and the search only needs to follow parents with an index above candidate.
            """
            seen = set()
            pending = [quoting] if candidate < quoting else []
            while pending:
                for parent in parent_indices[pending.pop()]:
                    if parent == candidate:
                        return True
                    if parent > candidate and parent not in seen:
                        seen.add(parent)
                        pending.append(parent)
            return False

        def translate(quoted, quoting):
            """Returns the new ID, at the quote's length, of the one ancestor of the quoting commit it identifies."""
            matches = [i for sha, i in originals_by_prefix.get(quoted[:7], [])
                       if sha.startswith(quoted) and is_ancestor(i, quoting)]
            return imported_log[matches[0]]["hash"][:len(quoted)] if len(matches) == 1 else None

        for i, (old, new) in enumerate(zip(originals_log, imported_log)):
            label = f"{old['hash'].decode()[:10]} -> {new['hash'].decode()[:10]}"
            if old["tree"] != trees[i]:
                report("content", label)
            if (old["author"], old["committer"]) != (new["author"], new["committer"]):
                report("author or committer", label)
            if [index_of_original[p] for p in old["parents"]] != [index_of_imported[p] for p in new["parents"]]:
                report("parents", label)
            if not message_matches(old["message"], new["message"], repo,
                                   lambda quoted, quoting=i: translate(quoted, quoting)):
                report("message", label)
        for commit, names in zip(imported_log, root_entries(monorepo, imported_log)):
            if names != [repo.encode()]:
                report("files outside the subdirectory", commit["hash"].decode()[:10])

    changed_messages = sum(1 for old, new in zip(originals_log, imported_log) if old["message"] != new["message"])
    print(f"{repo}: {len(imported_log)} commits up to {legacy_tip}, {changed_messages} messages rewritten, "
          + ("all match" if not problems else f"PROBLEMS: {sum(len(p) for p in problems.values())}"))
    for kind, details in problems.items():
        print(f"  {kind}: {len(details)}, e.g. {', '.join(details[:MAX_SHOWN])}")
    return sum(len(p) for p in problems.values())


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    monorepo = os.path.abspath(sys.argv[1])
    repos = sys.argv[2:] or ALL_REPOS
    for repo in repos:
        if repo not in ALL_REPOS:
            sys.exit(f"unknown repo '{repo}', expected one of: {' '.join(ALL_REPOS)}")

    if os.environ.get("ORIGINALS_DIR"):
        originals = os.path.abspath(os.environ["ORIGINALS_DIR"])
        os.makedirs(originals, exist_ok=True)
        problems = sum(verify(monorepo, repo, originals) for repo in repos)
    else:
        with tempfile.TemporaryDirectory(prefix="sirius-verify.") as originals:
            problems = sum(verify(monorepo, repo, originals) for repo in repos)
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
