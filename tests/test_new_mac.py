"""A Mac that was never set up can get folders back first. Another Mac's backups and its list are never changed."""
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

import earlier_backups
from repohub import Handler, Hub, ThreadingHTTPServer, snapshot
import restore_engine

ROOT = Path(__file__).resolve().parents[1]
OLD_HOME = "/Users/somebody/Library/Mobile Documents/com~apple~CloudDocs/Backups/"


def contents(folder):
    return {str(path.relative_to(folder)): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
            for path in sorted(Path(folder).rglob("*"))}


class NewMacTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.cloud = self.root / "cloud"
        self.old = self.cloud / "Backups"
        self.old.mkdir(parents=True)
        self.config = {"sources": {"mode": "manual", "paths": []}, "setup_required": True, "state_dir": str(self.root / "state"),
                       "backup_root": str(self.cloud / "New"), "_setup_test_cloud_root": str(self.cloud),
                       "restore_root": str(self.root / "Restores")}

    def saved(self, name, key, **more):
        """A backup as the old Mac made it, recorded under that Mac's own paths."""
        source = self.root / "old-mac" / name
        source.mkdir(parents=True)
        (source / "notes.txt").write_text("contents of " + name)
        entry = snapshot(source, self.old / name, self.root / "staging")
        return key, {**entry, "name": name, "archive": OLD_HOME + name + "/" + Path(entry["archive"]).name, **more}

    def write_list(self, *entries):
        (self.old / "index.json").write_text(json.dumps(dict(entries)))

    def old_settings(self, active):
        raw = json.dumps({"workspaces": [{"id": key, "active": value} for key, value in active.items()]}).encode()
        folder = self.old / ".repohub-data"
        folder.mkdir()
        with tarfile.open(folder / "own.tar.gz", "w:gz") as archive:
            member = tarfile.TarInfo("data/workspace-registry.json")
            member.size = len(raw)
            archive.addfile(member, io.BytesIO(raw))
        return "repohub-data", {"archive": OLD_HOME + ".repohub-data/own.tar.gz", "sha256": "0" * 64}

    def start(self):
        self.hub = Hub(self.config)
        return self.hub

    def ready(self):
        return self.until(lambda value: value["state"] == "ready")

    def until(self, done):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            value = self.hub.earlier_status()
            if done(value):
                return value
            time.sleep(.01)
        self.fail("Took too long: " + json.dumps(value))

    def open(self, folder):
        self.hub.earlier_action("open", {"path": str(folder)})
        return self.ready()

    def restore(self, rows):
        self.hub.earlier_action("restore", {"items": [{name: row[name] for name in ("repo_id", "part", "backup")} for row in rows]})
        return self.until(lambda value: not any((row["restore"] or {}).get("state") in ("running", "waiting") for row in value["backups"]))

    def draft(self, destination):
        status = self.hub.setup.status()
        source = self.root / "sources/Photos"
        source.mkdir(parents=True, exist_ok=True)
        (source / "photo").write_text("new")
        return {"source": {"mode": "manual", "paths": [str(source)]}, "destination": str(destination),
                **{name: status[name] for name in ("settings", "revision", "discovery_parent")}}

    def set_up(self, destination):
        destination.mkdir(exist_ok=True)
        draft = self.draft(destination)
        self.hub.setup.apply({"draft": draft, "review": self.hub.setup.review(draft)["review"], "backup_now": False})

    def test_only_a_mac_that_was_never_set_up_is_asked(self):
        self.write_list(self.saved("Example", "Example-1"))
        self.assertTrue(self.start().setup.status()["new_install"])
        self.assertTrue(self.start().setup.status()["new_install"], "Restarting or updating before setup changes nothing")
        self.set_up(self.cloud / "New")
        self.assertFalse(self.hub.setup.status()["new_install"])
        self.assertFalse(self.start().setup.status()["new_install"], "An update starts the helper again with the saved settings")
        for action in (lambda: self.hub.earlier_status(), lambda: self.hub.earlier_action("look", {}),
                       lambda: self.hub.earlier_action("open", {"path": str(self.old)})):
            with self.assertRaises(FileExistsError):
                action()
        self.assertEqual(self.hub.earlier_backups(), [])
        self.assertEqual(self.hub.earlier.status()["state"], "idle", "A refused request does nothing")

    def test_settings_from_before_setup_existed_are_no_new_install(self):
        config = {name: value for name, value in self.config.items() if name != "setup_required"}
        self.assertFalse(Hub(config).setup.status()["new_install"])

    def test_an_interrupted_first_setup_is_no_new_install(self):
        self.start().setup_recovery_required = True
        self.assertFalse(self.hub.setup.status()["new_install"])

    def test_every_folder_comes_back_under_its_own_name_and_the_old_backups_stay_as_they_were(self):
        self.write_list(self.saved("Recipes", "Recipes-1"), self.saved("Client site", "Client-2"))
        before = contents(self.old)
        self.start().earlier_action("look", {})
        found = self.ready()["found"]
        self.assertEqual([(item["name"], item["folders"], item["icloud"]) for item in found], [("Backups", 2, True)])
        rows = self.open(found[0]["path"])["backups"]
        self.assertEqual([(row["name"], row["active"]) for row in rows], [("Client site", True), ("Recipes", True)])
        after = self.restore(rows)["backups"]
        self.assertEqual({row["restore"]["state"] for row in after}, {"done"})
        self.assertFalse(any("path" in row["restore"] for row in after))
        for name in ("Client site", "Recipes"):
            self.assertEqual((self.root / "Restores" / name / "notes.txt").read_text(), "contents of " + name)
        status = self.hub.restores.status()
        self.assertEqual({item["path"] for item in status["restored"]}, {str(self.root / "Restores" / name) for name in ("Client site", "Recipes")})
        self.restore(after[:1])
        self.assertEqual(len(list((self.root / "Restores").glob("Client site from *"))), 1, "Nothing is replaced")
        self.assertEqual(contents(self.old), before)

    def test_folders_that_were_no_longer_backed_up_are_apart(self):
        removed = self.saved("Gone item", "unused")[1]
        key, entry = self.saved("Current", "Current-1", removed={"gone": removed})
        self.write_list((key, entry), self.saved("Old", "Old-1"), self.old_settings({"Current-1": True, "Old-1": False}))
        self.start().earlier_action("look", {})
        self.assertEqual(self.ready()["found"][0]["folders"], 1)
        rows = self.open(self.old)["backups"]
        self.assertEqual({row["name"]: row["active"] for row in rows}, {"Current": True, "Gone item": False, "Old": False})

    def test_a_damaged_backup_fails_alone_and_stopping_ends_the_rest(self):
        entries = [self.saved(name, name + "-1") for name in ("A", "B", "C")]
        self.write_list(*entries)
        archive = next((self.old / "A").glob("*.tar.gz"))
        archive.write_bytes(archive.read_bytes()[:-1] + b"x")
        self.start()
        rows = self.restore(self.open(self.old)["backups"])["backups"]
        self.assertEqual([row["restore"]["state"] for row in rows], ["failed", "done", "done"])
        self.assertIn("damaged", rows[0]["restore"]["error"])
        self.assertFalse((self.root / "Restores/A").exists())
        entered = threading.Event()
        def slow(restore, source):
            entered.set()
            while True:
                restore.check()
                time.sleep(.005)
        with patch.object(restore_engine.Restore, "check_checksum", slow):
            self.hub.earlier_action("restore", {"items": [{name: row[name] for name in ("repo_id", "part", "backup")} for row in rows[1:]]})
            self.assertTrue(entered.wait(5))
            states = [(row["restore"] or {}).get("state") for row in self.hub.earlier_status()["backups"]]
            self.assertEqual(states[1:], ["running", "waiting"])
            with self.assertRaises(FileExistsError):
                self.hub.earlier_action("restore", {"items": [{name: rows[0][name] for name in ("repo_id", "part", "backup")}]})
            self.hub.earlier_action("stop", {})
            after = self.until(lambda value: not any((row["restore"] or {}).get("state") == "running" for row in value["backups"]))
        self.assertEqual([row["restore"] for row in after["backups"]][1:], [None, None])

    def test_a_list_from_elsewhere_cannot_name_anything_outside_its_folder(self):
        key, good = self.saved("Good", "Good-1")
        secret = self.root / "secret.tar.gz"
        secret.write_bytes(b"private")
        (self.old / "link.tar.gz").symlink_to(secret)
        (self.old / "linked").symlink_to(self.root)
        bad = {"up": {**good, "archive": "/x/../../secret.tar.gz"}, "outside": {**good, "archive": str(secret)},
               "link": {**good, "archive": "/x/link.tar.gz"}, "through": {**good, "archive": "/x/linked/secret.tar.gz"},
               "relative": {**good, "archive": "Good/one"}, "number": {**good, "archive": 5}, "sum": {**good, "sha256": "short"},
               "../key": good, "none": {}}
        self.write_list((key, {**good, "name": "../../Good", "source_bytes": "many", "left_out": [5, {"path": 1}],
                               "linked": {"../up": good, "fine": 5}}), *bad.items())
        self.start()
        value = self.open(self.old)
        self.assertEqual([(row["repo_id"], row["name"], row["part"]) for row in value["backups"]], [("Good-1", "Good", "")])
        self.assertEqual(self.restore(value["backups"])["backups"][0]["restore"]["state"], "done")
        self.assertEqual([path.name for path in (self.root / "Restores").iterdir()], ["Good"])

    def test_every_part_is_offered_and_what_is_missing_is_counted(self):
        nested, plain, kept = (self.saved(name, "unused")[1] for name in ("photos", "Plain", "Kept"))
        key, site = self.saved("Site", "Site-1", linked={"assets/photos": nested, "Plain": plain, "gone": {**nested, "archive": "/x/gone"}},
                               removed={"folder:old/Kept": {**kept, "name": "old/Kept"}})
        self.write_list((key, {**site, "archive": "/x/Site/missing.tar.gz"}), self.saved("Good", "Good-1"))
        self.start()
        value = self.open(self.old)
        self.assertEqual([(row["part"], row["name"]) for row in value["backups"]],
                         [("linked/assets/photos", "assets/photos"), ("", "Good"), ("removed/folder:old/Kept", "old/Kept"), ("linked/Plain", "Plain")])
        self.assertEqual(value["opened"]["missing"], 2, "The folder's own archive, and one linked folder")
        after = self.restore(value["backups"])["backups"]
        self.assertEqual({row["restore"]["state"] for row in after}, {"done"})
        self.assertEqual({path.name for path in (self.root / "Restores").iterdir()}, {"photos", "Good", "Kept", "Plain"})

    def test_a_list_that_is_not_downloaded_yet_is_never_written_over_or_called_absent(self):
        self.write_list(self.saved("Example", "Example-1"))
        (self.old / "index.json").rename(self.old / ".index.json.icloud")  # As macOS 13 shows it.
        self.start()
        with self.assertRaisesRegex(ValueError, "other backups"):
            self.hub.setup.review(self.draft(self.old))
        self.hub.earlier_action("look", {})
        value = self.ready()
        self.assertEqual((value["found"], value["unread"]), ([], True))
        self.assertIn("downloaded", self.open(self.old)["error"])

    def test_a_folder_that_cannot_be_read_is_not_called_empty(self):
        self.write_list(self.saved("Example", "Example-1"))
        other = self.cloud / "Website"
        other.mkdir()
        (other / "index.json").write_text("[]")
        self.start()
        def look():
            self.hub.earlier_action("look", {})
            value = self.ready()
            return [item["name"] for item in value["found"]], value["unread"]
        self.assertEqual(look(), (["Backups"], False), "Another project's index.json is no backup list")
        self.addCleanup(os.chmod, self.old / "index.json", 0o600)
        os.chmod(self.old / "index.json", 0)
        self.assertEqual(look(), ([], True))
        self.assertIn("couldn\u2019t read", self.open(self.cloud)["error"])
        self.addCleanup(os.chmod, self.cloud, 0o700)
        os.chmod(self.cloud, 0)
        self.assertEqual(look(), ([], True))
        self.hub.earlier.cloud = self.root / "absent"
        self.assertEqual(look(), ([], False), "Without iCloud Drive there is nothing to read")

    def test_a_damaged_list_always_gets_an_answer(self):
        key, good = self.saved("Good", "Good-1")
        self.write_list((key, {**good, "left_out": 5}), ("nul", {**good, "archive": "/x/\0/a"}))
        self.start()
        value = self.open(self.old)
        self.assertEqual(([row["name"] for row in value["backups"]], value["opened"]["missing"]), (["Good"], 1))
        deep = self.cloud / "Deep"
        deep.mkdir()
        (deep / "index.json").write_text('{"a":' + "[" * 200_000)
        self.assertIn("can\u2019t be read", self.open(deep)["error"])
        self.hub.earlier_action("look", {})
        self.assertEqual([item["name"] for item in self.ready()["found"]], ["Backups"])
        with patch.object(earlier_backups, "opened_list", side_effect=TypeError("synthetic")):
            self.assertIn("couldn\u2019t read", self.open(self.old)["error"])

    def test_folders_without_a_usable_list_are_explained_and_a_parent_folder_works(self):
        self.write_list(self.saved("Example", "Example-1"))
        self.start()
        self.assertEqual(self.open(self.cloud)["opened"]["name"], "Backups")
        empty = self.root / "empty"
        empty.mkdir()
        self.assertIn("no Repo Hub backups", self.open(empty)["error"])
        self.assertEqual(self.hub.earlier_status()["backups"], [], "The folder opened before is closed")
        for text in ("{", "[]", '{"a": 5}'):
            (empty / "index.json").write_text(text)
            self.assertIn("can\u2019t be read", self.open(empty)["error"])
        with patch.object(earlier_backups, "LIST_BYTES", 10):
            self.assertIn("can\u2019t be read", self.open(self.old)["error"])
        second = self.cloud / "Other"
        second.mkdir()
        (second / "index.json").write_bytes((self.old / "index.json").read_bytes())
        value = self.open(self.cloud)
        self.assertEqual(([item["name"] for item in value["found"]], value["opened"], value["error"]), (["Backups", "Other"], None, None))
        for payload in ({"path": 5}, {"path": "relative"}, {}, {"path": "/x", "more": 1}):
            with self.assertRaises(ValueError):
                self.hub.earlier_action("open", payload)

    def test_setup_never_writes_over_the_list_of_another_mac(self):
        self.write_list(self.saved("Example", "Example-1"))
        before = contents(self.old)
        self.start()
        with self.assertRaisesRegex(ValueError, "other backups"):
            self.hub.setup.review(self.draft(self.old))
        self.assertEqual(contents(self.old), before)
        (self.old / "index.json").write_text("{")
        with self.assertRaisesRegex(ValueError, "other backups"):
            self.hub.setup.review(self.draft(self.old))
        self.set_up(self.cloud / "New")
        self.hub.backup()
        self.assertEqual([key for key in json.loads((self.cloud / "New/index.json").read_text()) if key != "repohub-data"], list(self.hub.repositories()))
        self.set_up(self.cloud / "New")  # Its own list is no obstacle.
        with self.assertRaisesRegex(ValueError, "other backups"):
            self.hub.setup.review(self.draft(self.old))

    def test_a_list_that_appears_after_the_review_also_stops_the_save(self):
        entry = self.saved("Example", "Example-1")
        self.start()
        draft = self.draft(self.old)
        review = self.hub.setup.review(draft)["review"]
        self.write_list(entry)
        before = contents(self.old)
        with self.assertRaisesRegex(ValueError, "other backups"):
            self.hub.setup.apply({"draft": draft, "review": review, "backup_now": False})
        self.assertEqual(contents(self.old), before)
        self.assertFalse(self.hub.configured)

    def test_requests_need_the_page_and_name_no_path_to_restore(self):
        self.write_list(self.saved("Example", "Example-1"))
        self.start()
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.hub = self.hub
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        origin = f"http://127.0.0.1:{server.server_port}"
        headers = {"Origin": origin, "X-RepoHub-Token": self.hub.csrf}
        def ask(path, value=None, headers=headers):
            request = urllib.request.Request(origin + path, json.dumps(value).encode() if value is not None else None, headers)
            try:
                with urllib.request.urlopen(request, timeout=5) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, json.load(error)
        for action in ("look", "open", "restore", "stop"):
            self.assertEqual(ask("/api/earlier/" + action, {}, {**headers, "X-RepoHub-Token": "wrong"})[0], 403)
            self.assertEqual(ask("/api/earlier/" + action, {}, {**headers, "Origin": "https://outside.example"})[0], 403)
        self.assertEqual(ask("/api/earlier/open", {"path": str(self.old)})[0], 202)
        self.ready()
        code, value = ask("/api/earlier")
        self.assertEqual((code, len(value["backups"])), (200, 1))
        item = {name: value["backups"][0][name] for name in ("repo_id", "part", "backup")}
        for items in ([], [{**item, "path": "/"}], [{**item, "part": 5}], "all"):
            self.assertEqual(ask("/api/earlier/restore", {"items": items})[0], 400)
        for items in ([{**item, "backup": "0" * 64}], [item, item]):
            self.assertEqual(ask("/api/earlier/restore", {"items": items})[0], 409)
        self.assertFalse((self.root / "Restores").exists())
        self.assertEqual(ask("/api/earlier/restore", {"items": [item]})[0], 202)
        self.until(lambda value: value["backups"][0]["restore"]["state"] == "done")

    def test_the_actual_page_asks_only_on_a_new_install(self):
        result = subprocess.run(["node", "tests/welcome.cjs"], cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
