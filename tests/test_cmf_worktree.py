import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from fdp.cmf import CmfError
from fdp.cmf import pointer
from fdp.cmf import worktree as W
from cmf_helpers import READ, fake_session, make_repo, needs_tools, sh

SESSION = fake_session("http://127.0.0.1:9")      # init and status never connect


def quiet(*_):
    pass


@needs_tools
class TestInit(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.t = Path(self.td.name)

    def remote_cmd(self, repo):
        return sh(["dvc", "config", "--local", "remote.fdp.bearer_token_command"], repo).strip()

    def test_empty_directory(self):
        d = self.t / "new"
        d.mkdir()
        top = W.init(d, SESSION, say=quiet)
        self.assertEqual(top, d.resolve())
        self.assertTrue((d / ".git").is_dir() and (d / ".dvc").is_dir())
        self.assertTrue(self.remote_cmd(d).endswith(" token"))
        self.assertIn(".dvc/config", sh(["git", "status", "--porcelain"], d))   # staged, not committed

    def test_fresh_init_ignores_mlmd(self):
        d = self.t / "m"
        d.mkdir()
        W.init(d, SESSION, say=quiet)
        self.assertEqual((d / ".gitignore").read_text(), "/mlmd\n")
        W.init(d, SESSION, say=quiet)
        self.assertEqual((d / ".gitignore").read_text(), "/mlmd\n")
        sh(["git", "config", "user.email", "t@example.org"], d)
        sh(["git", "config", "user.name", "T"], d)
        sh(["git", "commit", "-q", "-m", "init"], d)
        (d / "mlmd").write_bytes(b"\0" * 2_000_000)       # binary: would look like data
        st = W.status(d)
        self.assertEqual(st.probably_data, [])
        self.assertNotIn("mlmd", st.code_untracked)
        self.assertNotIn("fdp add mlmd", W.render(st))

    def test_git_repo_without_dvc(self):
        d = self.t / "g"
        d.mkdir()
        sh(["git", "init", "-q"], d)
        W.init(d, SESSION, say=quiet)
        self.assertTrue((d / ".dvc").is_dir())

    def test_existing_repo_from_a_subdirectory_and_twice(self):
        r = make_repo(self.t / "r", files={"a.txt": "a\n"})
        (r / "sub").mkdir()
        self.assertEqual(W.init(r / "sub", SESSION, say=quiet), r.resolve())
        before = sh(["git", "status", "--porcelain"], r)
        W.init(r, SESSION, say=quiet)
        self.assertEqual(sh(["git", "status", "--porcelain"], r), before)
        self.assertFalse((r / "sub" / ".dvc").exists())

    def test_refuses_inside_a_plain_git_repo(self):
        outer = self.t / "outer"
        (outer / "proj").mkdir(parents=True)
        sh(["git", "init", "-q"], outer)
        with self.assertRaises(CmfError) as cm:
            W.init(outer / "proj", SESSION, say=quiet)
        msg = str(cm.exception)
        self.assertIn(str(outer.resolve()), msg)
        self.assertIn("git init", msg)
        self.assertFalse((outer / ".dvc").exists())
        self.assertFalse((outer / ".gitignore").exists())
        self.assertEqual(sh(["git", "status", "--porcelain"], outer), "")
        sh(["git", "init", "-q"], outer / "proj")       # the workaround the message names
        self.assertEqual(W.init(outer / "proj", SESSION, say=quiet), (outer / "proj").resolve())
        self.assertFalse((outer / ".dvc").exists())


@needs_tools
class TestAdd(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.r = make_repo(Path(self.td.name) / "r", files={"a.txt": "a\n"})
        self.said = []

    def add(self, *paths, cwd=None):
        W.add(cwd or self.r, list(paths), say=self.said.append)

    def staged(self):
        return sh(["git", "diff", "--cached", "--name-only"], self.r).split()

    def test_file(self):
        (self.r / "fit.h5").write_bytes(b"x" * 2000)
        self.add("fit.h5")
        self.assertIn("fit.h5.dvc", self.staged())
        self.assertIn(".gitignore", self.staged())
        self.assertIn("data: fit.h5 (2.0 KB)", self.said)

    def test_directory_from_a_subdirectory(self):
        (self.r / "sub" / "scans").mkdir(parents=True)
        (self.r / "sub" / "scans" / "s1").write_text("1\n")
        self.add("scans", cwd=self.r / "sub")
        self.assertIn("sub/scans.dvc", self.staged())
        self.assertIn("sub/.gitignore", self.staged())

    def test_file_already_in_git_becomes_data(self):
        (self.r / "big.bin").write_bytes(b"\0" * 100)
        sh(["git", "add", "big.bin"], self.r)
        sh(["git", "commit", "-q", "-m", "oops"], self.r)
        self.add("big.bin")
        self.assertEqual(sh(["git", "ls-files", "big.bin"], self.r), "")
        self.assertIn("big.bin.dvc", self.staged())
        self.assertTrue(any("was in git; it is now data" in m for m in self.said))

    def test_code_file_warns_and_is_added(self):
        (self.r / "fit.py").write_text("print(1)\n")
        self.add("fit.py")
        self.assertIn("fit.py.dvc", self.staged())
        self.assertTrue(any("looks like code" in m for m in self.said))

    def test_changed_data_again_records_a_new_version(self):
        (self.r / "a.txt").write_text("changed\n")
        self.add("a.txt")
        self.assertIn("a.txt.dvc", self.staged())

    def test_pipeline_output_is_refused(self):
        (self.r / "dvc.yaml").write_text(
            "stages:\n  gen:\n    cmd: echo g > out.txt\n    outs:\n    - out.txt\n")
        sh(["dvc", "repro", "-q"], self.r)
        (self.r / "out.txt").write_text("edited\n")
        with self.assertRaisesRegex(CmfError, "produced by stage 'gen'.*dvc repro"):
            self.add("out.txt")

    def test_missing_path_and_outside_the_repo(self):
        with self.assertRaisesRegex(CmfError, "no such file"):
            self.add("nope.h5")
        outside = Path(self.td.name) / "outside.h5"
        outside.write_text("x")
        with self.assertRaisesRegex(CmfError, "outside the repository"):
            self.add(str(outside))

    def test_absolute_path_through_a_symlinked_directory(self):
        link = Path(self.td.name) / "via"
        link.symlink_to(self.r)
        (self.r / "real.h5").write_bytes(b"x" * 10)
        W.add(link, [str(link / "real.h5")], say=self.said.append)
        self.assertIn("real.h5.dvc", self.staged())

    def test_root_and_bookkeeping_are_refused(self):
        with self.assertRaisesRegex(CmfError, "repository itself"):
            self.add(".")
        for p in (".git", ".dvc/config"):
            with self.assertRaisesRegex(CmfError, "bookkeeping"):
                self.add(p)

    def test_file_inside_a_data_directory_records_the_directory(self):
        r = make_repo(Path(self.td.name) / "dd", files={"a.txt": "a\n"}, dirs={"data": {"x": "x\n"}})
        (r / "data" / "c.bin").write_bytes(b"c")
        W.add(r, ["data/c.bin"], say=self.said.append)
        self.assertIn("data.dvc", sh(["git", "diff", "--cached", "--name-only"], r).split())
        self.assertTrue(any("inside the data directory data" in m for m in self.said))

    def test_failed_dvc_add_puts_the_file_back_in_git(self):
        (self.r / "keep.txt").write_text("k\n")
        sh(["git", "add", "keep.txt"], self.r)
        sh(["git", "commit", "-q", "-m", "k"], self.r)
        real = W.run

        def failing(args, cwd, **kw):
            if args[:2] == ["dvc", "add"]:
                return real(["false"], cwd, check=False)
            return real(args, cwd, **kw)
        from unittest import mock
        with mock.patch.object(W, "run", failing):
            with self.assertRaises(CmfError):
                self.add("keep.txt")
        self.assertEqual(sh(["git", "ls-files", "keep.txt"], self.r).strip(), "keep.txt")
        self.assertEqual(sh(["git", "status", "--porcelain", "keep.txt"], self.r), "")


@needs_tools
class TestStatus(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.t = Path(self.td.name)
        self.r = make_repo(self.t / "r", files={"a.txt": "a\n", "b.txt": "b\n"})

    def test_clean(self):
        st = W.status(self.r)
        self.assertEqual(st.branch, "main")
        self.assertIsNone(st.upstream)
        self.assertIn("Nothing to commit", W.render(st))

    def test_data_changed_missing_and_recorded(self):
        (self.r / "a.txt").write_text("changed\n")
        (self.r / "b.txt").unlink()
        (self.r / "new.h5").write_bytes(b"x" * 10)
        W.add(self.r, ["new.h5"], say=quiet)
        st = W.status(self.r)
        self.assertEqual(st.data_changed, ["a.txt"])
        self.assertEqual(st.data_missing, ["b.txt"])
        self.assertEqual(st.data_recorded, ["new.h5"])
        text = W.render(st)
        self.assertIn("changed:", text)
        self.assertIn("fdp commit", text)
        self.assertIn("fdp pull", text)

    def test_code_and_probably_data(self):
        (self.r / "fit.py").write_text("x = 1\n")
        sh(["git", "add", "fit.py"], self.r)
        sh(["git", "commit", "-q", "-m", "code"], self.r)
        (self.r / "fit.py").write_text("x = 2\n")
        (self.r / "notes.md").write_text("n\n")
        (self.r / "scan.h5").write_bytes(b"x" * 200_000)
        st = W.status(self.r)
        self.assertEqual(st.code_modified, ["fit.py"])
        self.assertEqual(st.code_untracked, ["notes.md"])
        self.assertEqual([p for p, _ in st.probably_data], ["scan.h5"])
        self.assertIn("fdp add scan.h5", W.render(st))

    def test_untracked_directory_of_data(self):
        (self.r / "plots").mkdir()
        (self.r / "plots" / "p.npy").write_bytes(b"x" * 200_000)
        st = W.status(self.r)
        self.assertEqual([p for p, _ in st.probably_data], ["plots/"])

    def test_threshold_from_git_config(self):
        (self.r / "log.txt").write_text("x" * 3_000_000)
        self.assertEqual(W.status(self.r).code_untracked, ["log.txt"])
        sh(["git", "config", "fdp.largeFile", "1M"], self.r)
        self.assertEqual([p for p, _ in W.status(self.r).probably_data], ["log.txt"])

    def test_ahead_of_upstream(self):
        bare = self.t / "hub.git"
        sh(["git", "init", "-q", "--bare", str(bare)], self.t)
        sh(["git", "remote", "add", "origin", str(bare)], self.r)
        sh(["git", "push", "-q", "-u", "origin", "main"], self.r)
        sh(["git", "commit", "-q", "--allow-empty", "-m", "e"], self.r)
        st = W.status(self.r)
        self.assertEqual((st.upstream, st.ahead), ("origin/main", 1))
        self.assertIn("1 commit ahead of origin/main", W.render(st))

    def test_share_origin_and_pending(self):
        sh(["git", "config", "fdp.share", "alice/hl-fit"], self.r)
        sh(["git", "config", "fdp.shareversion", "20261207T030938Z-5ad8b26"], self.r)
        sh(["git", "config", "fdp-pending.hl-fit.c" + "0" * 40, "rid"], self.r)
        text = W.render(W.status(self.r))
        self.assertIn("Cloned from share alice/hl-fit at 20261207T030938Z-5ad8b26", text)
        self.assertIn("Share pending: hl-fit", text)

    def test_fdp_added_gitignore_is_staged_not_a_hint(self):
        (self.r / "d").mkdir()
        (self.r / "d" / "big.h5").write_bytes(b"x" * 10)
        W.add(self.r, ["d/big.h5"], say=quiet)
        st = W.status(self.r)
        self.assertEqual((st.code_staged, st.code_modified), (["d/.gitignore"], []))
        self.assertNotIn("git add d/.gitignore", W.render(st))

    def test_deleted_dvc_file_is_removed_data(self):
        sh(["git", "rm", "-q", "a.txt.dvc"], self.r)
        st = W.status(self.r)
        self.assertEqual((st.data_removed, st.data_recorded), (["a.txt"], []))
        self.assertIn("removed:", W.render(st))

    def test_deleted_code_file(self):
        (self.r / "run.py").write_text("x\n")
        sh(["git", "add", "run.py"], self.r)
        sh(["git", "commit", "-q", "-m", "r"], self.r)
        (self.r / "run.py").unlink()
        st = W.status(self.r)
        self.assertEqual(st.code_deleted, ["run.py"])
        self.assertIn("git rm run.py", W.render(st))

    def test_hint_paths_are_quoted(self):
        (self.r / "my scan.h5").write_bytes(b"x" * 200_000)
        self.assertIn("fdp add 'my scan.h5'", W.render(W.status(self.r)))

    def test_missing_dvc_is_a_clean_error(self):
        from unittest import mock
        with mock.patch.dict("os.environ", {"PATH": "/nonexistent"}):
            with self.assertRaisesRegex(CmfError, "not installed or not on PATH"):
                W.status(self.r)

    def test_dvc_init_files_are_not_code(self):
        d = self.t / "fresh2"
        d.mkdir()
        W.init(d, SESSION, say=quiet)
        st = W.status(d)
        # the only code is the .gitignore init writes (/mlmd), staged like dvc's files
        self.assertEqual((st.code_staged, st.code_modified, st.code_untracked),
                         ([".gitignore"], [], []))

    def test_short(self):
        (self.r / "a.txt").write_text("changed\n")
        (self.r / "notes.md").write_text("n\n")
        lines = W.render(W.status(self.r), short=True).splitlines()
        self.assertIn("DM a.txt", lines)
        self.assertIn("?? notes.md", lines)

    def test_fresh_repo_without_commits(self):
        d = self.t / "fresh"
        d.mkdir()
        W.init(d, SESSION, say=quiet)
        st = W.status(d)
        self.assertIsNone(st.ahead)
        W.render(st)                       # must not raise


@needs_tools
class TestCommit(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.r = make_repo(Path(self.td.name) / "r", files={"a.txt": "a\n"})
        self.head = sh(["git", "rev-parse", "HEAD"], self.r)

    def commit(self, msg="m", **kw):
        W.commit(self.r, msg, say=quiet, **kw)

    def committed(self):
        return sh(["git", "show", "--name-only", "--format=", "HEAD"], self.r).split()

    def test_changed_data_is_recorded_and_committed(self):
        (self.r / "a.txt").write_text("changed\n")
        self.commit()
        self.assertEqual(self.committed(), ["a.txt.dvc"])
        self.assertEqual(W.status(self.r).data_changed, [])

    def test_added_data_and_staged_code(self):
        (self.r / "fit.h5").write_bytes(b"x" * 10)
        W.add(self.r, ["fit.h5"], say=quiet)
        (self.r / "run.py").write_text("print(1)\n")
        sh(["git", "add", "run.py"], self.r)
        self.commit()
        self.assertEqual(sorted(self.committed()), [".gitignore", "fit.h5.dvc", "run.py"])

    def test_not_all_modified_files_by_default(self):
        (self.r / "run.py").write_text("v1\n")
        sh(["git", "add", "run.py"], self.r)
        sh(["git", "commit", "-q", "-m", "c"], self.r)
        (self.r / "run.py").write_text("v2\n")
        (self.r / "a.txt").write_text("changed\n")
        self.commit()
        self.assertEqual(self.committed(), ["a.txt.dvc"])
        self.assertIn("run.py", W.status(self.r).code_modified)
        (self.r / "a.txt").write_text("again\n")
        self.commit(all_=True)
        self.assertEqual(sorted(self.committed()), ["a.txt.dvc", "run.py"])

    def test_paths_limit_the_commit(self):
        (self.r / "b.txt").write_text("b\n")
        W.add(self.r, ["b.txt"], say=quiet)
        sh(["git", "commit", "-q", "-m", "b"], self.r)
        (self.r / "a.txt").write_text("changed\n")
        (self.r / "b.txt").write_text("changed\n")
        self.commit(paths=["a.txt"])
        self.assertEqual(self.committed(), ["a.txt.dvc"])
        self.assertEqual(W.status(self.r).data_changed, ["b.txt"])

    def test_data_guard_refuses_and_allow_in_git(self):
        (self.r / "scan.h5").write_bytes(b"x" * 200_000)
        sh(["git", "add", "scan.h5"], self.r)
        with self.assertRaisesRegex(CmfError, r"scan\.h5 \(\.h5 file.*fdp add scan\.h5.*--allow-in-git"):
            self.commit()
        self.assertEqual(sh(["git", "rev-parse", "HEAD"], self.r), self.head)
        self.commit(allow_in_git=True)
        self.assertEqual(self.committed(), ["scan.h5"])

    def test_data_guard_sees_what_a_would_take(self):
        (self.r / "blob.bin").write_bytes(b"\0" * 10)
        sh(["git", "add", "blob.bin"], self.r)
        sh(["git", "commit", "-q", "-m", "small"], self.r)
        (self.r / "blob.bin").write_bytes(b"\0" * 2_000_000)
        with self.assertRaisesRegex(CmfError, "no changes added"):
            self.commit()                              # without -a, blob.bin is not taken
        (self.r / "a.txt").write_text("changed\n")
        with self.assertRaisesRegex(CmfError, "blob.bin"):
            self.commit(all_=True)

    def test_data_guard_sees_a_directory_path_and_renames(self):
        (self.r / "src").mkdir()
        (self.r / "src" / "t.csv").write_text("x\n")
        sh(["git", "add", "src"], self.r)
        sh(["git", "commit", "-q", "-m", "s"], self.r)
        (self.r / "src" / "t.csv").write_text("x" * 200_000)
        with self.assertRaisesRegex(CmfError, "src/t.csv"):
            self.commit(paths=["src"])
        sh(["git", "checkout", "-q", "--", "src"], self.r)
        (self.r / "big.csv").write_text("y" * 200_000)
        sh(["git", "add", "big.csv"], self.r)
        self.commit(allow_in_git=True)
        sh(["git", "mv", "big.csv", "big2.csv"], self.r)
        with self.assertRaisesRegex(CmfError, "big2.csv"):
            self.commit()

    def test_unknown_path_is_refused_before_anything_changes(self):
        (self.r / "a.txt").write_text("changed\n")
        with self.assertRaisesRegex(CmfError, "neither in git nor data"):
            self.commit(paths=["nope.py"])
        self.assertEqual(W.status(self.r).data_changed, ["a.txt"])
        self.assertEqual(sh(["git", "diff", "--cached", "--name-only"], self.r), "")

    def test_path_inside_a_data_directory_commits_that_directory(self):
        r = make_repo(Path(self.td.name) / "d", files={"a.txt": "a\n"}, dirs={"data": {"x": "x\n"}})
        (r / "data" / "x").write_text("changed\n")
        W.commit(r, "m", paths=["data/x"], say=quiet)
        self.assertEqual(sh(["git", "show", "--name-only", "--format=", "HEAD"], r).split(),
                         ["data.dvc"])

    def test_token_check_with_paths_looks_only_at_them(self):
        (self.r / "notes.md").write_text(f"{READ}\n")
        sh(["git", "add", "notes.md"], self.r)
        sh(["git", "commit", "-q", "--no-verify", "-m", "n"], self.r)
        (self.r / "notes.md").write_text(f"{READ}\n{READ}\n")      # unrelated, unstaged
        (self.r / "a.txt").write_text("changed\n")
        self.commit(paths=["a.txt"])
        self.assertEqual(self.committed(), ["a.txt.dvc"])

    def test_data_guard_checks_the_staged_copy(self):
        big = b"\0" * (2 * 1024 * 1024)
        (self.r / "gone.bin").write_bytes(big)
        sh(["git", "add", "gone.bin"], self.r)
        (self.r / "gone.bin").unlink()                 # deleted on disk, still staged
        with self.assertRaisesRegex(CmfError, "gone.bin"):
            self.commit()
        sh(["git", "rm", "-q", "--cached", "gone.bin"], self.r)
        (self.r / "swap.bin").write_bytes(big)
        sh(["git", "add", "swap.bin"], self.r)
        (self.r / "swap.bin").write_text("small now\n")   # overwritten on disk, big staged
        with self.assertRaisesRegex(CmfError, "swap.bin"):
            self.commit()
        self.assertEqual(sh(["git", "rev-parse", "HEAD"], self.r), self.head)

    def test_token_guard(self):
        (self.r / "notes.md").write_text(f"{READ}\n")
        sh(["git", "add", "notes.md"], self.r)
        with self.assertRaisesRegex(CmfError, "JWT-shaped.*notes.md"):
            self.commit()
        self.assertEqual(sh(["git", "rev-parse", "HEAD"], self.r), self.head)

    def test_nothing_to_commit(self):
        with self.assertRaisesRegex(CmfError, "nothing to commit"):
            self.commit()


@needs_tools
class TestRm(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.r = make_repo(Path(self.td.name) / "r", files={"a.txt": "a\n"},
                           dirs={"data": {"x": "x\n", "y": "y\n"}})
        self.said = []

    def rm(self, *paths, **kw):
        W.rm(self.r, list(paths), say=self.said.append, **kw)

    def staged(self):
        return sh(["git", "diff", "--cached", "--name-status"], self.r).splitlines()

    def ignored(self, name):
        gi = self.r / ".gitignore"
        return gi.exists() and f"/{name}" in gi.read_text().split()

    def test_file_is_deleted_with_its_tracking(self):
        self.rm("a.txt")
        self.assertFalse((self.r / "a.txt").exists())
        self.assertFalse((self.r / "a.txt.dvc").exists())
        self.assertIn("D\ta.txt.dvc", self.staged())
        self.assertFalse(self.ignored("a.txt"))
        self.assertTrue(any("stay in the store" in m for m in self.said))

    def test_cached_keeps_the_file_and_git_add_then_works(self):
        self.rm("a.txt", cached=True)
        self.assertEqual((self.r / "a.txt").read_text(), "a\n")
        self.assertIn("D\ta.txt.dvc", self.staged())
        self.assertIn("?? a.txt", sh(["git", "status", "--porcelain"], self.r).splitlines())
        sh(["git", "add", "a.txt"], self.r)
        self.assertIn("A\ta.txt", self.staged())

    def test_directory(self):
        self.rm("data")
        self.assertFalse((self.r / "data").exists())
        self.assertIn("D\tdata.dvc", self.staged())

    def test_file_inside_a_data_directory(self):
        self.rm("data/x")
        self.assertFalse((self.r / "data" / "x").exists())
        self.assertTrue((self.r / "data" / "y").exists())
        self.assertEqual(W.status(self.r).data_changed, ["data"])

    def test_cached_inside_a_data_directory_is_refused(self):
        with self.assertRaisesRegex(CmfError, "recorded as one piece"):
            self.rm("data/x", cached=True)

    def test_unrecorded_changes_need_force(self):
        (self.r / "a.txt").write_text("new\n")
        with self.assertRaisesRegex(CmfError, "not yet recorded"):
            self.rm("a.txt")
        self.assertTrue((self.r / "a.txt").exists())
        self.rm("a.txt", force=True)
        self.assertFalse((self.r / "a.txt").exists())

    def test_cached_needs_no_force(self):
        (self.r / "a.txt").write_text("new\n")
        self.rm("a.txt", cached=True)
        self.assertEqual((self.r / "a.txt").read_text(), "new\n")

    def test_code_and_unknown_paths_are_refused(self):
        (self.r / "run.py").write_text("x\n")
        sh(["git", "add", "run.py"], self.r)
        with self.assertRaisesRegex(CmfError, "git rm"):
            self.rm("run.py")
        with self.assertRaisesRegex(CmfError, "not tracked as data"):
            self.rm("nope")

    def test_one_bad_path_changes_nothing(self):
        with self.assertRaisesRegex(CmfError, "not tracked as data"):
            self.rm("a.txt", "nope")
        self.assertTrue((self.r / "a.txt").exists())
        self.assertTrue((self.r / "a.txt.dvc").exists())
        self.assertEqual(self.staged(), [])

    def test_pipeline_output_is_refused(self):
        sh(["dvc", "stage", "add", "-q", "-n", "s", "-d", "a.txt", "-o", "out",
            "cp a.txt out"], self.r)
        sh(["dvc", "repro", "-q"], self.r)
        with self.assertRaisesRegex(CmfError, "produced by stage 's'"):
            self.rm("out")

    def test_same_path_twice_and_a_path_inside_a_listed_directory(self):
        self.rm("a.txt", "a.txt", "data/x", "data")
        self.assertFalse((self.r / "a.txt").exists())
        self.assertFalse((self.r / "data").exists())
        self.assertFalse(any("without it" in m for m in self.said))

    def test_never_committed_data_needs_force(self):
        (self.r / "new.h5").write_bytes(b"n" * 10)
        W.add(self.r, ["new.h5"], say=quiet)
        with self.assertRaisesRegex(CmfError, "never committed"):
            self.rm("new.h5")
        self.assertTrue((self.r / "new.h5").exists())
        self.rm("new.h5", force=True)
        self.assertFalse((self.r / "new.h5").exists())
        self.assertFalse((self.r / "new.h5.dvc").exists())

    def test_unrelated_gitignore_edits_are_not_staged(self):
        with open(self.r / ".gitignore", "a") as f:
            f.write("*.tmp\n")
        self.rm("a.txt")
        self.assertNotIn("M\t.gitignore", self.staged())
        self.assertIn("*.tmp", (self.r / ".gitignore").read_text())
        self.assertFalse(self.ignored("a.txt"))
        self.assertTrue(any("left unstaged" in m for m in self.said))

    def test_pipeline_output_in_a_subdirectory_is_refused(self):
        (self.r / "p").mkdir()
        (self.r / "p" / "in").write_text("i\n")
        sh(["dvc", "stage", "add", "-q", "-n", "mk", "-d", "in", "-o", "out", "cp in out"],
           self.r / "p")
        sh(["dvc", "repro", "-q"], self.r / "p")
        with self.assertRaisesRegex(CmfError, "produced by stage 'mk'"):
            self.rm("p/out")

    def test_dvc_file_argument_means_its_output(self):
        self.rm("a.txt.dvc")
        self.assertFalse((self.r / "a.txt").exists())
        self.assertIn("D\ta.txt.dvc", self.staged())

    def test_next_commit_records_the_removal(self):
        self.rm("a.txt")
        W.commit(self.r, "drop a", say=quiet)
        self.assertIn("D\ta.txt.dvc",
                      sh(["git", "show", "--name-status", "--format=", "HEAD"], self.r).splitlines())


PIPELINE = "hello-0123456789ab"


@needs_tools
class TestCommitPointer(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.repo = make_repo(Path(self.td.name) / "r", files={"a.txt": "a\n"})
        (self.repo / ".gitignore").write_text("/mlmd\n")
        sh(["git", "add", ".gitignore"], self.repo)
        sh(["git", "commit", "-q", "-m", "ignore mlmd"], self.repo)
        for p in (mock.patch.object(pointer.cmfapi, "available", return_value=True),
                  mock.patch.object(pointer.cmfapi, "ensure_identities",
                                    return_value=[NS(label="hello", server_name=PIPELINE,
                                                     uuid="0" * 32)])):
            p.start()
            self.addCleanup(p.stop)

    def test_commit_includes_pointer(self):
        (self.repo / "mlmd").write_bytes(b"")
        W.commit(self.repo, "m", say=quiet)
        self.assertEqual(sh(["git", "show", "HEAD:.fdp/pipelines"], self.repo), PIPELINE + "\n")

    def test_commit_with_paths_includes_pointer(self):
        (self.repo / "mlmd").write_bytes(b"")
        (self.repo / "code.py").write_text("x = 1\n")
        sh(["git", "add", "code.py"], self.repo)
        W.commit(self.repo, "m", paths=["code.py"], say=quiet)
        files = sh(["git", "show", "--name-only", "--format=", "HEAD"], self.repo).split()
        self.assertEqual(sorted(files), [".fdp/pipelines", "code.py"])

    def test_identity_written_into_tracked_mlmd_is_committed(self):
        repo = make_repo(Path(self.td.name) / "t", files={"mlmd": "v1\n"})
        before = sh(["git", "show", "HEAD:mlmd.dvc"], repo)

        def write_identity(mlmd):
            Path(mlmd).write_text("v1 + identity\n")
            return [NS(label="hello", server_name=PIPELINE, uuid="0" * 32)]

        with mock.patch.object(pointer.cmfapi, "ensure_identities", side_effect=write_identity):
            W.commit(repo, "m", say=quiet)
        files = sh(["git", "show", "--name-only", "--format=", "HEAD"], repo).split()
        self.assertEqual(sorted(files), [".fdp/pipelines", "mlmd.dvc"])
        self.assertNotEqual(sh(["git", "show", "HEAD:mlmd.dvc"], repo), before)
        self.assertEqual(sh(["dvc", "status", "-q"], repo).strip(), "")

    def test_old_repo_commit_ignores_and_commits_gitignore(self):
        repo = make_repo(Path(self.td.name) / "o", files={"a.txt": "a\n"})
        (repo / "mlmd").write_bytes(b"\0" * 2_000_000)
        self.assertEqual([p for p, _ in W.status(repo).probably_data], ["mlmd"])
        W.commit(repo, "m", say=quiet)
        files = sh(["git", "show", "--name-only", "--format=", "HEAD"], repo).split()
        self.assertEqual(sorted(files), [".fdp/pipelines", ".gitignore"])
        self.assertEqual(sh(["git", "show", "HEAD:.gitignore"], repo).split("\n").count("/mlmd"), 1)
        self.assertEqual(W.status(repo).probably_data, [])
        self.assertEqual(sh(["git", "status", "--porcelain"], repo), "")

    def test_old_repo_commit_with_paths_includes_gitignore(self):
        repo = make_repo(Path(self.td.name) / "p", files={"a.txt": "a\n"})
        (repo / "mlmd").write_bytes(b"")
        (repo / "code.py").write_text("x = 1\n")
        sh(["git", "add", "code.py"], repo)
        W.commit(repo, "m", paths=["code.py"], say=quiet)
        files = sh(["git", "show", "--name-only", "--format=", "HEAD"], repo).split()
        self.assertEqual(sorted(files), [".fdp/pipelines", ".gitignore", "code.py"])

    def test_staged_mlmd_is_refused_with_cmf_advice(self):
        repo = make_repo(Path(self.td.name) / "s", files={"a.txt": "a\n"})
        (repo / "mlmd").write_bytes(b"\0" * 2_000_000)
        sh(["git", "add", "mlmd"], repo)
        with self.assertRaises(CmfError) as cm:
            W.commit(repo, "m", say=quiet)
        self.assertIn("git rm --cached mlmd", str(cm.exception))
        self.assertNotIn("fdp add mlmd", str(cm.exception))

    def test_no_mlmd_no_pointer(self):
        (self.repo / "code.py").write_text("x = 1\n")
        sh(["git", "add", "code.py"], self.repo)
        W.commit(self.repo, "m", say=quiet)
        self.assertNotIn(".fdp/pipelines", sh(["git", "ls-files"], self.repo).split())


if __name__ == "__main__":
    unittest.main()
