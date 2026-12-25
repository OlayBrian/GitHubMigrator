#!/usr/bin/env python3
"""Preview and copy Git history to an empty personal GitHub repository."""
import argparse
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def check(condition, message):
    if not condition:
        raise ValueError(message)


def run(*args, cwd=None, data=None):
    proc = subprocess.run(args, cwd=cwd, input=data, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE)
    if proc.returncode:
        raise RuntimeError(proc.stderr.decode(errors="replace").strip() or
                           f"{args[0]} failed with status {proc.returncode}")
    return proc.stdout


def git(repo, *args, data=None):
    return run("git", "-c", "core.hooksPath=/dev/null", "-c", "push.followTags=false",
               "-c", "protocol.ext.allow=never", *args, cwd=repo, data=data)


def github_url(slug):
    check(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", slug)
          and slug.split("/")[1] not in (".", ".."), "Expected OWNER/REPOSITORY")
    return f"https://github.com/{slug}.git"


def destination(slug):
    """Bind the plan to a repository ID and the authenticated personal account."""
    url = github_url(slug)
    owner = run("gh", "api", "--hostname", "github.com", "user",
                "--jq", ".login").decode().strip()
    check(slug.split("/")[0].lower() == owner.lower(),
          "Switch gh to the personal account that owns the destination.")
    info = json.loads(run("gh", "api", "--hostname", "github.com", "repos/" + slug))
    check(info["full_name"].lower() == slug.lower() and info["permissions"]["push"]
          and not info["archived"] and not info["fork"], "Check destination and write access.")
    check(not git(None, "ls-remote", "--refs", url).strip(),
          "Destination contains refs. Choose an empty repository.")
    return {"id": info["id"], "visibility": info["visibility"], "name": info["full_name"]}


def refs(repo):
    rows = git(repo, "for-each-ref", "--format=%(refname) %(objectname)",
               "refs/heads", "refs/tags").splitlines()
    return dict(row.decode().split(" ", 1) for row in rows)


def write(repo, kind, value):
    return git(repo, "hash-object", "-w", "-t", kind, "--stdin", data=value).strip()


def substitutions(path):
    if not path:
        return []
    values = Path(path).read_text(encoding="utf-8").splitlines()
    check(values and all(v.strip() for v in values), "Use one nonempty literal per line.")
    return sorted({v.encode() for v in values}, key=len, reverse=True)


def map_identity(field, old, new):
    """Preserve the timestamp, time zone and any nonmatching identity."""
    if old is None:
        return field
    match = re.fullmatch(rb"(author|committer|tagger) (.*?) <([^>]*)> (.+)", field)
    if not match or match[3] != old:
        return field
    return match[1] + b" " + new + b" " + match[4]


def rewrite(repo, old=None, new=None, literals=(), unsigned=False):
    """Build a new object graph in the disposable clone. Leave its refs intact."""
    original = refs(repo)
    check(any(k.startswith("refs/heads/") for k in original), "Source has no branches.")
    stats = dict(authors=0, text_blobs=0, signatures=0, messages=0)
    commits = {}
    signed = (b"gpgsig ", b"gpgsig-sha256 ")

    def clean(data):
        if not literals or b"\0" in data:
            return data
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            return data
        for literal in literals:
            data = data.replace(literal, b"[redacted]")
        return data

    @functools.lru_cache(None)
    def blob(oid):
        data = git(repo, "cat-file", "blob", oid)
        changed = clean(data)
        if changed == data:
            return oid
        stats["text_blobs"] += 1
        return write(repo, "blob", changed)

    @functools.lru_cache(None)
    def tree(oid):
        if not literals:
            return oid
        items = []
        changed = False
        for row in git(repo, "ls-tree", "-z", oid).split(b"\0")[:-1]:
            header, path = row.split(b"\t", 1)
            mode, kind, child = header.split()
            updated = child
            if kind == b"tree":
                updated = tree(child)
            elif kind == b"blob" and mode != b"120000":
                updated = blob(child)
            changed |= updated != child
            items.append(b" ".join((mode, kind, updated)) + b"\t" + path + b"\0")
        if not changed:
            return oid
        return git(repo, "mktree", "--missing", "-z", data=b"".join(items)).strip()

    for oid in git(repo, "rev-list", "--reverse", "--topo-order",
                   "--branches", "--tags").splitlines():
        raw = git(repo, "cat-file", "commit", oid)
        header, message = raw.split(b"\n\n", 1)
        fields = re.split(rb"\n(?! )", header)
        result = []
        for field in fields:
            key, value = field.split(b" ", 1)
            if key == b"tree":
                result.append(b"tree " + tree(value))
            elif key == b"parent":
                result.append(b"parent " + commits[value])
            else:
                updated = map_identity(field, old, new)
                stats["authors"] += int(key == b"author" and updated != field)
                result.append(updated)
        body = clean(message)
        stats["messages"] += int(message != body)
        if result == fields and message == body:
            commits[oid] = oid
            continue
        check(not any(f.startswith(b"mergetag ") for f in result),
              "Embedded merge tag needs manual review.")
        plain = [f for f in result if not f.startswith(signed)]
        check(unsigned or plain == result, "Signed commit would change. Review --allow-unsigned.")
        stats["signatures"] += len(result) - len(plain)
        commits[oid] = write(repo, "commit", b"\n".join(plain) + b"\n\n" + body)

    check(len(set(commits.values())) == len(commits), "Distinct commits would collapse.")
    planned = {}
    for ref, value in original.items():
        oid = value.encode()
        if oid in commits:
            target = commits[oid]
        else:
            check(git(repo, "cat-file", "-t", oid).strip() == b"tag",
                  "Only tags pointing to commits are supported.")
            raw = git(repo, "cat-file", "tag", oid)
            header, msg = raw.split(b"\n\n", 1)
            lines = header.splitlines()
            pointed = lines[0].split()[1]
            check(pointed in commits, "Nested tags and non-commit tags need review.")
            lines[0] = b"object " + commits[pointed]
            lines = [map_identity(x, old, new) for x in lines]
            changed = b"\n".join(lines) + b"\n\n" + clean(msg)
            check(changed == raw or b"-----BEGIN " not in msg,
                  "Signed tag would change. Handle it separately.")
            target = oid if raw == changed else write(repo, "tag", changed)
        planned[ref] = target.decode()
    stats["commits"] = len(commits)
    stats["rewritten"] = sum(k != v for k, v in commits.items())
    return planned, commits, stats


