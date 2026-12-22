# Google Drive copies

Repo Hub can keep one extra copy of a folder in your own Google Drive. It is encrypted on your Mac first, so Google can't read it. iCloud stays your main backup: a Google Drive copy never counts as one, and turning it on or off changes nothing about it.

Everything is off until you turn it on, folder by folder. If **Google Drive copies** isn't in Settings, your build was made without a connection to Google and has nothing to set up.

## What Google gets, and what Repo Hub can see

- **Google gets** encrypted files with neutral names, their sizes and dates, and a short note that explains how to open them. It doesn't get your folder names, file names or contents.
- **Repo Hub can see** only the files it made itself in your Google Drive, and the address of the account you linked. It can't list, read or change anything else there.
- **Your Google sign-in** is kept in the Keychain of this Mac. Repo Hub has no server, so nobody else gets it.

If a folder holds files that aren't yours, check that you may keep a copy of them at Google, even an encrypted one.

## Set it up

1. Open **Settings → Google Drive copies** and press **Link an account**, then **Continue**. Sign in with Google in your browser and allow Repo Hub to see and change *the files it creates*. Back in Repo Hub, check the address and press **Link**.
2. Beside **Recovery code** press **Create**, and **Create** again. Press **Copy**, save the code in your password manager, then press **I saved it**. Copy it *from your password manager* and paste it, so Repo Hub can check that you really have it.
3. Under **Folders to copy**, choose an account beside a folder, check the address and press **Turn on**.

You can link more than one account. Each folder goes to the one you chose for it.

### The recovery code

One code opens all your copies. Repo Hub shows it once and doesn't keep it. **If you lose it, nobody can open the copies**, including us; your iCloud backups are not affected. If that happens, press **Replace** and Repo Hub makes new copies with a new code.

After you replace a code, copies made earlier still need the old one. The list marks them **Needs your earlier code**. Keep the old code until none is left.

## What happens then

- A folder is copied when its iCloud backup is verified and has changed, at most once a day.
- Repo Hub waits on a personal hotspot, in Low Data Mode and while a backup runs. After sleep or a lost connection it continues where it stopped.
- There is one copy of each folder. The earlier one is deleted only after Google confirms that the new one arrived whole, so for a while Google Drive needs room for both. If there isn't room, the earlier copy stays and the row says so.
- Linked folders that you included get a copy of their own.
- If you delete a folder from your Mac, its copy stays.

## Restore a copy

Open **Settings → Google Drive copies**, press **Show** beside **Copies in Google Drive**, then **Restore**, and paste your recovery code. The folder goes into a new folder in `~/Repo Hub Restores`, after every file is compared. Nothing that exists is changed.

On a new Mac, choose **Get my folders back** when Repo Hub opens for the first time, and link the same account. The code is asked for once, for one folder or for all of them. On a Mac that is already set up, link the account and press **Find copies**.

### Restore by hand, without Repo Hub

You need your Google account and your recovery code. The same steps are in the note beside the copies.

1. In Google Drive, open the folder **Repo Hub copies** and download the files you need. Their names don't say which folder is inside, so if you aren't sure, download them all. You see each folder's name when it is opened.
2. On a Mac without Repo Hub, install the free program [age](https://age-encryption.org), version 1.3 or newer (`brew install age`).
3. Open the app **Terminal** (press Command-Space and type *Terminal*), paste all of these lines and press Return:

   ```sh
   (
   set -o pipefail
   PATH="$PATH:/Applications/Repo Hub.app/Contents/Resources/age"
   printf 'Paste your recovery code, then press Return. It stays hidden: '
   read -rs CODE; echo
   mkdir -p ~/"Opened copies"
   for FILE in ~/Downloads/repohub-*.age; do
     OUT=~/"Opened copies/$(basename "$FILE" .age)"
     if mkdir "$OUT" && age --decrypt -i <(printf '%s\n' "$CODE") "$FILE" | tar -xpzf - -C "$OUT"
     then echo "OPENED: $(ls "$OUT")"
     else echo "NOT OPENED: $FILE"; rmdir "$OUT" 2>/dev/null
     fi
   done
   echo 'Finished. Look in the folder "Opened copies" in your home folder.'
   )
   ```

4. It asks for your recovery code. Paste it and press Return. You won't see it.
5. Wait for the word **OPENED**. The folders are then in **Opened copies** in your home folder.

**NOT OPENED** means that the code doesn't fit, the download isn't complete, or that copy was opened before. Nothing is ever replaced, and a folder left behind by a copy that was NOT OPENED is incomplete. If a restored folder is a linked Git checkout, don't run Git in it: its `.git` file still points at the original repo.

## Turn it off

- **One folder:** choose **Off**. Its copy is deleted from Google Drive without a question, or as soon as Google can be reached. Your iCloud backup stays. A copy of an included folder that is no longer on your Mac always stays; delete it in the list if you want.
- **Another account:** choose it beside the folder. The copy in the earlier account is deleted once the new one is confirmed.
- **An account:** press **Unlink**. You are asked whether its copies stay (the default) or are deleted, and then Repo Hub withdraws its access at Google. That also disconnects Repo Hub on your other Macs that use the same account.

You can also withdraw access yourself, at [myaccount.google.com/connections](https://myaccount.google.com/connections). The copies stay in your Google Drive either way, and you can delete them there.

## When a row says something else

| It says | What it means |
| --- | --- |
| Not enough room in Google Drive | The new copy and the earlier one don't fit together. Make room or turn off another folder |
| Sign in again / Signed out | Google no longer accepts the sign-in. Press **Sign in** beside the account |
| Another account answered | The sign-in belongs to a different account than the one you chose. Nothing was sent. Press **Unlink**, then link the right one |
| Waiting for a good iCloud backup | The last archive failed a check, so it isn't copied. See [troubleshooting](TROUBLESHOOTING.md) |
| Waiting for Google to confirm | The file arrived, but Google hasn't given its checksum yet. The earlier copy stays |
| Deleted, changed or moved to the trash in Google Drive | Somebody changed the copy there. Repo Hub makes a new one |
| The records of your copies can't be read | Nothing is copied or deleted until you press **Start over**. Copies in Google Drive stay |

How this is built, and what guards each deletion, is in the [safety plan](DRIVE_COPIES_SAFETY.md).
