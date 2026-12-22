# Google Drive copies: threat and data-loss plan

RepoHub can keep one encrypted copy of a chosen folder in the person's own Google Drive, in addition to the iCloud backup. This page says where each secret lives, every place something is deleted and what guards it, and what happens when a step fails. The person's guide is [Google Drive copies](DRIVE_COPIES.md).

## Who does what

| Process | Knows | Never sees |
| --- | --- | --- |
| The app (native) | The Google sign-in, the recovery code while its window is open | |
| `drive_worker.py`, started by the app for one job and talking only over its own pipes | A one-hour access token, archives, encrypted files, Drive file ids | The refresh token, the recovery code |
| `age` and `age-keygen` 1.4.0, bundled and pinned by SHA-256 | The public key; the recovery code only over a pipe while creating, checking or opening | |
| The local helper on `127.0.0.1` and its web server | Nothing about Drive. It has no Drive route, setting or status | Everything above |

Because the helper knows nothing about Drive, a Drive copy cannot count as the iCloud upload, delete an iCloud archive sooner or change what "backed up" means. The app gives the panel its Drive status directly, without the web server.

## Where secrets live

| Secret | Where | Protection |
| --- | --- | --- |
| Refresh token | The login Keychain only, one item per account, not synced by iCloud | Never in a file, log, web page or process argument. Not given to the worker |
| Access token | Memory of the app and the worker | Sent only over a pipe and to `www.googleapis.com`. Redirects are refused |
| Sign-in code | Memory of the app | PKCE (S256), a random one-time state, a listener on `127.0.0.1` only that closes after one valid answer or five minutes |
| Recovery code (age private key) | The person's password manager | Created in memory, shown once in a window that can't be selected or captured, pasted back and tested before anything can be turned on. Never written to disk. The clipboard entry is marked concealed and this-Mac-only and is cleared afterwards, if it is still there |
| Upload session address | `drive/state.json`, mode 0600 | Can only add encrypted bytes to one upload. Never shown |
| Google client id and secret | The built app | Supplied when building, not in Git. Google does not treat a desktop client's secret as confidential |

Google sees: the account, encrypted file sizes and times, neutral file names and a plain note about opening them. It does not see folder names, file names, contents or checksums of the unencrypted archive.

## Rules for one copy

`drive/state.json` has a record per folder part: the account's fixed id, the *current* copy, at most one *pending* upload and *replaced* copies waiting for deletion. A record belongs to one source: another folder that later gets the same name starts its own. The file is written to disk before each step that depends on it, and only the worker writes it, holding one lock for its whole life. It lives beside `data/`, not in it, so it is not part of any backup. If it exists but can't be read, everything stops: no upload and no deletion, until the person starts over with new records.

The records name the Mac they were made on. Records copied to another Mac are set aside, never used to delete anything, so two Macs can't replace each other's copies.

1. Every new access token is first used to ask Google which account it belongs to. If that isn't the account the folder names, the job stops.
2. Encrypt the archive that the iCloud backup already verified, as a stream, into an encrypted file in the app's private folder. Its bytes are hashed while they are read; a difference from the recorded checksum stops the copy, and so does an archive that a practice restore couldn't restore. The public key must have the fingerprint that was recorded when the recovery code was tested. There is no unencrypted temporary file.
3. The encrypted stream starts with a label (an empty gzip part, which `tar` skips) holding the folder's name, the archive's checksum and what was left out, so another Mac can restore and check it. Google can't read it.
4. Require room in Drive for the new copy while the old one is still there.
5. Ask Google for a file id and save it. Every attempt at this upload uses that id, so a repeated upload can't create a second file. An id is never used again once its file was seen.
6. Upload in a resumable session. After any uncertain answer, ask for that id and its marker before sending again. A pending upload is finished before a newer archive is copied.
7. The upload is confirmed only when Google reports the same id, marker, size and SHA-256, owned by this account and not in the trash. If Google gives no checksum for ten minutes, the encrypted file is downloaded again and hashed instead.
8. Save the confirmed copy as current and the earlier one as replaced. Only then delete the replaced one.
9. Once a day, ask whether the current copy is still there and unchanged. If it isn't, say so and make a new one.

## Everything that is deleted

