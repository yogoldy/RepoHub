"""A made-up Mac with real archives, the real age program and a fake Google."""
import json
from pathlib import Path
import tempfile
import unittest

import age_tools
from drive_client import DriveClient
import drive_copies
from drive_copies import Copies, key_fingerprint
from fake_google import FakeGoogle
from repohub import snapshot
from saved_files import atomic_json

HOUR, DAY = 3600, 86400


class DriveCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.code, cls.recipient = age_tools.new_code()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.state = self.base / "state"
        self.drive = self.state / "drive"
        self.drive.mkdir(parents=True)
        self.google = FakeGoogle().start()
        self.addCleanup(self.google.stop)
        self.personal = self.google.add_account("1001", "personal@example.test")
        self.work = self.google.add_account("2002", "work@example.test")
        self.now, self.slept, self.index, self.signed_in = 1_800_000_000.0, [], {}, {"1001": "1001", "2002": "2002"}
        self.settings = {"schema": 1, "recipient": self.recipient, "key_id": key_fingerprint(self.recipient),
                         "accounts": {"1001": {"email": "personal@example.test"}, "2002": {"email": "work@example.test"}},
                         "folders": {}}

    def backup(self, key, contents, part=None, source=None, left_out=()):
        """Make a real, verified archive the way the helper does, and record it as the latest."""
        name = part.partition("/")[2] if part else key.rpartition("-")[0]
        root = self.base / "source" / name
        root.mkdir(parents=True, exist_ok=True)
        (root / "notes.txt").write_text(contents)
        entry = snapshot(root, self.base / "cloud" / name, self.state / "staging")
        if left_out:
            entry["left_out"] = list(left_out)
        if part:
            group = part.partition("/")[0]
            self.index[key].setdefault(group, {})[name] = {**entry, "source": source or str(root)}
        else:
            self.index[key] = {**entry, "name": name}
        atomic_json(self.state / "backups.json", self.index)
        return entry

    def choose(self, key, account):
        if account is None:
            self.settings["folders"].pop(key, None)
        else:
            self.settings["folders"][key] = account
        atomic_json(self.drive / "settings.json", self.settings)

    def token(self, account, refused):
        """The app's side: whoever is really signed in for this account."""
        return self.google.token_for(self.signed_in[account])

    def client(self, account, **options):
        return DriveClient(account, lambda refused: self.token(account, refused), self.google.address,
                           sleep=self.slept.append, timeout=1, **options)

    def copies(self, **options):
        return Copies(self.state, age_tools.folder() / "age", self.client,
                      **{"clock": lambda: self.now, "sleep": self.slept.append, "mac": "this-mac", **options})

    def run_once(self, **options):
        self.copies().run(**options)
        return self.status()

    def status(self):
        return json.loads((self.drive / "status.json").read_text())

    def saved(self):
        return json.loads((self.drive / "state.json").read_text())["copies"]

    def slot(self):
        (slot,) = self.saved().values()
        return slot

    def deletions(self):
        return [path.rpartition("/")[2] for method, path, _ in self.google.requests if method == "DELETE"]

    def outgoing(self):
        return sorted(path.name for path in (self.drive / "outgoing").iterdir())

    def small_pieces(self):
        """Send in small pieces, so that an interruption can happen between them."""
        size, drive_copies.CHUNK_BYTES = drive_copies.CHUNK_BYTES, 262144
        self.addCleanup(setattr, drive_copies, "CHUNK_BYTES", size)
