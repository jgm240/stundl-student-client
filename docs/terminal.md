# The Terminal (a shell in the Admin Panel)

**Admin Panel → Terminal** opens a shell on the server in your browser, as your own Linux account. `sudo` works from there with that
Linux user's password. It is for **server administrators** only (not space administrators, not students).

This is full control of the machine through a web page. That is why it is **off by default** and has several locks.

## Turning it on

1. Admin Panel → Terminal → enter your password → **Turn the terminal on**, or on the machine: `sudo ssconfig terminal on`.
2. If you are on plain **HTTP**, the page warns that the shell and your password would travel unencrypted on the network, and asks you to tick
   *"I understand, allow it over plain HTTP"*. HTTPS is not required - but it is better (see [HTTPS and certificates](https.md): "HTTP and HTTPS
   together" turns HTTPS on without giving up HTTP, and you can open the terminal from the https:// address).
3. Admin Panel → Terminal → enter your password → **Open a shell**.

Turning it off (`sudo ssconfig terminal off` or the panel) closes the helper socket and ends open sessions.
While it is off, **nothing listens**: the helper's socket does not exist.

## What stands in the way

| lock | what it does |
|---|---|
| off by default | a fresh install, a settings backup or the generic settings call can't switch it on; only the password-confirmed call or the console |
| HTTP is a choice | over plain HTTP only after you accepted that on purpose (the tick above, or `terminal.allow_http`); over HTTPS no question asked. It is decided for each request, so with "HTTP and HTTPS together" the https:// address always works |
| server administrator | the account must be a server administrator (not in a space), enabled |
| the password every time | asked at each session, wrong tries are throttled (and remembered in the audit log), then locked for ten minutes after five |
| same origin | another website can't use your signed-in tab to open a shell (the WebSocket's `Origin` must be this server) |
| a root helper that does not trust the web service | `terminal_helper.py` checks again: terminal on, administrator, password, a Linux account of the same name that is in the group `sudo`/`admin`/`wheel`, not `root`, a normal user id |
| runs as you, not as root | the shell is your Linux user's login shell; the helper drops root before it runs anything, and refuses if that failed |
| limits | at most 3 terminals at once, ends after 15 idle minutes (`ssconfig set terminal.idle_minutes N`), at most 8 hours, ends when the browser closes |
| logged | every open, close, refusal and switch is in **Activity** (never the password or what you typed) |

## How it works

Browser (xterm.js, bundled in `server/vendor/`) ⇄ WebSocket `/api/admin/terminal` in the web service (user `ssc`, standard library only)
⇄ Unix socket `/run/ssc-terminal.sock` (root:ssc 0660) ⇄ `terminal_helper.py` as root, one process per session (systemd socket activation),
which starts the shell on a pseudo-terminal as your Linux user.

## Honest limits

- The administrator's web account name must be the same as a Linux user (the installer makes them the same). Otherwise the terminal says so.
- If somebody has your administrator **password and a signed-in session** they get a shell; the password prompt per session protects against a
  stolen session cookie, not against a stolen password. Use a long password, and prefer SSH keys for everyday work.
- `sudo` asks for the Linux password, which can differ from the web password if you changed one of them.
- What you type is not recorded; only that a session happened.
- Tested here with the real pseudo-terminal, the WebSocket layer and every refusal above, but **not yet on a real installed server**.
