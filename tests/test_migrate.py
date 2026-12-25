"""Integration tests with local Git repositories. No GitHub login required."""
import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import migrate as m

OLD = b"before@example.org"
NEW = b"Demo User <after@example.org>"


class MigrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "source"
        self.dest = self.root / "empty.git"
        env = patch.dict(os.environ, {
            "HOME": str(self.root), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Original", "GIT_AUTHOR_EMAIL": OLD.decode(),
            "GIT_COMMITTER_NAME": "Original", "GIT_COMMITTER_EMAIL": OLD.decode(),
            "GIT_AUTHOR_DATE": "2024-05-07T23:10:25-04:00",
            "GIT_COMMITTER_DATE": "2024-05-08T10:40:30-04:00",
        })
        env.start()
        self.addCleanup(env.stop)
        m.git(None, "init", "-q", "-b", "main", str(self.src))
        m.git(None, "init", "-q", "--bare", "-b", "main", str(self.dest))
        (self.src / "demo").mkdir()
        (self.src / "demo/message.txt").write_text("private-code")
        (self.src / "sample.bin").write_bytes(b"\0private-code")
        self.g("add", ".")
        self.g("commit", "-qm", "Start private-code")
        self.g("tag", "-a", "annotated", "-m", "Keep this note")
        self.g("switch", "-qc", "feature")
        self.g("commit", "--allow-empty", "-qm", "Second", "--author=Other <other@example.org>")
        self.g("tag", "light")
        self.g("switch", "-q", "main")
        self.g("merge", "--no-ff", "-qm", "Merge feature", "feature")

    def g(self, *args):
        return m.git(self.src, *args)

    def test_same_objects_without_edits(self):
        planned, _, stats = m.rewrite(self.src)
        self.assertEqual(planned, m.refs(self.src))
        self.assertEqual(stats["rewritten"], 0)

    def test_authors_dates_redaction_and_tags(self):
        before = m.refs(self.src)
        plan, mapping, stats = m.rewrite(self.src, OLD, NEW, [b"private-code"])
        self.assertEqual(stats["authors"], 2)
        self.assertEqual(len(mapping), 3)
        for source, result in mapping.items():
            self.assertEqual(self.g("show", "-s", "--format=%ai %ci", source),
                             self.g("show", "-s", "--format=%ai %ci", result))
        main = plan["refs/heads/main"]
        feature = plan["refs/heads/feature"]
        self.assertEqual(self.g("show", "-s", "--format=%ae", feature).strip(), b"other@example.org")
        self.assertEqual(self.g("show", "-s", "--format=%ae", main).strip(), b"after@example.org")
        self.assertEqual(self.g("show", main + ":demo/message.txt"), b"[redacted]")
        self.assertEqual(self.g("show", main + ":sample.bin"), b"\0private-code")
        self.assertNotIn(b"private-code", self.g("log", "--format=%s", main))
        self.assertEqual(self.g("rev-parse", main + "^2").decode().strip(), feature)
        self.assertEqual(plan["refs/tags/light"], feature)
        self.assertIn(NEW, self.g("cat-file", "tag", plan["refs/tags/annotated"]))
        self.assertEqual(m.refs(self.src), before)

    def test_refuse_nonempty_destination(self):
        plan = m.rewrite(self.src)[0]
        m.push(self.src, str(self.dest), plan)
        with self.assertRaisesRegex(ValueError, "Destination changed"):
            m.push(self.src, str(self.dest), plan)
        self.assertEqual(m.refs(self.dest), plan)

    def test_preview_then_apply_and_restore(self):
        info = {"id": 123, "visibility": "private", "name": "example/demo"}
        bundle = self.root / "input.bundle"
        self.g("bundle", "create", str(bundle), "--branches", "--tags")
        args = ["migrate.py", str(bundle), "example/demo", "--from-email", OLD.decode(),
                "--to-name", "Demo User", "--to-email", "after@example.org"]
        with patch.object(m, "destination", return_value=info), \
             patch.object(m, "github_url", return_value=str(self.dest)), \
             patch.object(m.sys, "argv", args), contextlib.redirect_stdout(io.StringIO()) as output:
            m.main()
            token = output.getvalue().strip().split()[-1]
            self.assertEqual(m.refs(self.dest), {})
            args.extend(["--apply", "bad-plan"])
            with self.assertRaisesRegex(ValueError, "Plan changed"):
                m.main()
            args[-1] = token
            m.main()
        self.assertEqual(m.refs(self.dest), m.rewrite(self.src, OLD, NEW)[0])
        backup = next(self.root.glob(".githubmigrator/*/original.bundle"))
        restored = self.root / "restored.git"
        m.git(None, "clone", "--bare", str(backup), str(restored))
        self.assertEqual(m.refs(restored), m.refs(self.src))

    def test_reject_ambiguous_destinations(self):
        for slug in ("../x", "user/..", "https://example.org/foo", "-a/b", "a/b/c"):
            with self.assertRaises(ValueError):
                m.github_url(slug)

    def test_signed_commit_requires_opt_in(self):
        raw = self.g("cat-file", "commit", "main")
        header, body = raw.split(b"\n\n", 1)
        fake = m.write(self.src, "commit", header + b"\ngpgsig test\n data\n\n" + body)
        self.g("update-ref", "refs/heads/signed", fake)
        with self.assertRaisesRegex(ValueError, "Signed commit"):
            m.rewrite(self.src, OLD, NEW)
        with self.assertRaisesRegex(ValueError, "collapse"):
            m.rewrite(self.src, OLD, NEW, unsigned=True)
        self.g("update-ref", "refs/heads/signed", m.write(self.src, "commit",
               header + b"\ngpgsig test\n data\n\nUnique message\n"))
        self.assertEqual(m.rewrite(self.src, OLD, NEW, unsigned=True)[2]["signatures"], 1)

    def test_destination_must_belong_to_authenticated_user(self):
        with patch.object(m, "run", return_value=b"example\n"):
            with self.assertRaisesRegex(ValueError, "personal account"):
                m.destination("other/project")

    def test_repository_identity_and_visibility(self):
        info = {"id": 123, "visibility": "public", "full_name": "example/project",
                "archived": False, "fork": False, "permissions": {"push": True}}
        with patch.object(m, "run", side_effect=[b"example\n", m.json.dumps(info), b""]):
            self.assertEqual(m.destination("example/project")["id"], 123)
