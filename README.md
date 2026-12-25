# GitHubMigrator

Copy Git history into an empty personal GitHub repository. Preview the exact branches and tags, optionally update your commit email, and keep a local backup of the original history.

I built this tool while moving class projects to my personal GitHub account. Downloading a ZIP preserved the files but left out the commits. This script works with Git objects directly, so it can keep the original dates and merge history.

## Quick start

You need Python 3.9+, Git, and the [GitHub CLI](https://cli.github.com/). No pip packages are required. Run these commands from the folder containing `migrate.py`.

1. Sign in to the account that owns the destination. Configure Git to use the GitHub CLI for HTTPS if needed.

   ```sh
   gh auth login
   gh auth setup-git
   gh api user --jq .login
   ```

2. Create an empty repository in that account. Start with a private copy so you can inspect the history before sharing it.

   ```sh
   gh repo create my-project --private
   ```

3. Replace `your-handle` and the example path. Preview the migration.

   ```sh
   python3 migrate.py ../my-project your-handle/my-project
   ```

4. Check the destination, visibility, commit counts, and branch and tag IDs. Repeat the command with the preview ID printed by the tool.

   ```sh
   python3 migrate.py ../my-project your-handle/my-project --apply PREVIEW_ID
   ```

The preview makes no remote changes. Applying the plan creates a backup, publishes all the planned refs in one atomic push, and compares the remote IDs with the plan. If the repository changes between runs, preview again. A destination with any existing refs is rejected.

## Moving between accounts

If your school account can read the source and your personal account owns the destination, create a complete bundle while you have source access. A mirror clone includes branches that may be missing from a regular working copy.

```sh
git clone --mirror https://github.com/source-owner/source-repo.git source.git
git -C source.git bundle create ../source.bundle --branches --tags
```

Switch to the destination account with `gh auth switch`. Use the bundle as the source. For a repository your current account can read, you can also pass `source-owner/source-repo` directly.

### Update your author email

Use the exact old email recorded in Git. Choose a verified email or your GitHub no-reply address from [GitHub email settings](https://github.com/settings/emails).

```sh
python3 migrate.py ./source.bundle your-handle/my-project \
  --from-email before@example.org \
  --to-name "Example Developer" \
  --to-email after@example.org
```

Each author, committer, and annotated tagger is matched separately. Only matching identities change. Original timestamps, time zones, and merge parents are preserved. Use this for identities you own. If no commits match the author email, the tool stops.

### Remove private text

Put one exact, case-sensitive string per line in a private file outside your project. Add `--redact-file ~/redactions.txt` to the preview and apply commands. Matches become `[redacted]` in UTF-8 text files, commit messages, and annotated tag messages throughout history.

**Review the source before publishing.** This is a literal replacement tool. It cannot identify secrets on its own or remove information from screenshots, GIFs, videos, binary files, filenames, symlink targets, or ref names. Review identity fields separately. Test your project after redacting source code. Revoke exposed credentials even if you remove them from the copy.

## What changes

| Item | Behavior |
| --- | --- |
| Branches and tags | Copies local branches and tags from the source. Remote-tracking refs, stashes and uncommitted files are excluded. |
| Commit IDs | Stay identical for unchanged objects. Editing an ancestor changes IDs for its descendants. |
| Signatures | Stops if a signed commit needs rewriting. Use `--allow-unsigned` to strip invalidated commit signatures. Changed signed tags and embedded merge tags requiring edits are refused. |
| Existing repositories | Leaves the source untouched. Use an empty, non-fork destination owned by the signed-in user. The destination name can differ from the source. |
| GitHub features | Issues, pull requests, releases, permissions, and repository settings are outside the Git transfer. Check the default branch after publishing. |
| Large files | Git LFS objects and submodule repositories require separate transfers. Text redaction reads a file at a time into memory. |

## Backup and recovery

Before pushing, the tool saves three files under `~/.githubmigrator/backup-*/` and prints the exact folder. Keep it private. The original bundle contains the unredacted history.

- `original.bundle` holds the source branches and tags.
- `commits.tsv` maps original commit IDs to their new IDs.
- `plan.json` records destination details and the before/after refs.

To inspect a backup in a new directory, run the following from inside its backup folder.

```sh
git clone --bare original.bundle recovered.git
git -C recovered.git show-ref
```

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The tests use temporary local repositories. They cover merge parents, authorship, timestamps, annotated and lightweight tags, redaction, signature handling, stale previews, destination protection, and restoring a backup. They do not require GitHub access.