def push(repo, url, planned):
    # An empty expected value rejects a branch or tag created since preview.
    check(not git(None, "ls-remote", "--refs", url).strip(), "Destination changed.")
    leases = [f"--force-with-lease={name}:" for name in planned]
    specs = [f"{value}:{name}" for name, value in planned.items()]
    git(repo, "push", "--atomic", *leases, url, *specs)
    remote = git(None, "ls-remote", "--refs", url).decode().splitlines()
    check({r.split()[1]: r.split()[0] for r in remote} == planned,
          "Push returned, but the remote refs differ. Inspect GitHub before retrying.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="Local Git directory, complete bundle, or GitHub OWNER/REPO")
    parser.add_argument("destination", help="Empty personal GitHub OWNER/REPO")
    parser.add_argument("--from-email", help="Exact existing Git author or committer email")
    parser.add_argument("--to-name")
    parser.add_argument("--to-email")
    parser.add_argument("--redact-file", help="Private file of literal strings, one per line")
    parser.add_argument("--allow-unsigned", action="store_true",
                        help="Drop invalidated commit signatures when rewriting")
    parser.add_argument("--apply", metavar="PREVIEW_ID", help="Push only the reviewed plan")
    args = parser.parse_args()
    old = new = None
    identity = (args.from_email, args.to_name, args.to_email)
    if any(x is not None for x in identity):
        check(all(x and x.strip() and not re.search(r"[<>\r\n]", x) for x in identity),
              "Supply --from-email, --to-name and --to-email together.")
        old = args.from_email.encode()
        new = f"{args.to_name} <{args.to_email}>".encode()
    if args.redact_file:
        check(not Path(args.redact_file).is_dir(), "Expected a redaction file.")
    literals = substitutions(args.redact_file)
    local = Path(args.source).expanduser()
    source = str(local.resolve()) if local.exists() else github_url(args.source)
    dest = destination(args.destination)
    print(f"Destination: {dest['name']} ({dest['visibility']})")
    with tempfile.TemporaryDirectory(prefix="githubmigrator-") as temp:
        repo = Path(temp) / "work.git"
        git(None, "clone", "--bare", "--no-local", "--", source, str(repo))
        check(git(repo, "rev-parse", "--is-shallow-repository").strip() == b"false",
              "Use a complete clone.")
        original = refs(repo)
        planned, mapping, stats = rewrite(repo, old, new, literals, args.allow_unsigned)
        check(old is None or stats["authors"] > 0, "No author matched the requested identity change.")
        plan = dict(destination=dest, original=original, planned=planned)
        token = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()[:16]
        print(json.dumps(stats, indent=2))
        for ref, oid in planned.items():
            print(ref, oid)
        if args.apply is None:
            print(f"Preview only. To publish this plan, repeat with --apply {token}")
            return
        check(args.apply == token, "Plan changed. Run a fresh preview.")
        root = Path.home() / ".githubmigrator"
        root.mkdir(mode=0o700, exist_ok=True)
        private = Path(tempfile.mkdtemp(dir=root, prefix="backup-"))
        print("Private backup:", private, flush=True)
        backup = private / "original.bundle"
        git(repo, "bundle", "create", str(backup), "--branches", "--tags")
        git(repo, "bundle", "verify", str(backup))
        (private / "plan.json").write_text(json.dumps(plan, indent=2))
        (private / "commits.tsv").write_bytes(b"".join(
            a + b"\t" + b + b"\n" for a, b in mapping.items()))
        check(destination(args.destination) == dest, "Destination changed since preview.")
        push(repo, github_url(args.destination), planned)
        print("Verified https://github.com/" + dest["name"])


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(str(exc))
