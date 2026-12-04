# HTTPS and certificates

## Three ways to serve the web panel

Admin Panel → **Web & links → HTTPS** (or `sudo ssconfig https off|both|on`):

| mode | what happens |
|---|---|
| **Off** | HTTP only, on the web port (8080). The default. |
| **HTTP and HTTPS together** | HTTP stays on the web port, **and** HTTPS is available on its own port (default 8443). HTTPS is voluntary: nobody is locked out. |
| **HTTPS only** | The web port speaks HTTPS and nothing else. Open the https:// address. |

**Redirect HTTP to HTTPS** (only with "together"): a visitor of the http:// address is sent on to the https:// one (HTTP status 307, temporary,
so a browser does not remember it forever). `/health` and Let's Encrypt's challenge are never redirected. `sudo ssconfig https redirect on|off`.

The session cookie is marked *Secure* only on requests that came over HTTPS, so logging in over plain HTTP keeps working.
The Parent (wall display) links on their own port stay plain HTTP.

## Which certificate

Admin Panel → Web & links → **Certificate**, or on the console:

- **Self-signed** (default): made on this machine. Encrypted, but browsers warn once, because nobody vouches for it.
  `sudo ssconfig https selfsigned`.
- **Your own certificate**: paste the certificate (with its chain) and the private key (no passphrase), or
  `sudo ssconfig https cert fullchain.pem privkey.pem`. It is checked first - the key must belong to the certificate and the
  certificate must not have expired - and the old one stays if anything is wrong. The key is stored readable only by the web service.
  Works with a company CA, mkcert, or a Let's Encrypt certificate you got elsewhere.
- **Let's Encrypt** (a real, trusted certificate): enter the domain name of this server and an e-mail address, or
  `sudo ssconfig https letsencrypt school.example.org you@example.org [--staging]`. It uses `certbot` (in the SSC Server image) with a
  *webroot* challenge answered by this web service, so:
  - the **domain must point to this server** (a public DNS name, e.g. a dynamic-DNS name), and
  - **port 80 from the internet must reach this web service** - forward 80 to the web port (8080), or set the web port to 80.
  - The certificate is **renewed automatically** every night (`ssc-cert-renew.timer`); after a renewal the web service restarts.
  - `--staging` uses Let's Encrypt's test server: the whole path works, but browsers do not trust the result. Try that first.

Changing the certificate (and the terminal, and the password-protected things) asks for your password again.

## Honest limits

- The Let's Encrypt path is tested with a fake `certbot` (the command, the files, the installation, the renewal timer, the error messages),
  **not against Let's Encrypt itself** - that needs a real domain.
- A server that is only reachable inside a school or home network has no public name; use your own certificate (e.g. from mkcert or a school CA)
  or the self-signed one.
- Pasting a private key into the Admin Panel over plain HTTP sends it unencrypted; the page says so. Use the console or open the page over HTTPS first.
- HTTPS protects against someone on the network reading or changing the traffic. It is not a login: the password prompts stay.