| What | When | Guard |
| --- | --- | --- |
| A replaced copy in Drive | After rule 8 | In the same run the current copy is read again and is confirmed, and no practice restore ever found its archive unusable (`unusable-archives.json` remembers this after a new backup replaced the archive). The old file's id is recorded here, its marker names this app, this copy and that exact upload, this account owns it, and its size and SHA-256 are still the recorded ones |
| An upload that arrived damaged | Google reports another size or SHA-256 than was sent | Same marker checks. Never the current copy |
| Copies of one folder | The person turns it off. No question is asked, because the iCloud backup stays | Same marker and content checks. Only the copies of what the folder holds now, and what a move left behind; one of an included folder that is gone from this Mac stays in the list |
| The copy in the earlier account | The person gives the folder another account, and the new account has its copy | The new copy is read again and confirmed as in rule 8, comes from the same source and from a backup that is at least as new, and has no problem. All of this is checked again before every attempt. Then the same checks as above. Changing back, or unlinking the new account, keeps it |
| Copies of one account | The person unlinks it and chooses **Delete** | Same marker and content checks. The default is **Keep**, which also withdraws a move or an earlier deletion that didn't finish |
| One copy in the list | The person chooses **Delete** and confirms | Same checks. The worker refuses a copy that is in use, even if the list on screen is older |
| The encrypted file on this Mac | The upload is confirmed, or its last piece was never sent, so no file can exist | Only a file named by the app's own upload ids, inside `drive/outgoing`. One that no pending upload names is a crash's leftover and is removed too |
| Restore work folders | A restore ends, or the app starts after one was cut off | The existing restore rules. The unencrypted archive goes first |
| The Keychain item | Unlinking, after any chosen deletions are confirmed and access was withdrawn | Only the named account's item. Access is withdrawn at Google only if the sign-in really belongs to that account |
| Every Keychain item of this feature | The person starts over because the choices can't be read | Without those records no account could be unlinked any more |

Never deleted: a Drive folder (deleting one deletes everything in it), the note, a file without this app's marker, a file whose id isn't recorded here, a file whose contents were changed in Drive, and anything because a folder disappeared from this Mac. An answer that can't be understood is never a reason to delete.

## What happens at each point of failure

| Failure | Result |
| --- | --- |
| Encryption stops, or this Mac is full | The partial file is removed. The old copy stays |
| No room in Drive, before or during the upload | The old copy stays. The status says so. Nothing is deleted to make room |
| Connection lost, Mac asleep, app closed | The encrypted file and session are kept, and the next run asks Google how far it came. The worker stops when the app does |
| The last answer is lost | Look for the recorded id. If it is there, check it and finish. If not, continue with the same id |
| Session expired | A new session with the same id and the same encrypted file |
| The new copy or its Drive folder was put in the trash | It isn't confirmed. A new folder and a new id are used next time |
| Crash after Google confirmed but before the record was saved | The pending record still names the id, so the next run finds and confirms it |
| Crash before the replaced copy was deleted, or the answer to a deletion is lost | It is still on the replaced list. The next run reads it again; "not found" means it is done |
| Sign-in refused or withdrawn | The status asks to connect again. Nothing else changes. A locked Keychain means "try later" |
| Another account signs in | Stop and say so. That sign-in is not saved |
| Unlinking with **Delete** fails halfway | The account stays linked and the status says so. Access is withdrawn only after the deletions |
| The app ends right after a folder was turned off or moved | The choice is saved, but the earlier copy stays. It is in the list, where the person can delete it |
| Folder deleted from this Mac | Its Drive copy stays and can be restored |
| `state.json` lost, or another Mac | Copies are found by their marker and can be restored. They are never deleted automatically, because their ids aren't recorded here |
| Recovery code lost | The copies can't be opened by anyone. The iCloud backup is not affected |
| Recovery code replaced | New copies use the new code. Each older copy needs the old code until it is replaced, and the panel says which |

## Accepted limits

- A process that already runs as this user can read the folders themselves, so it is outside what this protects against.
- Withdrawing access at Google applies to the whole app for that account, so unlinking on one Mac also disconnects another Mac that uses the same account.
- Swift and Python can't promise to erase a secret from memory.
- If Google hides earlier files after access was withdrawn and given again, a leftover encrypted file can stay in Drive. No copy is lost by it.
- A failure in the worker is reported by its kind only, never with an address, a name or a trace.
