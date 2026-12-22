"""The few Google Drive requests that encrypted copies need, for one expected account.

Nothing here decides what to keep or delete. An access token is asked for when it is needed, is held in
memory only, and is sent to no address except Google's own. Redirects are refused for the same reason.
"""
import http.client
import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request

GOOGLE_API = "https://www.googleapis.com"
TIMEOUT_SECONDS = 60
CHUNK_BYTES = 8 * 1024 ** 2  # Google requires multiples of 256 KiB.
REPLY_BYTES = 4 * 1024 ** 2
PAUSES = (1, 4, 15)  # Seconds before each repeated request, when repeating it is harmless.
FILE_FIELDS = "id,name,mimeType,size,sha256Checksum,appProperties,ownedByMe,trashed,createdTime"
FOLDER_TYPE = "application/vnd.google-apps.folder"
BUSY = {"rateLimitExceeded", "userRateLimitExceeded", "backendError"}


class DriveError(Exception):
    """A request that didn't give a usable answer.

    reason: offline, busy, signed_out, wrong_account, no_room, refused or unexpected.
    After offline, busy and unexpected the request may still have taken effect.
    """
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would send the access token along to another address."""
    def redirect_request(self, *args, **kwargs):
        return None


class Reply:
    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, body

    def json(self):
        try:
            value = json.loads(self.body)
        except ValueError:
            raise DriveError("unexpected") from None
        if not isinstance(value, dict):
            raise DriveError("unexpected")
        return value

    def error_reason(self):
        try:
            error = json.loads(self.body)["error"]
            return error["errors"][0]["reason"]
        except (ValueError, KeyError, IndexError, TypeError):
            return None

    def failure(self):
        reason = self.error_reason()
        if reason == "storageQuotaExceeded":
            return DriveError("no_room")
        if self.status in (408, 429) or self.status >= 500 or reason in BUSY:
            return DriveError("busy")
        return DriveError("signed_out" if self.status == 401 else "refused")


class Outgoing(io.RawIOBase):
    """A piece of a file to send. Sending it in small parts keeps a slow connection from timing out."""
    def __init__(self, data, check, progress):
        self.data, self.check, self.progress, self.position = memoryview(data), check, progress, 0

    def readable(self):
        return True

    def read(self, size=-1):
        self.check()
        end = len(self.data) if size < 0 else self.position + size
        block = bytes(self.data[self.position:end])
        self.position += len(block)
        self.progress(self.position)
        return block


class DriveClient:
    def __init__(self, account, ask_token, api=GOOGLE_API, check=lambda: None, sleep=time.sleep,
                 timeout=TIMEOUT_SECONDS):
        """account is Google's fixed id of the expected account. ask_token(refused) returns an access token.

        refused is the token that Google didn't accept, or None. check() raises when the work must stop.
        """
        self.account, self.ask_token, self.api = account, ask_token, api
        self.check, self.sleep, self.timeout = check, sleep, timeout
        self.opener = urllib.request.build_opener(NoRedirect)
        self.token = None

    # MARK: Requests

    def send(self, method, url, body=None, headers=None):
        """One request, sent once. Every HTTP status is an answer; no answer raises DriveError."""
        self.check()
        request = urllib.request.Request(url, body, {"User-Agent": "RepoHub", **(headers or {})}, method=method)
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                return Reply(response.status, response.headers, self.whole_body(response))
        except urllib.error.HTTPError as error:
            with error:
                try:
                    return Reply(error.code, error.headers, error.read(REPLY_BYTES))
                except (OSError, http.client.HTTPException):
                    return Reply(error.code, error.headers, b"")
        except (OSError, http.client.HTTPException):
            raise DriveError("offline") from None

    @staticmethod
    def whole_body(response):
        body = response.read(REPLY_BYTES + 1)
        if len(body) > REPLY_BYTES:
            raise DriveError("unexpected")
        return body

    def authorized(self, method, path, query=None, body=None, headers=None):
        """One request with a token that is proven to belong to the expected account."""
        url = self.api + path + ("?" + urllib.parse.urlencode(query) if query else "")
        for last in (False, True):
            token = self.confirmed_token()
            reply = self.send(method, url, body, {**(headers or {}), "Authorization": "Bearer " + token})
            if reply.status != 401:
                return reply
            self.token = None
            if last:
                raise DriveError("signed_out")
            self.refused = token

    refused = None

    def confirmed_token(self):
        """Ask Google whose token it is before it is used for anything else."""
        if self.token:
            return self.token
        for last in (False, True):
            token = self.ask_token(self.refused)
            reply = self.send("GET", self.api + "/drive/v3/about?fields=user(permissionId)", None,
                              {"Authorization": "Bearer " + token})
            if reply.status == 401 and not last:
                self.refused = token
                continue
            if reply.status != 200:
                raise reply.failure()
            user = reply.json().get("user")
            if not isinstance(user, dict) or not user.get("permissionId"):
                raise DriveError("unexpected")
            if user["permissionId"] != self.account:
                raise DriveError("wrong_account")
            self.token, self.refused = token, None
            return token

    def ask(self, method, path, query=None, body=None, headers=None, accept=(200,)):
        """A request that is harmless to repeat, so a lost answer is simply asked for again."""
        for pause in (*PAUSES, None):
            try:
                reply = self.authorized(method, path, query, body, headers)
                if reply.status in accept:
                    return reply
                failure = reply.failure()
            except DriveError as error:
                failure = error
            if pause is None or failure.reason not in ("offline", "busy"):
                raise failure
            self.sleep(pause)

    # MARK: Reading

    def free_bytes(self):
        """Room left in the account, or None when Google reports no limit."""
        quota = self.ask("GET", "/drive/v3/about", {"fields": "storageQuota(limit,usage)"}).json().get("storageQuota")
        try:
            return int(quota["limit"]) - int(quota["usage"]) if "limit" in quota else None
        except (TypeError, KeyError, ValueError):
            raise DriveError("unexpected") from None

    def look(self, file_id):
        """What Google says about one file, or None when it doesn't exist."""
        reply = self.ask("GET", "/drive/v3/files/" + urllib.parse.quote(file_id, safe=""),
                         {"fields": FILE_FIELDS}, accept=(200, 404))
        if reply.status == 404:
            # Only Google's own "no such file" counts, not a page from something in between.
            if reply.error_reason() != "notFound":
                raise DriveError("unexpected")
            return None
        value = reply.json()
        sized = value.get("mimeType") == FOLDER_TYPE or str(value.get("size") or "").isdecimal()
        if value.get("id") != file_id or not sized or not all(isinstance(value.get(name), bool) for name in ("trashed", "ownedByMe")):
            raise DriveError("unexpected")  # An incomplete answer says nothing about the file.
        return value

    def marked(self, kind):
        """Every file of one kind that this app put in the account and that isn't in the trash."""
        found, page = [], None
        while True:
            query = {"q": "appProperties has { key='repohub' and value='" + kind + "' } and trashed = false",
                     "fields": "nextPageToken,files(" + FILE_FIELDS + ")", "pageSize": 100, "spaces": "drive"}
            if page:
                query["pageToken"] = page
            value = self.ask("GET", "/drive/v3/files", query).json()
            if not isinstance(value.get("files"), list):
                raise DriveError("unexpected")
            found += [item for item in value["files"] if isinstance(item, dict) and isinstance(item.get("id"), str)]
            page = value.get("nextPageToken")
            if not page:
                return found

    def download(self, file_id, target, progress=lambda done: None):
        """Write a file's bytes to target, an open file. A broken connection continues where it stopped."""
        done, failures = 0, 0
        while True:
            headers = {"Range": f"bytes={done}-"} if done else {}
            request = urllib.request.Request(
                self.api + "/drive/v3/files/" + urllib.parse.quote(file_id, safe="") + "?alt=media", None,
                {"User-Agent": "RepoHub", "Authorization": "Bearer " + self.confirmed_token(), **headers})
            before = done
            try:
                with self.opener.open(request, timeout=self.timeout) as response:
                    if response.status != (206 if done else 200):
                        raise DriveError("unexpected")
                    expected = response.headers.get("Content-Length")
                    while block := response.read(1024 ** 2):
                        self.check()
                        target.write(block)
                        done += len(block)
                        progress(done)
                if expected is None or done - before == int(expected):
                    return done
                failure = DriveError("offline")
            except urllib.error.HTTPError as error:
                with error:
                    failure = Reply(error.code, error.headers, error.read(REPLY_BYTES)).failure()
                if error.code == 401 and self.refused is None:
                    self.refused, self.token = self.token, None
                    continue
            except (OSError, http.client.HTTPException):
                failure = DriveError("offline")
            failures = 1 if done > before else failures + 1
            if failure.reason not in ("offline", "busy") or failures > len(PAUSES):
                raise failure
            self.sleep(PAUSES[failures - 1])

    # MARK: Creating

    def new_id(self):
        ids = self.ask("GET", "/drive/v3/files/generateIds", {"count": 1, "space": "drive", "type": "files"}).json().get("ids")
        if not isinstance(ids, list) or len(ids) != 1 or not isinstance(ids[0], str) or not ids[0]:
            raise DriveError("unexpected")
        return ids[0]

    def create(self, metadata, text=None):
        """Create a folder or a small text file under an id that was chosen before.

        The id makes repeating this harmless: Google answers 409 when the first attempt did arrive.
        """
        description = json.dumps(metadata)
        if text is None:
            path, query, body, kind = "/drive/v3/files", {"fields": "id"}, description.encode(), "application/json"
        else:
            edge = "repohub-" + metadata["id"]
            path, query = "/upload/drive/v3/files", {"uploadType": "multipart", "fields": "id"}
            body = (f"--{edge}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{description}\r\n"
                    f"--{edge}\r\nContent-Type: text/plain; charset=UTF-8\r\n\r\n{text}\r\n--{edge}--\r\n").encode()
            kind = "multipart/related; boundary=" + edge
        self.ask("POST", path, query, body, {"Content-Type": kind}, accept=(200, 201, 409))

    def replace_text(self, file_id, text):
        """Give a small text file new contents. Repeating it changes nothing more."""
        self.ask("PATCH", "/upload/drive/v3/files/" + urllib.parse.quote(file_id, safe=""),
                 {"uploadType": "media", "fields": "id"}, text.encode(), {"Content-Type": "text/plain; charset=UTF-8"})

    def start_upload(self, metadata, size):
        """Open a resumable session. No file exists until its last byte arrives, so this can be repeated."""
        reply = self.ask("POST", "/upload/drive/v3/files", {"uploadType": "resumable", "fields": FILE_FIELDS},
                         json.dumps(metadata).encode(),
                         {"Content-Type": "application/json; charset=UTF-8", "X-Upload-Content-Length": str(size),
                          "X-Upload-Content-Type": "application/octet-stream"}, accept=(200, 409))
        if reply.status == 409:
            return None  # The file is already there.
        address = reply.headers.get("Location") or ""
        if not address.startswith(self.api + "/upload/drive/v3/files?"):
            raise DriveError("unexpected")
        return address

    def upload_position(self, session, size):
        """How many bytes Google has: a number, size when the file is complete, or None when the session is gone."""
        return self.session_answer(self.send("PUT", session, b"", {"Content-Range": f"bytes */{size}",
                                                                   "Content-Length": "0"}), size)

    def send_piece(self, session, data, start, size, progress=lambda done: None):
        body = Outgoing(data, self.check, lambda done: progress(start + done))
        reply = self.send("PUT", session, body, {
            "Content-Length": str(len(data)), "Content-Type": "application/octet-stream",
            "Content-Range": f"bytes {start}-{start + len(data) - 1}/{size}"})
        return self.session_answer(reply, size)

    @staticmethod
    def session_answer(reply, size):
        if reply.status in (200, 201):
            return size
        if reply.status == 308:
            received = reply.headers.get("Range")
            if received is None:
                return 0
            first, _, last = received.removeprefix("bytes=").partition("-")
            if first != "0" or not last.isdigit() or int(last) >= size:
                raise DriveError("unexpected")
            return int(last) + 1
        failure = reply.failure()
        if failure.reason in ("no_room", "busy"):
            raise failure
        return None  # Google asks to start over after any other refusal.

    # MARK: Deleting

    def delete(self, file_id):
        """Delete one file permanently, sent once. The caller has just proven which file this is."""
        reply = self.authorized("DELETE", "/drive/v3/files/" + urllib.parse.quote(file_id, safe=""))
        if reply.status not in (200, 204) and not (reply.status == 404 and reply.error_reason() == "notFound"):
            raise reply.failure()
