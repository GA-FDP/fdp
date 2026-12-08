import hashlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from fdp.cmf import CmfError
from fdp.cmf import folder as F
from fdp.cmf import share as SH
from cmf_helpers import fake_session, jwt, needs_tools, no_token_in_tree, sh
from cmf_fake_origin import FakeOrigin


def tree(root, files):
    for rel, data in files.items():
        p = Path(root) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


class TestWalk(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.d = Path(self.td.name) / "results"
        tree(self.d, {"a.txt": b"A", "sub/b.txt": b"B", "empty": b""})

    def tearDown(self):
        self.td.cleanup()

    def test_entries_sorted_with_md5_and_stat(self):
        es = F.walk(self.d)
        self.assertEqual([e.relpath for e in es], ["a.txt", "empty", "sub/b.txt"])
        a = es[0]
        self.assertEqual(a.md5, hashlib.md5(b"A").hexdigest())
        self.assertEqual(a.size, 1)
        self.assertEqual(a.path, self.d.resolve() / "a.txt")  # walk resolves top (macOS /var -> /private/var)
        self.assertEqual(a.mtime_ns, os.stat(self.d / "a.txt").st_mtime_ns)

    def test_refuses_symlinks(self):
        (self.d / "link").symlink_to(self.d / "a.txt")
        with self.assertRaisesRegex(CmfError, "link.*symlink"):
            F.walk(self.d)

    def test_refuses_symlinked_dir(self):
        (self.d / "ld").symlink_to(self.d / "sub")
        with self.assertRaisesRegex(CmfError, "ld.*symlink"):
            F.walk(self.d)

    def test_refuses_fifo(self):
        os.mkfifo(self.d / "pipe")
        with self.assertRaisesRegex(CmfError, "pipe.*not a regular file"):
            F.walk(self.d)

    def test_refuses_a_repo(self):
        (self.d / ".git").mkdir()
        with self.assertRaisesRegex(CmfError, r"\.git: the folder contains a repository \(\.git\)"):
            F.walk(self.d)

    def test_refuses_hg(self):
        (self.d / "sub" / ".hg").mkdir()
        with self.assertRaisesRegex(CmfError, r"sub/\.hg: the folder contains a repository"):
            F.walk(self.d)

    def test_refuses_dvcignore_at_any_depth(self):
        tree(self.d, {"sub/.dvcignore": b"x"})
        with self.assertRaisesRegex(CmfError, r"sub/\.dvcignore: .dvcignore files cannot"):
            F.walk(self.d)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_unreadable_dir(self):
        os.chmod(self.d / "sub", 0)
        try:
            with self.assertRaisesRegex(CmfError, "sub: cannot read directory"):
                F.walk(self.d)
        finally:
            os.chmod(self.d / "sub", 0o755)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_unreadable_file(self):
        os.chmod(self.d / "a.txt", 0)
        try:
            with self.assertRaisesRegex(CmfError, "a.txt: cannot read"):
                F.walk(self.d)
        finally:
            os.chmod(self.d / "a.txt", 0o644)

    def test_fifo_swapped_in_before_hashing_does_not_hang(self):
        orig = F._scan

        def swap(path, rel):
            if rel == "a.txt":
                os.unlink(path)
                os.mkfifo(path)
            return orig(path, rel)

        def boom(*_):
            raise AssertionError("walk hung on a FIFO")

        F._scan = swap
        old = signal.signal(signal.SIGALRM, boom)
        signal.alarm(10)
        try:
            with self.assertRaisesRegex(CmfError, "a.txt is not a regular file"):
                F.walk(self.d)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)
            F._scan = orig

    def test_symlink_swapped_in_before_hashing_is_refused(self):
        orig = F._scan

        def swap(path, rel):
            if rel == "a.txt":
                os.unlink(path)
                os.symlink(self.d / "sub" / "b.txt", path)
            return orig(path, rel)

        F._scan = swap
        try:
            with self.assertRaisesRegex(CmfError, "a.txt is a symlink"):
                F.walk(self.d)
        finally:
            F._scan = orig

    def test_top_symlink_is_followed(self):
        link = Path(self.td.name) / "proj"
        link.symlink_to(self.d)
        es = F.walk(link)
        self.assertEqual([e.relpath for e in es], ["a.txt", "empty", "sub/b.txt"])

    def test_long_jwt_across_chunk_boundary(self):
        tok = jwt(sub="a" * 4500).encode()
        self.assertGreater(len(tok), 6000)
        tree(self.d, {"big.txt": b"x" * (F._CHUNK - 3000) + tok})
        with self.assertRaisesRegex(CmfError, "big.txt"):
            F.walk(self.d)

    def test_refuses_jwt_shaped_name(self):
        name = jwt(sub="alice")
        tree(self.d, {name: b"x"})
        with self.assertRaisesRegex(CmfError, "JWT-shaped file name"):
            F.walk(self.d)

    def test_refuses_non_utf8_name(self):
        try:
            with open(os.path.join(os.fsencode(self.d), b"bad\xff"), "wb") as fh:
                fh.write(b"x")
        except OSError:
            self.skipTest("filesystem refuses the name")
        with self.assertRaisesRegex(CmfError, "not valid UTF-8"):
            F.walk(self.d)

    def test_refuses_empty(self):
        e = Path(self.td.name) / "e"
        (e / "only-dirs").mkdir(parents=True)
        with self.assertRaisesRegex(CmfError, "no files"):
            F.walk(e)

    def test_refuses_not_a_dir(self):
        with self.assertRaisesRegex(CmfError, "not a directory"):
            F.walk(self.d / "a.txt")
        with self.assertRaisesRegex(CmfError, "no such directory"):
            F.walk(self.d / "nope")

    def test_refuses_jwt_in_content_even_across_chunks(self):
        tok = jwt(sub="alice").encode()
        tree(self.d, {"notes.txt": b"x" * (F._CHUNK - 20) + tok + b"\n"})
        with self.assertRaisesRegex(CmfError, "notes.txt"):
            F.walk(self.d)

    def test_refuses_bad_names(self):
        tree(self.d, {"bad\nname": b"x"})
        with self.assertRaisesRegex(CmfError, "bad path"):
            F.walk(self.d)

    def test_file_limit(self):
        old = F.MAX_FILES
        F.MAX_FILES = 2
        try:
            with self.assertRaisesRegex(CmfError, "more than 2 files"):
                F.walk(self.d)
        finally:
            F.MAX_FILES = old

    def test_changed(self):
        es = F.walk(self.d)
        self.assertEqual(F.changed(es), [])
        (self.d / "a.txt").write_bytes(b"AA")
        (self.d / "empty").unlink()
        self.assertEqual(F.changed(es), ["a.txt", "empty"])

    def _replace_same_mtime(self, rel):
        p = self.d / rel
        old = os.stat(p)
        tmp = self.d / "tmp-new"
        tmp.write_bytes(b"Z" * old.st_size)
        os.utime(tmp, ns=(old.st_atime_ns, old.st_mtime_ns))
        os.replace(tmp, p)

    def test_changed_flags_same_size_same_mtime_replace(self):
        es = F.walk(self.d)
        self._replace_same_mtime("a.txt")
        self.assertEqual(F.changed(es), ["a.txt"])

    def test_changed_flags_symlink_swap(self):
        es = F.walk(self.d)
        (self.d / "a.txt").unlink()
        (self.d / "a.txt").symlink_to(self.d / "sub" / "b.txt")
        self.assertEqual(F.changed(es), ["a.txt"])

    def test_changed_flags_dir_replaced_by_file(self):
        es = F.walk(self.d)
        shutil.rmtree(self.d / "sub")
        (self.d / "sub").write_bytes(b"f")
        self.assertEqual(F.changed(es), ["sub/b.txt"])

    def test_open_entry_accepts_unchanged(self):
        e = F.walk(self.d)[0]
        fd = F.open_entry(e)
        try:
            self.assertEqual(os.read(fd, 10), b"A")
        finally:
            os.close(fd)

    def test_open_entry_refuses_symlink_swap(self):
        es = F.walk(self.d)
        (self.d / "a.txt").unlink()
        (self.d / "a.txt").symlink_to(self.d / "sub" / "b.txt")
        with self.assertRaisesRegex(CmfError, "a.txt changed since it was hashed; run it again"):
            F.open_entry(es[0])

    def test_open_entry_refuses_same_mtime_replace(self):
        es = F.walk(self.d)
        self._replace_same_mtime("a.txt")
        with self.assertRaisesRegex(CmfError, "changed since it was hashed"):
            F.open_entry(es[0])


