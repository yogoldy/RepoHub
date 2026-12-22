"""A stand-in for Google's sign-in and Drive, on this Mac only, that can fail in chosen ways.

    fake = FakeGoogle(); fake.start() ... fake.stop()

Faults are used in order, each by the first request that matches it:
    fake.fail("PUT", "/upload/", "lose_reply")   the request takes effect, its answer is lost
    fake.fail("GET", "/drive/v3/files/", 503)    answered with this status, without effect
Run as a program it prints its address, for the Swift checks, and takes the same faults at /control.
"""
import hashlib
import http.server
import json
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse


class Account:
    def __init__(self, identity, email, limit=None, other=0):
        self.identity, self.email, self.limit, self.other = identity, email, limit, other
        self.files = {}

    def usage(self):
        return self.other + sum(len(item["bytes"]) for item in self.files.values())


class FakeGoogle:
    def __init__(self):
        self.accounts, self.access, self.refresh, self.codes = {}, {}, {}, {}
        self.sessions, self.issued_ids, self.faults, self.requests = {}, set(), [], []
        self.signing_in = None  # The account a browser would be signed in to.
        self.granted_scope = "https://www.googleapis.com/auth/drive.file"
        self.token_seconds = 3600
        self.damage_uploads = 0  # How many finished uploads lose a byte on arrival.
        self.leave_out = None  # A field that every answer about a file lacks.
        self.hide_checksums = 0  # How many times a file is described without its checksum.
        self.lock = threading.RLock()
        self.on_request = lambda method, path: None

    def start(self):
        fake = self

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                pass  # A client that hangs up is part of the tests.

        class Bound(Handler):
            google = fake
        self.server = Server(("127.0.0.1", 0), Bound)
        self.address = "http://127.0.0.1:%d" % self.server.server_port
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    # Setting the scene

    def add_account(self, identity, email, **options):
        self.accounts[identity] = Account(identity, email, **options)
        return self.accounts[identity]

    def token_for(self, identity):
        token = "access-" + secrets.token_hex(12)
        self.access[token] = (identity, time.time() + self.token_seconds)
        return token

    def fail(self, method, path, how, times=1, reason=None, after=0):
        self.faults.append({"method": method, "path": path, "how": how, "times": times, "reason": reason, "after": after})

    def next_fault(self, method, path):
        with self.lock:
            for fault in self.faults:
                if fault["method"] == method and fault["path"] in path and fault["times"]:
                    if fault["after"]:
                        fault["after"] -= 1
                        continue
                    fault["times"] -= 1
                    return fault
        return None

    def count(self, method, path):
        return sum(1 for item in self.requests if item[0] == method and path in item[1])

    def copies(self, identity):
        return [item for item in self.accounts[identity].files.values()
                if (item.get("appProperties") or {}).get("repohub") == "copy"]

    def store(self, account, metadata, content):
        if self.damage_uploads and content and (metadata.get("appProperties") or {}).get("repohub") == "copy":
            self.damage_uploads -= 1
            content = content[:-1] + bytes([content[-1] ^ 1])
        account.files[metadata["id"]] = {
            "mimeType": "application/octet-stream", "trashed": False, "ownedByMe": True,
            "createdTime": "2026-12-21T10:00:00.000Z", **metadata, "bytes": content}
        return account.files[metadata["id"]]

    def describe(self, item):
        shown = self.complete(item)
        shown.pop(self.leave_out, None)
        return shown

    def complete(self, item):
        shown = {key: value for key, value in item.items() if key != "bytes"}
        if item["mimeType"] != "application/vnd.google-apps.folder":
            shown.update(size=str(len(item["bytes"])), sha256Checksum=hashlib.sha256(item["bytes"]).hexdigest())
            if self.hide_checksums and (item.get("appProperties") or {}).get("repohub") == "copy":
                self.hide_checksums -= 1
                del shown["sha256Checksum"]
        return shown


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    google = None

    def log_message(self, *args):
        pass

    def handle_any(self):
        parsed = urllib.parse.urlparse(self.path)
        self.query = {key: value[0] for key, value in urllib.parse.parse_qs(parsed.query).items()}
        fake = self.google
        fake.requests.append((self.command, self.path, dict(self.headers)))
        fake.on_request(self.command, self.path)
        fault = fake.next_fault(self.command, self.path)
        self.lose_reply = False
        self.keep_only = None
        if fault:
            if fault["how"] == "hang_up":
                return self.hang_up()
            if fault["how"] == "stall":
                time.sleep(3)
                return self.hang_up()
            if fault["how"] == "lose_reply":
                self.lose_reply = True
            elif isinstance(fault["how"], tuple):  # ("half", bytes): only this much of the body arrives.
                self.keep_only = fault["how"][1]
            else:
                self.body()
                return self.problem(fault["how"], fault["reason"])
        for method, pattern, action in ROUTES:
            match = re.fullmatch(pattern, parsed.path)
            if method == self.command and match:
                return action(self, *match.groups())
        self.problem(404, "unknownRoute")

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_any

    # Answers

    def hang_up(self):
        self.close_connection = True
        self.connection.shutdown(socket.SHUT_RDWR)

    def body(self):
        wanted = int(self.headers.get("Content-Length") or 0)
        if self.keep_only is not None:
            return self.rfile.read(min(wanted, self.keep_only))
        return self.rfile.read(wanted)

    def answer(self, status, value=None, headers=None, raw=None):
        if self.lose_reply:
            return self.hang_up()
        data = raw if raw is not None else b"" if value is None else json.dumps(value).encode()
        self.send_response(status)
        for name, content in (headers or {}).items():
            self.send_header(name, content)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def problem(self, status, reason=None):
        reason = reason or {401: "authError", 404: "notFound", 429: "rateLimitExceeded"}.get(status, "backendError")
        self.answer(status, {"error": {"code": status, "message": "synthetic", "errors": [{"reason": reason}]}})

    def account(self):
        token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
        identity, expires = self.google.access.get(token, (None, 0))
        if expires < time.time():
            self.body()
            self.problem(401)
            return None
        return self.google.accounts[identity]

    # Sign-in

    def sign_in_page(self):
        """What a browser does after the person agreed: go to the app's own address."""
        code = "code-" + secrets.token_hex(8)
        self.google.codes[code] = {"identity": self.google.signing_in, **self.query}
        target = self.query["redirect_uri"] + "?" + urllib.parse.urlencode(
            {"code": code, "state": self.query["state"], "scope": self.google.granted_scope})
        self.answer(302, headers={"Location": target})

    def token(self):
        import base64
        form = {key: value[0] for key, value in urllib.parse.parse_qs(self.body().decode()).items()}
        fake = self.google
        if form.get("grant_type") == "authorization_code":
            code = fake.codes.pop(form.get("code"), None)
            verifier = base64.urlsafe_b64encode(hashlib.sha256(form.get("code_verifier", "").encode()).digest()).decode().rstrip("=")
            if (not code or code["code_challenge"] != verifier or code["code_challenge_method"] != "S256"
                    or code["redirect_uri"] != form.get("redirect_uri") or code["client_id"] != form.get("client_id")):
                return self.answer(400, {"error": "invalid_grant"})
            refresh = "refresh-" + secrets.token_hex(12)
            fake.refresh[refresh] = code["identity"]
            return self.answer(200, {"access_token": fake.token_for(code["identity"]), "expires_in": fake.token_seconds,
                                     "refresh_token": refresh, "scope": fake.granted_scope, "token_type": "Bearer"})
        identity = fake.refresh.get(form.get("refresh_token"))
        if identity is None:
            return self.answer(400, {"error": "invalid_grant"})
        self.answer(200, {"access_token": fake.token_for(identity), "expires_in": fake.token_seconds,
                          "scope": fake.granted_scope, "token_type": "Bearer"})

    def revoke(self):
        form = urllib.parse.parse_qs(self.body().decode())
        identity = self.google.refresh.get((form.get("token") or [None])[0])
        if identity is None:
            return self.answer(400, {"error": "invalid_token"})
        # Google withdraws the whole app's access for that person.
        self.google.refresh = {key: value for key, value in self.google.refresh.items() if value != identity}
        self.google.access = {key: value for key, value in self.google.access.items() if value[0] != identity}
        self.answer(200, {})

    # Drive

    def about(self):
        if account := self.account():
            quota = {"usage": str(account.usage())}
            if account.limit is not None:
                quota["limit"] = str(account.limit)
            self.answer(200, {"user": {"permissionId": account.identity, "emailAddress": account.email}, "storageQuota": quota})

    def new_ids(self):
        if self.account():
            identity = "file" + secrets.token_hex(8)
            self.google.issued_ids.add(identity)
            self.answer(200, {"ids": [identity]})

    def listing(self):
        if account := self.account():
            wanted = re.fullmatch(r"appProperties has \{ key='(\w+)' and value='(\w+)' \} and trashed = false", self.query["q"])
            found = [self.google.describe(item) for item in account.files.values()
                     if not item["trashed"] and (item.get("appProperties") or {}).get(wanted[1]) == wanted[2]]
            start = int(self.query.get("pageToken") or 0)
            page = {"files": found[start:start + 2]}  # Small pages, so reading only the first one is noticed.
            if len(found) > start + 2:
                page["nextPageToken"] = str(start + 2)
            self.answer(200, page)

    def file(self, identity):
        if not (account := self.account()):
            return
        item = account.files.get(identity)
        if item is None:
            return self.problem(404)
        if self.query.get("alt") != "media":
            return self.answer(200, self.google.describe(item))
        start = int((self.headers.get("Range") or "bytes=0-").removeprefix("bytes=").rstrip("-"))
        content = item["bytes"][start:]
        if self.keep_only is not None:  # Promise everything, send a part and hang up.
            self.send_response(206 if start else 200)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content[:self.keep_only])
            return self.hang_up()
        self.answer(206 if start else 200, raw=content)

    def remove(self, identity):
        if not (account := self.account()):
            return
        if identity not in account.files:
            return self.problem(404)
        if account.files[identity]["mimeType"] == "application/vnd.google-apps.folder":
            for child in [key for key, item in account.files.items() if identity in (item.get("parents") or [])]:
                del account.files[child]
        del account.files[identity]
        self.answer(204)

    def rewrite(self, identity):
        if not (account := self.account()):
            return
        content = self.body()
        if identity not in account.files:
            return self.problem(404)
        account.files[identity]["bytes"] = content
        self.answer(200, {"id": identity})

    def create(self):
        if not (account := self.account()):
            return
        body = self.body()
        metadata = json.loads(body)
        if metadata["id"] in account.files:
            return self.problem(409, "fileIdInUse")
        self.answer(200, {"id": self.google.store(account, metadata, b"")["id"]})

    def upload(self):
        if not (account := self.account()):
            return
        body = self.body()
        if self.query["uploadType"] == "multipart":
            edge = self.headers["Content-Type"].partition("boundary=")[2].encode()
            parts = [part.split(b"\r\n\r\n", 1)[1].removesuffix(b"\r\n") for part in body.split(b"--" + edge)[1:3]]
            metadata, content = json.loads(parts[0]), parts[1]
            if metadata["id"] in account.files:
                return self.problem(409, "fileIdInUse")
            return self.answer(200, {"id": self.google.store(account, metadata, content)["id"]})
        metadata, size = json.loads(body), int(self.headers["X-Upload-Content-Length"])
        if metadata["id"] in account.files:
            return self.problem(409, "fileIdInUse")
        if account.limit is not None and account.usage() + size > account.limit:
            return self.problem(403, "storageQuotaExceeded")
        name = secrets.token_hex(8)
        self.google.sessions[name] = {"account": account, "metadata": metadata, "size": size, "received": b""}
        self.answer(200, headers={"Location": self.google.address + "/upload/drive/v3/files?uploadType=resumable&upload_id=" + name})

    def session(self):
        session = self.google.sessions.get(self.query.get("upload_id"))
        body = self.body()
        if session is None:
            return self.problem(404)
        if session.get("file"):
            return self.answer(200, self.google.describe(session["file"]))
        given = self.headers["Content-Range"]
        if not given.startswith("bytes */"):
            start, end, size = map(int, re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", given).groups())
            complete = end + 1 == size
            if size != session["size"] or start != len(session["received"]) or (not complete and (end + 1 - start) % 262144):
                return self.problem(400, "badRequest")
            session["received"] += body
            if self.keep_only is not None:
                return self.hang_up()
        if len(session["received"]) == session["size"]:
            if session["metadata"]["id"] in session["account"].files:
                return self.problem(409, "fileIdInUse")
            session["file"] = self.google.store(session["account"], session["metadata"], session["received"])
            return self.answer(200, self.google.describe(session["file"]))
        received = len(session["received"])
        self.answer(308, headers={"Range": f"bytes=0-{received - 1}"} if received else {})

    # For the Swift checks

    def control(self):
        value = json.loads(self.body())
        fake = self.google
        for name, setting in value.get("set", {}).items():
            setattr(fake, name, setting)
        for item in value.get("accounts", []):
            fake.add_account(**item)
        for item in value.get("faults", []):
            fake.fail(**item)
        if value.get("forget_tokens"):
            fake.refresh.clear()
            fake.access.clear()
        self.answer(200, {"refresh": fake.refresh, "copies": {key: len(fake.copies(key)) for key in fake.accounts},
                          "requests": [[method, path] for method, path, _ in fake.requests]})


ROUTES = (
    ("GET", "/o/oauth2/v2/auth", Handler.sign_in_page), ("POST", "/token", Handler.token), ("POST", "/revoke", Handler.revoke),
    ("GET", "/drive/v3/about", Handler.about), ("GET", "/drive/v3/files/generateIds", Handler.new_ids),
    ("GET", "/drive/v3/files", Handler.listing), ("POST", "/drive/v3/files", Handler.create),
    ("GET", r"/drive/v3/files/(\w+)", Handler.file), ("DELETE", r"/drive/v3/files/(\w+)", Handler.remove),
    ("POST", "/upload/drive/v3/files", Handler.upload), ("PUT", "/upload/drive/v3/files", Handler.session),
    ("PATCH", r"/upload/drive/v3/files/(\w+)", Handler.rewrite), ("POST", "/control", Handler.control))


if __name__ == "__main__":
    running = FakeGoogle().start()
    print(running.address, flush=True)
    sys.stdin.read()  # Until the check that started it ends.
