import hashlib
import json
import os
from pathlib import Path
import tarfile
import tempfile
import time
import threading
import unittest
import urllib.error
import urllib.request
import sys
import subprocess
import shutil
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from repohub import Hub, Handler, ThreadingHTTPServer, snapshot, sha256, workspace_id, git_info, atomic_json, cloud_status, archive_manifest, content_manifest, utc_now, tree_entries, verify_current, SourceChanged


class HubTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.repos = self.base / "repos"
        self.repo = self.repos / "Example"
        self.repo.mkdir(parents=True)
        (self.repo / "work.txt").write_text("unsaved-to-git work")
        (self.repo / ".git").mkdir()
        (self.repo / ".git" / "marker").write_text("history")
        (self.repo / "ignored").mkdir()
        (self.repo / "ignored" / "cache.txt").write_text("ignored but included")
        self.backups = self.base / "cloud" / "Snapshots"
        self.backups.parent.mkdir()
        self.hub = Hub({"repos_root": str(self.repos), "backup_root": str(self.backups),
                        "state_dir": str(self.base / "state"), "retention": "latest"})

    def tearDown(self):
        self.temp.cleanup()

    def test_scan_publishes_completed_repo_without_refreshing_pending_repo(self):
        other = self.repos / "ZSlow"
        other.mkdir()
        (other / "work.txt").write_text("other")
        self.hub.scan()
        previous = {row['name']: row['scan_checked_at'] for row in self.hub.status['repos']}
        entered, release = threading.Event(), threading.Event()
        errors = []
        def slow_tree(path):
            if Path(path).resolve() == other.resolve():
                entered.set()
                if not release.wait(10):
                    raise TimeoutError('test scan blocked')
            return tree_entries(path)
        def run_scan():
            try:
                self.hub.scan()
            except Exception as error:
                errors.append(error)
        with patch('repohub.tree_entries', side_effect=slow_tree):
            worker = threading.Thread(target=run_scan)
            worker.start()
            try:
                self.assertTrue(entered.wait(10), repr(errors))
                current = {row['name']: row for row in self.hub.public_status()['repos']}
                self.assertGreater(current['Example']['scan_checked_at'], previous['Example'])
                self.assertEqual(current['ZSlow']['scan_checked_at'], previous['ZSlow'])
            finally:
                release.set()
                worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])

    def test_source_mutation_is_transient_and_retry_is_scoped(self):
        second = self.repos / "Other"
        second.mkdir()
        (second / "work.txt").write_text("other")
        self.hub.backup()
        before = dict(self.hub.index)
        with patch("repohub.verify_current", side_effect=SourceChanged("unstable")):
            self.hub.scan(force=True)
        row = next(r for r in self.hub.status["repos"] if r["name"] == "Example")
        self.assertEqual(row["verification"]["state"], "changing")
        self.assertNotIn("error", row["verification"])
        from status_health import ProblemTracker
        tracker = ProblemTracker()
        status = self.hub.public_status()
        tracker.update(status, 100)
        self.assertFalse(any("verification" in x["detail"] for x in tracker.update(status, 1000)))
        scanned_at = self.hub.status["scanned_at"]
        other_row = next(r for r in self.hub.status["repos"] if r["name"] == "Other")
        with patch("repohub.verify_current", wraps=verify_current) as verify:
            self.hub.retry_check(row["id"])
            self.assertTrue(self.hub.scan_lock.acquire(timeout=5))
            self.hub.scan_lock.release()
        self.assertEqual(verify.call_count, 1)
        self.assertEqual(Path(verify.call_args.args[0]).resolve(), self.repo.resolve())
        self.assertIs(next(r for r in self.hub.status["repos"] if r["name"] == "Other"), other_row)
        self.assertEqual(self.hub.status["scanned_at"], scanned_at)
        self.assertEqual(self.hub.index, before)
        self.assertEqual(next(r for r in self.hub.status["repos"] if r["name"] == "Example")["verification"]["state"], "matched")
        self.hub.scan_lock.acquire()
        try:
            with self.assertRaises(FileExistsError): self.hub.retry_check(row["id"])
        finally: self.hub.scan_lock.release()
        with self.assertRaises(ValueError): self.hub.retry_check("../unknown")

    def test_retry_api_requires_trusted_explicit_repo_and_never_uploads(self):
        self.hub.backup()
        key = workspace_id("Example")
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.hub = self.hub
        threading.Thread(target=server.serve_forever, daemon=True).start()
        origin = f"http://127.0.0.1:{server.server_port}"
        def send(body, token=None):
            request = urllib.request.Request(origin + "/api/retry-check", json.dumps(body).encode(),
                {"Origin": origin, "Content-Type": "application/json", "X-RepoHub-Token": token or self.hub.csrf})
            return urllib.request.urlopen(request)
        try:
            with self.assertRaises(urllib.error.HTTPError) as caught: send({"repo_id":key}, "bad")
            self.assertEqual(caught.exception.code, 403)
            for payload in ({}, {"repo_id":"../unknown"}, {"repo_id":key,"path":"/tmp"}):
                with self.assertRaises(urllib.error.HTTPError) as caught: send(payload)
                self.assertEqual(caught.exception.code, 400)
            with patch.object(self.hub, "backup") as backup:
                with send({"repo_id":key}) as response: self.assertEqual(response.status, 202)
                self.assertTrue(self.hub.scan_lock.acquire(timeout=5))
                self.hub.scan_lock.release()
                backup.assert_not_called()
        finally:
            server.shutdown(); server.server_close()

    def test_archive_mutation_is_not_source_mutation(self):
        self.hub.backup()
        saved = next(iter(self.hub.index.values()))
        original = tree_entries
        with patch("repohub.tree_entries", side_effect=lambda root: original(root) + [("new", 0, 0, 0, "")]):
            # A content manifest detecting changed source has a typed retry outcome.
            with patch("repohub.pack_source", side_effect=SourceChanged("source moved")):
                with self.assertRaises(SourceChanged): verify_current(self.repo, saved)
        with patch("repohub.archive_stamp", side_effect=[(1,), (2,)]):
            with self.assertRaisesRegex(RuntimeError, "Backup archive changed") as caught:
                verify_current(self.repo, saved)
            self.assertNotIsInstance(caught.exception, SourceChanged)
        Path(saved["archive"]).write_bytes(b"corrupt")
        with self.assertRaisesRegex(RuntimeError, "checksum failed") as caught:
            verify_current(self.repo, saved)
        self.assertNotIsInstance(caught.exception, SourceChanged)

    def test_complete_archive_includes_hidden_ignored_and_symlink_without_following(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("not part of repo")
        (self.repo / "external-link").symlink_to(outside, target_is_directory=True)
        result = snapshot(self.repo, self.backups, self.base / "stage")
        self.assertEqual(sha256(result["archive"]), result["sha256"])
        with tarfile.open(result["archive"]) as archive:
            names = archive.getnames()
            self.assertIn("Example/.git/marker", names)
            self.assertIn("Example/ignored/cache.txt", names)
            self.assertEqual(archive.extractfile("Example/work.txt").read(), b"unsaved-to-git work")
            self.assertTrue(archive.getmember("Example/external-link").issym())
            self.assertNotIn("Example/external-link/secret.txt", names)

    def test_finder_metadata_does_not_hide_last_work_change_but_is_backed_up(self):
        work = self.repo / "work.txt"
        os.utime(work, (1000, 1000))
        os.utime(self.repo / "ignored/cache.txt", (999, 999))
        (self.repo / ".DS_Store").write_bytes(b"finder metadata")
        (self.repo / "._work.txt").write_bytes(b"metadata")
        self.hub.scan()
        self.assertEqual(self.hub.status["repos"][0]["last_changed_file"], "work.txt")
        result = snapshot(self.repo, self.backups, self.base / "stage")
        with tarfile.open(result["archive"]) as archive:
            self.assertIn("Example/.DS_Store", archive.getnames())
            self.assertIn("Example/._work.txt", archive.getnames())

    def test_change_during_backup_does_not_publish(self):
        def change():
            (self.repo / "work.txt").write_text("changed during archive")
        with self.assertRaisesRegex(RuntimeError, "changed during"):
            snapshot(self.repo, self.backups, self.base / "stage", after_archive=change)
        self.assertFalse(list(self.backups.glob("*.tar.gz")))
        self.assertFalse(list((self.base / "stage").glob("*.tar.gz")))

    def test_advanced_git_distinguishes_staged_unstaged_and_untracked(self):
        shutil.rmtree(self.repo / ".git")
        def git(*args):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        git("init", "-b", "main")
        # Isolate fixture mutations from newer Git background maintenance.
        git("config", "maintenance.auto", "0")
        git("config", "gc.auto", "0")
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Fixture")
        (self.repo / "work.txt").write_text("unstaged")
        (self.repo / "staged.txt").write_text("staged")
        git("add", "staged.txt")
        (self.repo / "untracked.txt").write_text("untracked")
        info = git_info(self.repo)
        self.assertEqual((info["staged_files"], info["unstaged_files"], info["untracked_files"]), (1, 1, 1))

    def test_scanning_never_runs_a_repos_git_filter_command(self):
        # Git runs a configured clean filter when it must hash a modified file during `status`.
        # A filter is an arbitrary command from the repo's own config; scanning must not run it.
        repo = self.base / "filtered"
        marker = self.base / "filter-ran"
        def git(*args):
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args],
                           check=True, capture_output=True)
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "a.txt").write_text("content")
        git("add", ".")
        git("commit", "-qm", "x")
        (repo / ".gitattributes").write_text("* filter=x\n")
        git("config", "filter.x.clean", "sh -c 'touch " + str(marker) + "; cat'")
        time.sleep(1.1)
        (repo / "a.txt").write_text("contenT")  # same size, newer time: Git must hash it
        info = git_info(repo)
        self.assertTrue(info["is_git"])
        self.assertFalse(marker.exists(), "Scanning ran a filter command from the repo's Git config")
        self.assertIsNone(info["changed_files"], "With filters present the change counts are reported unknown")
        # A filter defined in a file the repo's config includes is the same risk.
        marker.unlink(missing_ok=True)
        git("config", "--unset", "filter.x.clean")
        (repo / ".git" / "extra.cfg").write_text("[filter \"x\"]\n\tclean = sh -c 'touch " + str(marker) + "; cat'\n")
        git("config", "include.path", "extra.cfg")
        time.sleep(1.1)
        (repo / "a.txt").write_text("contenX")
        self.assertIsNone(git_info(repo)["changed_files"])
        self.assertFalse(marker.exists(), "A filter from an included config file ran during the scan")
        # So is one in the per-worktree config file used when extensions.worktreeConfig is on.
        marker.unlink(missing_ok=True)
        git("config", "--unset", "include.path")
        git("config", "core.repositoryformatversion", "1")
        git("config", "extensions.worktreeConfig", "true")
        git("config", "--worktree", "filter.x.clean", "sh -c 'touch " + str(marker) + "; cat'")
        time.sleep(1.1)
        (repo / "a.txt").write_text("contenZ")
        self.assertIsNone(git_info(repo)["changed_files"])
        self.assertFalse(marker.exists(), "A filter from the worktree config file ran during the scan")
        # A repo with no filters keeps its normal counts.
        plain = self.base / "plain-git"
        plain.mkdir()
        subprocess.run(["git", "init", "-q", str(plain)], check=True)
        (plain / "b.txt").write_text("b")
        self.assertEqual(git_info(plain)["changed_files"], 1)

    def test_scanning_never_runs_a_command_from_the_repos_git_config(self):
        # core.fsmonitor in .git/config names a command Git would run on every status.
        marker = self.base / "fsmonitor-ran"
        repo = self.base / "real-git"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "file.txt").write_text("content")
        subprocess.run(["git", "-C", str(repo), "config", "core.fsmonitor",
                        "touch '" + str(marker) + "'; false"], check=True)
        info = git_info(repo)
        self.assertTrue(info["is_git"])
        self.assertIsNotNone(info["changed_files"])
        self.assertFalse(marker.exists(), "Scanning ran a command from the repo's Git config")

    def test_deleted_archive_is_pending_and_can_be_recreated(self):
        self.hub.backup()
        key = workspace_id("Example")
        Path(self.hub.index[key]["archive"]).unlink()
        self.hub.scan()
        self.assertTrue(self.hub.status["repos"][0]["needs_backup"])
        self.hub.backup()
        self.assertTrue(Path(self.hub.index[key]["archive"]).is_file())

    def confirm_upload_and_retain(self, key):
        """Simulate macOS confirming the current archive's upload, then run cleanup."""
        current = self.hub.index[key]
        self.hub.cloud_states[key] = {"archive": current["archive"], "state": "uploaded", "checked_at": utc_now()}
        self.hub.retain_current(key, current)

    def test_unchanged_skip_and_changed_replaces_old_snapshot(self):
        self.hub.backup()
        key = workspace_id("Example")
        first = self.hub.index[key]["archive"]
        self.hub.backup()
        self.assertEqual(self.hub.index[key]["archive"], first)
        (self.repo / "work.txt").write_text("newer work")
        self.hub.backup()
        self.assertNotEqual(self.hub.index[key]["archive"], first)
        # The old copy stays until the replacement's upload is confirmed.
        self.assertTrue(Path(first).exists())
        self.confirm_upload_and_retain(key)
        self.assertFalse(Path(first).exists())
        self.assertEqual(len(list((self.backups / key).glob("*.tar.gz"))), 1)
        with tarfile.open(self.hub.index[key]["archive"]) as archive:
            self.assertEqual(archive.extractfile("Example/work.txt").read(), b"newer work")
            self.assertIn("Example/.git/marker", archive.getnames())
            self.assertIn("Example/ignored/cache.txt", archive.getnames())

    def test_sockets_and_named_pipes_never_block_a_backup(self):
        # Git's file-watcher, dev servers and other tools leave sockets and pipes in repos.
        # One used to make the whole repo impossible to scan or back up.
        import socket as socket_module
        short = tempfile.mkdtemp(prefix="rh")  # Unix socket paths are length-limited
        try:
            sock_path = os.path.join(short, "s")
            listener = socket_module.socket(socket_module.AF_UNIX)
            listener.bind(sock_path)
            # Move the bound socket into the repo so it really is a socket file there.
            inside = self.repo / ".git" / "fsmonitor--daemon.ipc"
            os.rename(sock_path, inside)
            os.mkfifo(self.repo / "events.pipe")
            names = [row[0] for row in tree_entries(self.repo)]
            self.assertNotIn(".git/fsmonitor--daemon.ipc", names)
            self.assertNotIn("events.pipe", names)
            self.assertIn("work.txt", names)
            self.hub.backup()
            key = workspace_id("Example")
            self.assertEqual(self.hub.status["backup"]["errors"], [])
            with tarfile.open(self.hub.index[key]["archive"]) as archive:
                members = archive.getnames()
            self.assertIn("Example/work.txt", members)
            self.assertFalse([m for m in members if m.endswith(("fsmonitor--daemon.ipc", "events.pipe"))])
            listener.close()
        finally:
            shutil.rmtree(short, ignore_errors=True)

    def test_startup_removes_only_stale_staging_archives(self):
        # A crash or power loss mid-backup leaves a partial archive in staging; nothing else deletes it.
        staging = self.base / "state" / "staging"
        staging.mkdir(parents=True, exist_ok=True)
        stale = staging / ("a" * 24 + ".tar.gz")
        stale.write_bytes(b"partial archive")
        unrelated = staging / "notes.txt"
        unrelated.write_text("not ours")
        lookalike = staging / "manual-backup.tar.gz"
        lookalike.write_text("not a generated name")
        self.hub.backup()
        Hub({"repos_root": str(self.repos), "backup_root": str(self.backups),
             "state_dir": str(self.base / "state"), "retention": "latest"})
        self.assertFalse(stale.exists())
        self.assertTrue(unrelated.exists())
        self.assertTrue(lookalike.exists())
        key = workspace_id("Example")
        self.assertTrue(Path(self.hub.index[key]["archive"]).is_file(), "Real backups are never touched")

    def test_failed_replacement_preserves_previous_copy(self):
        self.hub.backup()
        key = workspace_id("Example")
        previous = self.hub.index[key].copy()
        (self.repo / "work.txt").write_text("new work")
        with patch("repohub.snapshot", side_effect=RuntimeError("copy failed")):
            self.hub.backup()
        self.assertEqual(self.hub.index[key], previous)
        self.assertTrue(Path(previous["archive"]).is_file())
        self.assertTrue(self.hub.status["backup"]["errors"])

    def test_cleanup_on_unchanged_checks_current_and_preserves_unknown_files(self):
        self.hub.backup()
        key = workspace_id("Example")
        current = Path(self.hub.index[key]["archive"])
        older = current.parent / "2000-01-01T00-00-00.000000Z.tar.gz"
        shutil.copy2(current, older)
        unknown = current.parent / "manual-backup.tar.gz"
        unknown.write_text("unmanaged")
        current.write_bytes(b"corrupt")
        # Even with the upload confirmed, a corrupt current archive must block cleanup.
        with self.assertRaisesRegex(RuntimeError, "verification"):
            self.confirm_upload_and_retain(key)
        self.assertTrue(older.is_file())
        self.assertTrue(unknown.is_file())
        shutil.copy2(older, current)
        # The repaired archive's upload is already confirmed, so this backup may clean up.
        self.hub.backup()
        self.assertFalse(older.exists())
        self.assertTrue(unknown.is_file())
        self.assertFalse(self.hub.status["backup"]["errors"])

    def test_same_size_same_mtime_edit_is_detected_and_replaced(self):
        self.hub.backup()
        key = workspace_id("Example")
        previous = self.hub.index[key]["archive"]
        path = self.repo / "work.txt"
        s = path.stat()
        path.write_bytes(b"x" * s.st_size)
        os.utime(path, ns=(s.st_atime_ns, s.st_mtime_ns))
        self.hub.scan(force=True)
        self.assertEqual(self.hub.status["repos"][0]["verification"]["state"], "different")
        self.assertTrue(self.hub.status["repos"][0]["needs_backup"])
        self.hub.backup()
        self.assertNotEqual(self.hub.index[key]["archive"], previous)
        self.assertFalse(self.hub.status["repos"][0]["needs_backup"])

    def test_timestamp_only_changes_match_hashes_and_do_not_replace_backup(self):
        self.hub.backup()
        key = workspace_id("Example")
        previous = self.hub.index[key]["archive"]
        for path in [self.repo / "work.txt", self.repo / "ignored"]:
            s = path.stat()
            os.utime(path, ns=(s.st_atime_ns, s.st_mtime_ns + 1_000_000_000))
        self.hub.scan(deep=False)
        self.assertEqual(self.hub.status["repos"][0]["verification"]["state"], "checking")
        self.hub.scan(force=True)
        row = self.hub.status["repos"][0]
        self.assertEqual(row["verification"]["state"], "matched")
        self.assertFalse(row["needs_backup"])
        self.assertNotEqual(row["signature"], self.hub.index[key]["signature"])
        self.hub.scan(deep=False)
        self.assertFalse(self.hub.status["repos"][0]["needs_backup"])
        self.hub.backup()
        self.assertEqual(self.hub.index[key]["archive"], previous)

    def test_hash_differences_distinguish_finder_git_and_repo_files(self):
        finder = self.repo / ".DS_Store"
        finder.write_bytes(b"old")
        self.hub.backup()
        current = self.hub.index[workspace_id("Example")]
        finder.write_bytes(b"new")
        (self.repo / ".git/.DS_Store").write_bytes(b"finder in git")
        self.hub.scan(force=True)
        row = self.hub.status["repos"][0]
        self.assertFalse(row["needs_backup"])
        self.assertTrue(row["verification"]["ignored_finder_only"])
        self.assertEqual(row["verification"]["changes"]["counts"],
                         {"finder_metadata": 2, "git_data": 0, "repo_files": 0})
        (self.repo / ".git/marker").write_text("new history")
        os.chmod(self.repo / "work.txt", 0o700)
        (self.repo / "ignored/cache.txt").unlink()
        (self.repo / "new.txt").write_text("untracked")
        result = verify_current(self.repo, current)
        self.assertEqual(result["changes"]["counts"],
                         {"finder_metadata": 2, "git_data": 1, "repo_files": 3})
        self.assertIn({"path": "ignored/cache.txt", "category": "repo_files", "change": "removed"}, result["changes"]["examples"])
        for i in range(12):
            (self.repo / ".git" / f"extra-{i}").write_text("git data")
        result = verify_current(self.repo, current)
        self.assertEqual(result["changes"]["counts"]["git_data"], 13)
        self.assertEqual(len(result["changes"]["examples"]), 8)
        self.assertTrue(any(item["category"] == "repo_files" for item in result["changes"]["examples"]))
        self.hub.backup()
        self.assertEqual(archive_manifest(self.hub.index[workspace_id("Example")]["archive"], "Example"), content_manifest(self.repo))

    def test_verification_for_another_source_tree_cannot_clear_pending_status(self):
        self.hub.backup()
        key = workspace_id("Example")
        (self.repo / "work.txt").write_text("real edit")
        receipt = {**self.hub.verifications[key], "signature": "another-tree"}
        with patch("repohub.verify_current", return_value=receipt):
            self.hub.scan(force=True)
        row = self.hub.status["repos"][0]
        self.assertEqual(row["verification"]["state"], "checking")
        self.assertTrue(row["needs_backup"])

    def test_git_monitoring_does_not_refresh_index_or_change_source(self):
        shutil.rmtree(self.repo / ".git")
        def git(*args):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        git("init", "-b", "main")
        # Isolate fixture mutations from newer Git background maintenance.
        git("config", "maintenance.auto", "0")
        git("config", "gc.auto", "0")
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Fixture")
        path = self.repo / "work.txt"
        s = path.stat()
        os.utime(path, ns=(s.st_atime_ns, s.st_mtime_ns + 1_000_000_000))
        before = tree_entries(self.repo)
        contents = content_manifest(self.repo)
        git_info(self.repo)
        git_info(self.repo)
        self.assertEqual(tree_entries(self.repo), before)
        self.assertEqual(content_manifest(self.repo), contents)

    def test_corrupted_archive_detected_and_repaired(self):
        self.hub.backup()
        key = workspace_id("Example")
        Path(self.hub.index[key]["archive"]).write_bytes(b"corrupt")
        self.hub.scan(force=True)
        self.assertEqual(self.hub.status["repos"][0]["verification"]["state"], "error")
        self.hub.backup()
        self.assertFalse(self.hub.status["backup"]["errors"])
        self.assertEqual(self.hub.status["repos"][0]["verification"]["state"], "matched")

    def test_metadata_preserving_change_during_snapshot_is_rejected(self):
        path = self.repo / "work.txt"
        s = path.stat()
        def change():
            path.write_bytes(b"x" * s.st_size)
            os.utime(path, ns=(s.st_atime_ns, s.st_mtime_ns))
        with self.assertRaisesRegex(RuntimeError, "content changed"):
            snapshot(self.repo, self.backups, self.base / "stage", after_archive=change)
        self.assertFalse(list(self.backups.glob("*.tar.gz")))

    def test_archive_content_verification_includes_hardlinks_and_empty_directories(self):
        os.link(self.repo / "work.txt", self.repo / "hardlink.txt")
        (self.repo / "empty").mkdir()
        result = snapshot(self.repo, self.backups, self.base / "stage")
        self.assertEqual(archive_manifest(result["archive"], "Example"), content_manifest(self.repo))

    def test_upload_unknown_false_conflict_and_error_never_confirm_success(self):
        for raw in [{}, {"ubiquitous": True}, {"ubiquitous": False, "uploaded": True}]:
            self.assertEqual(cloud_status(raw)["state"], "unknown")
        self.assertEqual(cloud_status({"ubiquitous": True, "uploaded": False})["state"], "pending")
        self.assertEqual(cloud_status({"ubiquitous": True, "uploaded": True, "uploading": True})["state"], "uploading")
        self.assertEqual(cloud_status({"ubiquitous": True, "uploaded": True, "error": "failed"})["state"], "error")
        self.assertEqual(cloud_status({"uploaded": True, "conflicts": True})["state"], "error")
        self.assertEqual(cloud_status({"ubiquitous": True, "uploaded": True, "uploading": False})["state"], "uploaded")
        self.assertEqual(cloud_status({"error": "unreachable", "error_domain": "NSCocoaErrorDomain", "error_code": 4355})["reason"], "connection")

    def test_old_copy_kept_until_replacement_upload_is_confirmed(self):
        # The safeguard applies whatever the config says, including older configs without it.
        self.hub.config.pop("require_upload_before_prune", None)
        self.hub.backup()
        key = workspace_id("Example")
        old = self.hub.index[key]["archive"]
        old_record = self.hub.index[key].copy()
        (self.repo / "work.txt").write_text("new work")
        self.hub.backup()
        current = self.hub.index[key]
        self.assertTrue(Path(old).exists())
        self.hub.cloud_states[key] = {"archive": old, "state": "uploaded", "checked_at": utc_now()}
        self.hub.retain_current(key, current)
        self.assertTrue(Path(old).exists())
        with self.assertRaisesRegex(ValueError, "superseded"):
            self.hub.retain_current(key, old_record)
        self.hub.cloud_states[key] = {"archive": current["archive"], "state": "uploaded", "checked_at": utc_now()}
        self.hub.retain_current(key, current)
        self.assertFalse(Path(old).exists())

    def test_progress_and_retry_error_do_not_confirm_or_prune(self):
        raw = {"ubiquitous": True, "uploading": True, "uploaded": False,
               "percent": 100, "error": "unreachable", "error_domain": "NSCocoaErrorDomain", "error_code": 4355}
        state = cloud_status(raw)
        self.assertEqual(state["state"], "uploading")
        self.assertEqual(state["percent"], 100)
        self.assertEqual(state["last_error"], "unreachable")
        self.assertEqual(cloud_status({**raw, "conflicts": True})["state"], "error")
        self.assertEqual(cloud_status({"ubiquitous": True, "uploaded": False, "percent": 100})["state"], "pending")
        for percent in [-1, 101, float("nan"), float("inf"), True, "50", None]:
            self.assertNotIn("percent", cloud_status({"ubiquitous": True, "uploading": True, "percent": percent}))
        self.hub.config["require_upload_before_prune"] = True
        self.hub.backup()
        key = workspace_id("Example")
        old = self.hub.index[key]["archive"]
        (self.repo / "work.txt").write_text("new work")
        self.hub.backup()
        current = self.hub.index[key]
        self.hub.cloud_states[key] = {**state, "archive": current["archive"], "checked_at": utc_now()}
        self.hub.retain_current(key, current)
        self.assertTrue(Path(old).exists())

    def test_live_progress_is_replaced_by_latest_observation(self):
        self.hub.backup()
        key = workspace_id("Example")
        for percent in [42.5, 79.0]:
            response = subprocess.CompletedProcess([], 0, json.dumps({key:{"ubiquitous":True, "uploading":True, "percent":percent}}))
            with patch("repohub.subprocess.run", return_value=response):
                self.hub.refresh_cloud()
            self.assertEqual(self.hub.public_status()["repos"][0]["cloud"]["percent"], percent)
        with patch("repohub.subprocess.run", side_effect=OSError("unavailable")):
            self.hub.refresh_cloud()
        self.assertNotIn("percent", self.hub.public_status()["repos"][0]["cloud"])

    def test_failed_cloud_probe_revokes_previous_confirmation(self):
        self.hub.backup()
        key = workspace_id("Example")
        archive = self.hub.index[key]["archive"]
        self.hub.cloud_states[key] = {"archive": archive, "state": "uploaded", "checked_at": utc_now()}
        with patch("repohub.subprocess.run", side_effect=OSError("helper unavailable")):
            self.hub.refresh_cloud()
        self.assertEqual(self.hub.status["repos"][0]["cloud"]["state"], "unknown")

    def test_cleanup_refuses_external_archive_and_symlink_directory(self):
        self.hub.backup()
        key = workspace_id("Example")
        result = self.hub.index[key].copy()
        result["archive"] = str(self.base / "outside.tar.gz")
        with self.assertRaises(ValueError):
            self.hub.retain_current(key, result)
        destination = self.backups / key
        moved = self.base / "outside"
        destination.rename(moved)
        destination.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.hub.retain_current(key, self.hub.index[key])

    def test_index_publication_failure_keeps_old_copy_and_retries_cleanup(self):
        self.hub.backup()
        key = workspace_id("Example")
        previous = Path(self.hub.index[key]["archive"])
        (self.repo / "work.txt").write_text("newer work")
        def fail_cloud_index(path, value, **options):
            if Path(path) == self.hub.backups / "index.json":
                raise OSError("index publication failed")
            atomic_json(path, value, **options)
        with patch("repohub.atomic_json", side_effect=fail_cloud_index):
            self.hub.backup()
        self.assertTrue(previous.is_file())
        self.assertEqual(len(list(previous.parent.glob("*.tar.gz"))), 2)
        self.hub.backup()
        self.assertTrue(previous.exists())
        self.confirm_upload_and_retain(key)
        self.assertFalse(previous.exists())
        self.assertEqual(len(list(previous.parent.glob("*.tar.gz"))), 1)
        self.assertFalse(self.hub.status["backup"]["errors"])

    def test_backup_request_reports_when_nothing_will_start(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.hub = self.hub
        threading.Thread(target=server.serve_forever, daemon=True).start()
        origin = f"http://127.0.0.1:{server.server_port}"
        def post(headers_extra=None):
            headers = {"Origin": origin, "X-RepoHub-Token": self.hub.csrf, "Content-Type": "application/json"}
            headers.update(headers_extra or {})
            req = urllib.request.Request(origin + "/api/backup", data=b"{}", headers=headers)
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status
            except urllib.error.HTTPError as error:
                error.close()
                return error.code
        try:
            # A backup already running is reported, not "accepted".
            self.hub.backup_lock.acquire()
            try:
                self.assertEqual(post(), 409)
            finally:
                self.hub.backup_lock.release()
            # So is an installation whose setup is unfinished.
            self.hub.setup_recovery_required = True
            try:
                self.assertEqual(post(), 409)
            finally:
                self.hub.setup_recovery_required = False
            # A negative Content-Length is rejected instead of blocking the request thread.
            self.assertEqual(post({"Content-Length": "-1"}), 400)
            # When a backup can start it is accepted.
            self.assertEqual(post(), 202)
        finally:
            deadline = time.time() + 20
            while self.hub.backup_lock.locked() and time.time() < deadline:
                time.sleep(0.05)
            server.shutdown()
            server.server_close()

    def test_data_and_views_cannot_escape(self):
        key = workspace_id("Example")
        with self.assertRaises(ValueError):
            self.hub.data_path(key, "../../outside")
        with self.assertRaises(ValueError):
            self.hub.data_path("unknown", "notes")
        outside = self.base / "evil.html"
        outside.write_text("outside")
        with self.assertRaises(ValueError):
            self.hub.register_view(key, "../../evil.html", "wrong")
        (self.repo / "linked.html").symlink_to(outside)
        with self.assertRaises(ValueError):
            self.hub.register_view(key, "linked.html", "wrong")

    def test_http_json_conflicts_origin_host_and_view_boundaries(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.hub = self.hub
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{server.server_port}"
        def request(path, payload=None, extra=None):
            headers = {"Origin": origin, "X-RepoHub-Token": self.hub.csrf, "Content-Type": "application/json"}
            headers.update(extra or {})
            req = urllib.request.Request(origin + path, data=json.dumps(payload).encode() if payload is not None else None, headers=headers)
            with urllib.request.urlopen(req) as r:
                return json.loads(r.read())
        try:
            key = workspace_id("Example")
            path = f"/api/data/{key}/notes"
            empty = request(path)
            saved = request(path, {"value": {"text": "hello"}, "revision": empty["revision"]})
            self.assertEqual(request(path)["value"], {"text": "hello"})
            with self.assertRaises(urllib.error.HTTPError) as caught:
                request(path, {"value": {"text": "stale"}, "revision": empty["revision"]})
            self.assertEqual(caught.exception.code, 409)
            caught.exception.close()
            with self.assertRaises(urllib.error.HTTPError) as caught:
                request(path, {"value": {}, "revision": saved["revision"]}, {"Origin": "https://other.example"})
            self.assertEqual(caught.exception.code, 403)
            caught.exception.close()
            with self.assertRaises(urllib.error.HTTPError) as caught:
                request('/api/status', extra={"Host": "attacker.example"})
            self.assertEqual(caught.exception.code, 403)
            caught.exception.close()
            request(path, {"value": {"text": "second"}, "revision": saved["revision"]})
            self.assertEqual(len(list((self.hub.data_dir / "json-history" / key / "notes").glob("*.json"))), 1)
            (self.repo / "view.html").write_text('<!doctype html><html><head></head><body>View</body></html>')
            view = request('/api/views', {"repo_id": key, "path": "view.html", "title": "Example view"})
            with urllib.request.urlopen(origin + '/views/' + view['id'] + '/view.html') as response:
                raw = response.read()
                self.assertTrue(raw.startswith(b'<!doctype html>'))
                self.assertIn(b'/view-client.js', raw)
                self.assertIn("connect-src 'none'", response.headers['Content-Security-Policy'])
                # Repo-supplied views run in an opaque origin, never as the app itself.
                self.assertTrue(response.headers['Content-Security-Policy'].startswith('sandbox allow-scripts;'))
            with self.assertRaises(urllib.error.HTTPError) as caught:
                request('/views/' + view['id'] + '/.git/marker')
            self.assertEqual(caught.exception.code, 403)
            caught.exception.close()
            self.hub.backup()
            with tarfile.open(self.hub.index['repohub-data']['archive']) as archive:
                self.assertIn('data/workspaces/' + key + '/notes.json', archive.getnames())
        finally:
            server.shutdown()
            server.server_close()


if __name__ == '__main__':
    unittest.main()