class TestDirObject(unittest.TestCase):
    def test_format(self):
        es = [F.Entry("b", Path("/x/b"), 1, 0, "2" * 32), F.Entry("a", Path("/x/a"), 1, 0, "1" * 32)]
        body, name = F.dir_object(es)
        self.assertEqual(json.loads(body), [{"md5": "1" * 32, "relpath": "a"},
                                            {"md5": "2" * 32, "relpath": "b"}])
        self.assertEqual(name, hashlib.md5(body).hexdigest() + ".dir")

    @needs_tools
    def test_matches_dvc_add(self):
        with tempfile.TemporaryDirectory() as td:
            r = Path(td)
            tree(r / "data", {"a.txt": b"A", "sub/b.txt": b"B", "empty": b"",
                              "ünï code.txt": b"U",
                              "a-b": b"1", "a/b": b"2", "a0": b"3"})
            subprocess.run(["git", "init", "-q"], cwd=r, check=True)
            subprocess.run(["dvc", "init", "-q"], cwd=r, check=True)
            subprocess.run(["dvc", "add", "-q", "data"], cwd=r, check=True)
            es = F.walk(r / "data")
            body, name = F.dir_object(es)
            self.assertEqual(F.dvc_file(name, es), (r / "data.dvc").read_text())
            cached = r / ".dvc" / "cache" / "files" / "md5" / name[:2] / name[2:]
            self.assertEqual(cached.read_bytes(), body)


