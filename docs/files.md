# The File Manager (Admin Panel → Files)

Browse, view, edit, upload, download, rename, copy, change the mode of and delete files on the server, in your browser - for **server
administrators** only. It is off by default.

## Turning it on

Admin Panel → Files → enter your password → **Turn the file manager on**, or on the machine: `sudo ssconfig files on`.
On plain HTTP you must also tick *"I understand, allow it over plain HTTP"* (your password and your files would travel unencrypted).
HTTPS is better: see [HTTPS and certificates](https.md).

Then **open** it with your password. It works as **your own Linux user** (what that user may do). When an action is refused because only
root may do it, the page asks for your password again and gives you **root access for 5 minutes** (a "Drop root" button ends it earlier).
Opening ends after 15 idle minutes (`ssconfig set files.idle_minutes N`, root access: `files.elevate_minutes`).

## How it keeps you safe

| lock | what it does |
|---|---|
| off by default | a fresh install, a settings backup or the generic settings call can't switch it on |
| password to open, again for root | the password is checked by a small root helper itself, throttled and locked after five wrong tries |
| tickets the web service can't forge | the helper hands out signed, short-lived tickets with a key in `/etc/ssc` (root only). The web service keeps them per browser session and never shows them to the page; another session, an expired or changed ticket, or a disabled / demoted account is refused |
| runs as you, not as root | a normal request gives up root before it touches any file, so the ordinary Linux permissions decide; if giving it up fails, nothing is done |
| guard rails, even for root | system folders (`/`, `/etc`, `/usr`, `/var`, `/home`, `/root`, `/opt/ssc`, `/var/lib/ssc` ...) can't be deleted or moved; nothing is written under `/proc`, `/sys`, `/dev`; deleting never follows a link out of a folder; a rename never silently replaces something |
| safe saves | files are written to a temp file and renamed (never half-written), keep their mode and owner, and an edit refuses to overwrite a file somebody changed meanwhile |
| downloads are not shown | served as `application/octet-stream` with `nosniff` - a file can't run as a page |
| uploads need a header | a page of another website can't send one |
| logged | every change (and every read as root) is in **Activity** with the path, never the contents or the password |

## Limits

- Text files up to 2 MB can be edited in the browser (UTF-8, no binary); uploads up to 512 MB.
- At most 5000 entries are listed per folder; no recursive search; no zip download of folders.
- The administrator's web account name must be the same as a Linux user (the installer makes them the same).
- Root access is full control of the machine. The guard rails stop the obvious disasters, not every mistake.
- Tested here with real files and every refusal above, **not yet on a real installed server** (the root part - switching to your Linux user, the systemd socket - has not run for real yet).
