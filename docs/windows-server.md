# SSC Server on Windows

`SSC-Server-x64.exe` (32-bit Windows: `SSC-Server-x86.exe`) is the SSC web server in one program with a window. No installation.

1. Start the EXE. Windows SmartScreen may warn: the program is not signed (*More info → Run anyway*).
2. Create the administrator (login name and password), then press **Start**.
3. When Windows Firewall asks, allow access on **private** networks, or other devices cannot reach the server.
4. **Open admin panel** and add the WebUntis key, accounts, children and spaces.

The **Settings** tab holds the web port, HTTPS (with your own PEM certificate and key), wall-display links and *Start when I sign in*. The server runs only while
the program is open and you are signed in to Windows; `--headless` runs it without a window (for Task Scheduler). Data, keys and the log are in
`%LOCALAPPDATA%\SSC Server`.

Not in the Windows edition (they belong to the Linux server image): network and Wi-Fi setup, SSH, power and sleep schedule, terminal, file manager,
built-in certificate generator and Let's Encrypt, health warnings about the machine, and self-update (download a newer EXE instead).