@needs_tools
class TestPublish(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        base = Path(self.td.name)
        self.env = unittest.mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(base / "xdg")})
        self.env.start()
        self.origin = FakeOrigin(base / "root")
        self.s = fake_session(self.origin.url)
        self.d = base / "results"
        tree(self.d, {"fit.h5": b"fit", "sub/b.txt": b"B", "README.md": b"Fits by hand.\n"})
        self.out = []

    def tearDown(self):
        self.env.stop()
        self.origin.close()
        self.td.cleanup()

    def _pub(self, **kw):
        kw.setdefault("title", "HL fits")
        kw.setdefault("poll", 0)
        return F.publish(self.s, self.d, kw.pop("name", "hl-fits"), say=self.out.append, **kw)

    def _requests(self):
        return list(self.origin.path("/users/alice").glob(".requests/*/request.yaml"))

    def test_state_dir_under_xdg_data_home(self):
        self.assertEqual(F.state_dir("d3d", "x"),
                         Path(self.td.name) / "xdg" / "fdp" / "shares" / "d3d" / "x")

    def test_publishes_without_copying(self):
        res = self._pub()
        self.assertEqual(res["status"], "ok")
        repo = F.state_dir(self.s.device, "hl-fits")
        self.assertTrue(str(repo).startswith(self.td.name))
        self.assertFalse((repo / "data").exists())                    # pointer only
        cache = repo / ".dvc" / "cache" / "files" / "md5"
        self.assertEqual([p.suffix for p in cache.rglob("*") if p.is_file()], [".dir"])
        store = self.origin.path("/cmf/store/files/md5")
        md5 = hashlib.md5(b"fit").hexdigest()
        self.assertEqual((store / md5[:2] / md5[2:]).read_bytes(), b"fit")
        req = self.origin.last_request
        self.assertEqual(req["schema"], "share-request-2")
        self.assertEqual((req["title"], req["source"]), ("HL fits", "folder"))
        self.assertEqual(req["description"], "Fits by hand.\n")
        self.assertNotIn("upstream", req)
        self.assertTrue(any("readable by every DIII-D member" in m for m in self.out))
        self.assertTrue(any("3 files" in m for m in self.out))

    def test_commits_as_the_login_with_readme(self):
        self._pub()
        repo = F.state_dir(self.s.device, "hl-fits")
        author = sh(["git", "log", "-1", "--format=%an <%ae>"], repo).strip()
        self.assertEqual(author, "alice <alice@users.fdp.invalid>")
        self.assertIn("# HL fits", (repo / "README.md").read_text())
        self.assertEqual(sh(["git", "ls-files"], repo).split(),
                         sorted([".dvc/.gitignore", ".dvc/config", ".dvcignore",
                                 ".gitignore", "README.md", "data.dvc"]))

    def test_republish_adds_a_commit_and_skips_unchanged(self):
        self._pub()
        (self.d / "fit.h5").write_bytes(b"fit2")
        self.out.clear()
        self._pub()
        repo = F.state_dir(self.s.device, "hl-fits")
        self.assertEqual(sh(["git", "rev-list", "--count", "HEAD"], repo).strip(), "2")
        self.assertTrue(any("2 of 4 objects" in m for m in self.out))   # new fit.h5 + new .dir

    def _versions(self, name="hl-fits"):
        d = self.origin.path(f"/users/alice/{name}")
        return sorted(p.name for p in d.iterdir() if p.name != "tags") if d.is_dir() else []

    def _head(self, name="hl-fits"):
        return sh(["git", "rev-parse", "HEAD"], F.state_dir(self.s.device, name)).strip()

    def test_unchanged_does_nothing(self):                                    # (d)
        self._pub()
        (version,) = self._versions()
        self.out.clear()
        self.assertIsNone(self._pub())
        self.assertTrue(any(f"unchanged since {version}; nothing to do" in m for m in self.out))
        self.assertEqual(self._versions(), [version])

    def test_request_put_failure_then_rerun_shares_once(self):                # (a)
        real = SH.request

        def fail_request(method, url, *a, **k):
            if method == "PUT" and url.endswith("/request.yaml"):
                return 500, b""
            return real(method, url, *a, **k)
        with unittest.mock.patch.object(SH, "request", fail_request):
            with self.assertRaisesRegex(CmfError, "uploading the request: HTTP 500"):
                self._pub()
        self.assertEqual(self._versions(), [])
        commit = self._head()
        rids = sorted(p.name for p in self.origin.path("/users/alice/.requests").iterdir())
        res = self._pub()
        self.assertEqual(res["status"], "ok")
        self.assertEqual(self._head(), commit)                  # the same commit is shared
        self.assertEqual(len(self._versions()), 1)
        self.assertEqual(sorted(p.name for p in self.origin.path("/users/alice/.requests")
                                .iterdir()), rids)              # under the same request id
        self.assertEqual(self.origin.last_request["commit"], commit)

    def test_tag_conflict_then_rerun_with_another_tag(self):                  # (b)
        self._pub(tag="v1")
        (self.d / "fit.h5").write_bytes(b"fit2")
        with self.assertRaisesRegex(CmfError, "tag v1 already names"):
            self._pub(tag="v1")
        commit = self._head()
        res = self._pub(tag="v2")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(self._head(), commit)
        self.assertEqual(self.origin.last_request["commit"], commit)
        self.assertEqual(self.origin.last_request["tag"], "v2")
        v2 = self.origin.path("/users/alice/hl-fits/tags/v2").read_text().strip()
        self.assertTrue(v2.endswith("-" + commit[:7]))
        self.assertEqual(len(self._versions()), 2)

    def test_published_but_tag_failed_then_rerun_does_nothing(self):          # (c)
        self.origin.tag_fails_after_publish = True
        with self.assertRaisesRegex(CmfError, "published and permanent"):
            self._pub(tag="v1")
        (version,) = self._versions()
        self.out.clear()
        self.assertIsNone(self._pub(tag="v1"))
        self.assertTrue(any(f"unchanged since {version}; nothing to do" in m for m in self.out))
        self.assertEqual(self._versions(), [version])

    def test_readme_only_change_publishes_a_new_version(self):                # (e)
        self._pub()
        (self.d / "README.md").write_bytes(b"Fits by hand, revised.\n")
        res = self._pub()
        self.assertEqual(res["status"], "ok")
        self.assertEqual(len(self._versions()), 2)
        self.assertEqual(self.origin.last_request["description"], "Fits by hand, revised.\n")

    def test_unshared_commit_needs_the_folder_unchanged(self):
        real = SH.request

        def fail_request(method, url, *a, **k):
            if method == "PUT" and url.endswith("/request.yaml"):
                return 500, b""
            return real(method, url, *a, **k)
        with unittest.mock.patch.object(SH, "request", fail_request):
            with self.assertRaises(CmfError):
                self._pub()
        # a partial earlier upload is completed on the rerun
        md5 = hashlib.md5(b"fit").hexdigest()
        (self.origin.path(f"/cmf/store/files/md5/{md5[:2]}/{md5[2:]}")).unlink()
        self.assertEqual(self._pub()["status"], "ok")
        self.assertEqual(self.origin.path(f"/cmf/store/files/md5/{md5[:2]}/{md5[2:]}")
                         .read_bytes(), b"fit")

    def test_upload_error_names_the_relpath(self):
        real = F.upload

        def upload_appending(session, objs, **k):
            import fdp.cmf.http as H
            fdopen = os.fdopen

            target = self.d / "sub" / "b.txt"

            class Appending:                  # appends on the first read, after put_file's fstat
                def __init__(self, fh):
                    self.fh, self.done = fh, False

                def read(self, n=-1):
                    if not self.done:
                        self.done = True
                        with open(target, "ab") as out:
                            out.write(b"more")
                    return self.fh.read(n)

                def fileno(self):
                    return self.fh.fileno()

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    self.fh.close()

            def appending(fd, mode):
                return Appending(fdopen(fd, mode))
            sub = [o for o in objs if o.label == "sub/b.txt"]
            self.assertEqual(len(sub), 1)
            with unittest.mock.patch.object(H.os, "fdopen", appending):
                return real(session, sub, **k)
        with unittest.mock.patch.object(F, "upload", upload_appending):
            with self.assertRaisesRegex(CmfError, "^sub/b.txt changed while it was being uploaded"):
                self._pub()

    def test_description_flag_beats_readme_and_none_refuses(self):
        self._pub(description="Given.")
        self.assertEqual(self.origin.last_request["description"], "Given.")
        (self.d / "README.md").unlink()
        with self.assertRaisesRegex(CmfError, "--description"):
            self._pub(name="other")

    def test_crlf_readme_is_normalised(self):
        (self.d / "README.md").write_bytes(b"Fits by hand.\r\nSecond line.\rThird.\r\n")
        self.assertEqual(self._pub()["status"], "ok")
        self.assertEqual(self.origin.last_request["description"],
                         "Fits by hand.\nSecond line.\nThird.\n")

    def test_overlong_readme_names_readme_and_suggests_description(self):
        (self.d / "README.md").write_text("x" * 9000 + "\n")
        with self.assertRaisesRegex(CmfError, r"^README\.md can't be used as the description "
                                    r"\(.*8192.*\); pass --description"):
            self._pub()
        self.assertEqual(self._commits(), 0)
        self.assertEqual(self._pub(description="short")["status"], "ok")

    def test_control_character_in_readme_names_readme(self):
        (self.d / "README.md").write_text("bell \x07 here\n")
        with self.assertRaisesRegex(CmfError, r"^README\.md can't be used as the description "
                                    r"\(.*control.*\); pass --description"):
            self._pub()

    def test_publish_recovers_from_a_repo_left_without_dvc(self):
        repo = F.state_dir(self.s.device, "hl-fits")
        repo.mkdir(parents=True)
        sh(["git", "init", "-q"], repo)                 # interrupted before dvc init
        self.assertEqual(self._pub()["status"], "ok")
        self.assertIn("data.dvc", sh(["git", "ls-files"], repo).split())

    def test_publish_recovers_from_a_half_made_dvc_dir(self):
        repo = F.state_dir(self.s.device, "hl-fits")
        (repo / ".dvc").mkdir(parents=True)
        sh(["git", "init", "-q"], repo)
        self.assertEqual(self._pub()["status"], "ok")
        self.assertEqual(sh(["git", "ls-files"], repo).split(),
                         sorted([".dvc/.gitignore", ".dvc/config", ".dvcignore",
                                 ".gitignore", "README.md", "data.dvc"]))

    def test_git_template_dir_is_ignored(self):
        tmpl = Path(self.td.name) / "tmpl"
        (tmpl / "info").mkdir(parents=True)
        (tmpl / "info" / "exclude").write_text("*.md\n*.dvc\n")
        with unittest.mock.patch.dict(os.environ, {"GIT_TEMPLATE_DIR": str(tmpl)}):
            self.assertEqual(self._pub()["status"], "ok")
        repo = F.state_dir(self.s.device, "hl-fits")
        files = sh(["git", "ls-files"], repo).split()
        self.assertIn("README.md", files)
        self.assertIn("data.dvc", files)

    def test_title_required(self):
        with self.assertRaisesRegex(CmfError, "title"):
            self._pub(title="")

    def test_bad_name_refused_before_any_state(self):
        with self.assertRaisesRegex(CmfError, "NAME"):
            self._pub(name="../evil")
        self.assertFalse((Path(self.td.name) / "xdg").exists())

    def test_folder_changed_before_upload_refuses(self):
        # open_entry re-checks each file at upload time
        real = F.upload

        def touch_then_upload(*a, **k):
            (self.d / "fit.h5").write_bytes(b"changed!")
            return real(*a, **k)
        with unittest.mock.patch.object(F, "upload", touch_then_upload):
            with self.assertRaisesRegex(CmfError, "fit.h5 changed since it was hashed"):
                self._pub()
        self.assertFalse(self._requests())

    def test_folder_changed_during_upload_refuses(self):
        # the changed() check after the upload is the second line
        real = F.upload

        def upload_then_touch(*a, **k):
            n = real(*a, **k)
            (self.d / "fit.h5").write_bytes(b"changed!")
            return n
        with unittest.mock.patch.object(F, "upload", upload_then_touch):
            with self.assertRaisesRegex(CmfError, "changed while"):
                self._pub()
        self.assertFalse(self._requests())
        # the commit was undone, so the next run publishes instead of "nothing to do"
        self.assertEqual(self._pub()["status"], "ok")

    def test_file_swapped_for_symlink_is_never_read(self):
        secret = Path(self.td.name) / "secret"
        secret.write_bytes(b"not for sharing")
        real = F.upload

        def swap_then_upload(*a, **k):
            (self.d / "fit.h5").unlink()
            (self.d / "fit.h5").symlink_to(secret)
            return real(*a, **k)
        with unittest.mock.patch.object(F, "upload", swap_then_upload):
            with self.assertRaisesRegex(CmfError, "fit.h5 changed since it was hashed"):
                self._pub()
        md5 = hashlib.md5(b"not for sharing").hexdigest()
        self.assertFalse(self.origin.path(f"/cmf/store/files/md5/{md5[:2]}/{md5[2:]}").exists())
        for p in self.origin.root.rglob("*"):
            if p.is_file():
                self.assertNotIn(b"not for sharing", p.read_bytes(), p)
        self.assertFalse(self._requests())

    def test_upload_failure_undoes_the_commit(self):
        real = F.upload
        calls = []

        def boom_once(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise CmfError("boom")
            return real(*a, **k)
        with unittest.mock.patch.object(F, "upload", boom_once):
            with self.assertRaisesRegex(CmfError, "boom"):
                self._pub()
            repo = F.state_dir(self.s.device, "hl-fits")
            no_head = subprocess.run(["git", "rev-parse", "-q", "--verify", "HEAD"], cwd=repo,
                                     capture_output=True)
            self.assertNotEqual(no_head.returncode, 0)        # the first commit is gone
            res = self._pub()
        self.assertEqual(res["status"], "ok")
        self.assertEqual(sh(["git", "rev-list", "--count", "HEAD"], repo).strip(), "1")

    def test_upload_failure_on_republish_resets_to_the_previous_commit(self):
        self._pub()
        repo = F.state_dir(self.s.device, "hl-fits")
        first = sh(["git", "rev-parse", "HEAD"], repo).strip()
        (self.d / "fit.h5").write_bytes(b"fit2")
        with unittest.mock.patch.object(F, "upload", side_effect=CmfError("boom")):
            with self.assertRaisesRegex(CmfError, "boom"):
                self._pub()
        self.assertEqual(sh(["git", "rev-parse", "HEAD"], repo).strip(), first)
        self.assertEqual(self._pub()["status"], "ok")
        self.assertEqual(sh(["git", "rev-list", "--count", "HEAD"], repo).strip(), "2")

    def _commits(self, name="hl-fits"):
        repo = F.state_dir(self.s.device, name)
        if not repo.is_dir():
            return 0
        r = subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=repo,
                           capture_output=True, text=True)
        return int(r.stdout.strip()) if r.returncode == 0 else 0

    def test_jwt_in_description_refused_before_any_commit(self):            # P1
        tok = jwt(sub="x")
        with self.assertRaisesRegex(CmfError, "the description contains a JWT") as cm:
            self._pub(description="see " + tok)
        self.assertNotIn(tok[:20], str(cm.exception))
        self.assertEqual(self._commits(), 0)
        self.assertEqual(self._pub(description="clean now")["status"], "ok")

    def test_jwt_in_readme_refused(self):
        (self.d / "README.md").write_text("token " + jwt(sub="x") + "\n")
        with self.assertRaisesRegex(CmfError, "JWT"):
            self._pub()
        self.assertEqual(self._commits(), 0)

    def _global_git(self, text):
        home = Path(self.td.name) / "home"
        (home / ".config" / "git").mkdir(parents=True, exist_ok=True)
        (home / ".gitconfig").write_text(text)
        return unittest.mock.patch.dict(os.environ, {
            "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")})

    def test_global_hooks_do_not_run(self):                                  # P2
        hooks = Path(self.td.name) / "hooks"
        hooks.mkdir()
        marker = Path(self.td.name) / "hook-ran"
        (hooks / "pre-commit").write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
        (hooks / "pre-commit").chmod(0o755)
        with self._global_git(f"[core]\n\thooksPath = {hooks}\n"):
            self.assertEqual(self._pub()["status"], "ok")
        self.assertFalse(marker.exists())

    def test_global_gpgsign_does_not_stop_publish(self):                    # P2
        with self._global_git("[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = /bin/false\n"):
            self.assertEqual(self._pub()["status"], "ok")

    def test_git_config_env_is_ignored(self):
        g = Path(self.td.name) / "gitconfig"
        g.write_text("[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = /bin/false\n")
        with unittest.mock.patch.dict(os.environ, {
                "GIT_CONFIG_GLOBAL": str(g), "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "commit.gpgsign", "GIT_CONFIG_VALUE_0": "true"}):
            self.assertEqual(self._pub()["status"], "ok")

    def test_author_and_committer_env_do_not_leak(self):
        with unittest.mock.patch.dict(os.environ, {
                "GIT_AUTHOR_NAME": "Real Person", "GIT_AUTHOR_EMAIL": "real@person.example",
                "GIT_AUTHOR_DATE": "2001-01-01T00:00:00Z",
                "GIT_COMMITTER_NAME": "Real Person",
                "GIT_COMMITTER_EMAIL": "real@person.example",
                "GIT_COMMITTER_DATE": "2001-01-01T00:00:00Z"}):
            self.assertEqual(self._pub()["status"], "ok")
        repo = F.state_dir(self.s.device, "hl-fits")
        who = sh(["git", "log", "-1", "--format=%an <%ae>|%cn <%ce>|%ad"], repo).strip()
        self.assertEqual(who.split("|")[:2], ["alice <alice@users.fdp.invalid>"] * 2)
        self.assertNotIn("2001", who)
        bundle = next(self.origin.path("/users/alice/hl-fits").glob("*/repo.bundle"))
        self.assertNotIn(b"real@person.example", bundle.read_bytes())

    def test_inherited_git_dir_is_left_alone(self):
        other = Path(self.td.name) / "other"
        other.mkdir()
        sh(["git", "init", "-q"], other)
        before = sorted(p.relative_to(other).as_posix() for p in other.rglob("*"))
        with unittest.mock.patch.dict(os.environ, {
                "GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other),
                "GIT_INDEX_FILE": str(other / ".git" / "index")}):
            self.assertEqual(self._pub()["status"], "ok")
        self.assertEqual(sorted(p.relative_to(other).as_posix() for p in other.rglob("*")),
                         before)
        self.assertEqual(self._commits(), 1)

    def test_hidden_repo_env_drops_git_template_dir(self):
        from fdp.cmf.repo import git_env
        hidden = F.state_dir("d3d", "probe")
        hidden.mkdir(parents=True)
        with unittest.mock.patch.dict(os.environ, {"GIT_TEMPLATE_DIR": "/somewhere"}):
            self.assertFalse("GIT_TEMPLATE_DIR" in git_env(hidden))
            self.assertIsNone(git_env(Path(self.td.name)))       # a user's repo inherits it

    def test_user_repo_keeps_the_user_config(self):
        from fdp.cmf.repo import run
        g = Path(self.td.name) / "gitconfig"
        g.write_text("[fdptest]\n\tmarker = yes\n")
        user = Path(self.td.name) / "userrepo"
        user.mkdir()
        sh(["git", "init", "-q"], user)
        with unittest.mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(g)}):
            self.assertEqual(run(["git", "config", "fdptest.marker"], user).stdout.strip(),
                             "yes")
            hidden = F.state_dir("d3d", "probe")
            hidden.mkdir(parents=True)
            sh(["git", "init", "-q"], hidden)
            self.assertNotEqual(run(["git", "config", "fdptest.marker"], hidden,
                                    check=False).returncode, 0)

    def test_interrupt_between_unset_and_record(self):                       # P3
        real = SH.config_set

        def boom(repo, key, value):
            if key.startswith("fdp-shared."):
                raise KeyboardInterrupt
            return real(repo, key, value)
        with unittest.mock.patch.object(SH, "config_set", boom):
            with self.assertRaises(KeyboardInterrupt):
                self._pub()
        self.assertEqual(len(self._versions()), 1)
        self.assertEqual(self._pub()["status"], "ok")           # resumes the request
        self.assertEqual(len(self._versions()), 1)

    def test_interrupt_at_unset_then_rerun_does_nothing(self):
        with unittest.mock.patch.object(SH, "config_unset", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._pub()
        (version,) = self._versions()
        self.out.clear()
        self.assertIsNone(self._pub())
        self.assertTrue(any(f"unchanged since {version}; nothing to do" in m for m in self.out))
        self.assertEqual(self._versions(), [version])

    def test_truncated_dir_in_the_cache_is_rewritten(self):                  # P4
        body, dmd5 = F.dir_object(F.walk(self.d))
        repo = F._hidden_repo(self.s, "hl-fits")
        cache = Path(sh(["dvc", "cache", "dir"], repo).strip())
        p = cache / "files" / "md5" / dmd5[:2] / dmd5[2:]
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body[:5])
        self.assertEqual(self._pub()["status"], "ok")
        self.assertEqual(p.read_bytes(), body)
        self.assertEqual(self.origin.path(f"/cmf/store/files/md5/{dmd5[:2]}/{dmd5[2:]}")
                         .read_bytes(), body)

    def test_tag_on_an_already_shared_commit_is_not_applied(self):
        self._pub()
        (version,) = self._versions()
        self.out.clear()
        self.assertIsNone(self._pub(tag="v9"))
        self.assertTrue(any("tag v9 was not applied" in m and version in m for m in self.out),
                        self.out)
        self.assertFalse(self.origin.path("/users/alice/hl-fits/tags/v9").exists())

    def test_same_tag_on_an_already_shared_commit_is_quiet(self):
        self._pub(tag="v1")
        self.out.clear()
        self.assertIsNone(self._pub(tag="v1"))
        self.assertFalse(any("not applied" in m for m in self.out))

    def test_keyboard_interrupt_during_upload_undoes_the_commit(self):
        with unittest.mock.patch.object(F, "upload", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._pub()
        self.assertEqual(self._commits(), 0)
        self.assertEqual(self._pub()["status"], "ok")

    def test_no_wait_then_rerun_resumes(self):
        self.origin.result_after = 1
        self.assertIsNone(self._pub(wait=False))
        self.assertTrue(any("Pending" in m for m in self.out))
        self.assertEqual(self._pub()["status"], "ok")
        self.assertEqual(len(self._versions()), 1)
        puts = [r for r in self.origin.requests
                if r[0] == "PUT" and (r[1] or "").endswith("/request.yaml")]
        self.assertEqual(len(puts), 1)

    def test_no_token_lands_in_the_hidden_repo(self):
        self._pub()
        self.assertEqual(no_token_in_tree(F.state_dir(self.s.device, "hl-fits")), [])


if __name__ == "__main__":
    unittest.main()
