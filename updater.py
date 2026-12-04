"""Updates SSC from GitHub: new commits (SSC Server, the default) or published releases.

Nothing here runs by itself: the user presses "Check for updates" (or runs `ssc update`). It only talks to this project's
repository over HTTPS and every redirect has to stay on GitHub's own hosts.

  desktop app   downloads the release file for this system and refuses to keep it unless its SHA-256 matches the release's
                SHA256SUMS - you then replace the app yourself (a running program can't replace itself safely)
  SSC Server    installs the release's code into /opt/ssc: staged, compile-checked, import-checked, then swapped in with the old
                copy kept for a roll-back, and the service restarted

  commits       (SSC Server) a new commit on the main branch IS an update - no release needed. Only a commit whose automatic tests
                did not fail is installed, and an update that does not start is rolled back by the root helper.

Honest limit: the server update trusts GitHub's TLS and this repository (a source archive has no signature or checksum of its own).
Following commits means every change that reaches the main branch reaches the servers: only turn that on if you trust this repository's maintainers.
"""
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import ssc_version

REPO = "jgm240/stundl-student-client"
API = "https://api.github.com"
TRUSTED_HOSTS = ("api.github.com", "github.com", "codeload.github.com", "objects.githubusercontent.com",
                 "release-assets.githubusercontent.com", "github-releases.githubusercontent.com")
UA = "SSC-updater"
MAX_DOWNLOAD = 1_500_000_000
_TEST_ALLOW_LOCAL = False          # tests point the updater at a local fake GitHub; never set outside tests

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
BRANCH = "main"
CHANNELS = ("commits", "releases")

TAG_OK = re.compile(r"^v\d+\.\d+\.\d+(?:-(?:alpha|beta|rc)\.\d+)?$")

# What a server install consists of (the same files the image build copies). Nothing else is ever written.
ALLOWED = ["core.py", "ssc.py", "vault.py", "jobs.py", "untis_direct.py", "ssc_imgen.py", "ssc_version.py", "updater.py", "menu_model.py",
           "tui.py", "ui.js", "index.html", "parent.html", "classic/*.html", "LICENSE", "assets/icon.png", "server/*.py", "server/*.html", "server/vendor/*"]
REQUIRED = ["ssc.py", "core.py", "ssc_version.py", "updater.py", "ui.js", "index.html", "parent.html", "server/serverapp.py", "server/ssconfig.py",
            "server/serverconf.py", "server/auth.py", "server/applycfg.py", "server/login.html", "server/admin.html", "server/space.html"]


class UpdateError(Exception):
    pass


# ------------------------------------------------------------------ talking to GitHub (and only GitHub)
def _trusted(url):
    u = urllib.parse.urlparse(url)
    if _TEST_ALLOW_LOCAL and u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost"):
        return True
    return u.scheme == "https" and (u.hostname or "") in TRUSTED_HOSTS


class _Redirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _trusted(newurl):
            raise UpdateError(f"refused a redirect to {urllib.parse.urlparse(newurl).hostname}")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlparse(newurl).netloc != urllib.parse.urlparse(API).netloc:
            new.headers.pop("Authorization", None)                    # the token goes to the API and nowhere else, not even after a redirect
            new.unredirected_hdrs.pop("Authorization", None)
        return new


def _http_problem(e):
    """GitHub's 403/429 almost always mean the rate limit for anonymous requests (60 an hour for the whole network the server is on)."""
    h = e.headers or {}
    if e.code in (403, 429):
        when = ""
        try:
            reset = int(h.get("X-RateLimit-Reset") or 0)
            if reset:
                import datetime
                when = " It resets at " + datetime.datetime.fromtimestamp(reset, datetime.timezone.utc).strftime("%H:%M UTC") + "."
            elif h.get("Retry-After"):
                when = f" Try again in {int(h['Retry-After'])} seconds."
        except (ValueError, OSError, OverflowError):
            pass
        if h.get("X-RateLimit-Remaining") == "0" or e.code == 429 or when:
            return "GitHub answered " + str(e.code) + ": too many update checks from this network (GitHub allows 60 an hour per address, shared by everyone behind the same router)." + when + " Nothing is wrong with the server; try again later."
        return f"GitHub answered {e.code}: access refused (a firewall or proxy of this network may be blocking api.github.com)"
    return f"GitHub answered {e.code}"


def _open(url, timeout=30):
    if not _trusted(url):
        raise UpdateError("refused to contact " + (urllib.parse.urlparse(url).hostname or "that address"))
    headers = {"User-Agent": UA, "Accept": "application/vnd.github+json, application/octet-stream"}
    tok = github_token() if urllib.parse.urlparse(url).netloc == urllib.parse.urlparse(API).netloc else None
    if tok:
        headers["Authorization"] = "Bearer " + tok
    req = urllib.request.Request(url, headers=headers)
    try:
        return urllib.request.build_opener(_Redirects()).open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code == 401 and tok:                                     # a revoked or expired token must not stop updates: go on anonymously
            headers.pop("Authorization")
            try:
                return urllib.request.build_opener(_Redirects()).open(urllib.request.Request(url, headers=headers), timeout=timeout)
            except urllib.error.HTTPError as e2:
                raise UpdateError(_http_problem(e2))
            except (urllib.error.URLError, OSError) as e2:
                raise UpdateError(f"can't reach GitHub: {getattr(e2, 'reason', e2)}")
        raise UpdateError(_http_problem(e))
    except (urllib.error.URLError, OSError) as e:
        raise UpdateError(f"can't reach GitHub: {getattr(e, 'reason', e)}")


# ------------------------------------------------------------------ signing in to GitHub (only to be allowed more API calls: 5000 an hour instead of 60)
GH_VAULT_KEY = "github-token"
GH_CLIENT_ID = ""              # the client id of an OAuth App (with 'Device Flow' switched on) - public by design; `update.github_client_id` in server.json overrides it
_DEVICE = {}


def _vault():
    os.environ.setdefault("SSC_VAULT", "file")
    import vault
    return vault


def github_token():
    """The saved token (server edition only), or None. It has no permissions at all - it only identifies the server to GitHub for the rate limit."""
    if flavor() != "server":
        return None
    try:
        return _vault().get(GH_VAULT_KEY) or None
    except Exception:
        return None


def client_id():
    try:
        import serverconf
        return serverconf.load()["update"].get("github_client_id") or GH_CLIENT_ID
    except Exception:
        return GH_CLIENT_ID


def _gh_post(url, fields, timeout=20):
    if not _trusted(url):
        raise UpdateError("refused to contact that address")
    req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode(), headers={"User-Agent": UA, "Accept": "application/json"}, method="POST")
    try:
        with urllib.request.build_opener(_Redirects()).open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise UpdateError(_http_problem(e))
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise UpdateError(f"can't reach GitHub: {getattr(e, 'reason', e)}")


def device_start():
    """Step 1 of 'Sign in with GitHub': -> {user_code, verification_uri, expires_in, interval}. The admin types the code in at github.com."""
    cid = client_id()
    if not cid:
        raise UpdateError("no OAuth App client id is set (ssconfig set update.github_client_id ...) - or paste a token instead")
    r = _gh_post("https://github.com/login/device/code", {"client_id": cid})
    if "device_code" not in r:
        raise UpdateError("GitHub: " + str(r.get("error_description") or r.get("error") or "no code"))
    _DEVICE.clear()
    _DEVICE.update(code=r["device_code"], until=time.time() + int(r.get("expires_in", 900)), interval=int(r.get("interval", 5)))
    return dict(user_code=r["user_code"], verification_uri=r.get("verification_uri", "https://github.com/login/device"), expires_in=int(r.get("expires_in", 900)),
                interval=int(r.get("interval", 5)))


def device_poll():
    """Step 2, repeated until the admin has approved: -> {done: bool, wait: seconds}. Saves the token when approved."""
    if not _DEVICE or time.time() > _DEVICE["until"]:
        _DEVICE.clear()
        raise UpdateError("the code ran out - start again")
    r = _gh_post("https://github.com/login/oauth/access_token", {"client_id": client_id(), "device_code": _DEVICE["code"],
                                                                 "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
    if r.get("access_token"):
        _DEVICE.clear()
        save_token(r["access_token"], verify=False)
        return dict(done=True)
    err = r.get("error")
    if err in ("authorization_pending", "slow_down"):
        if err == "slow_down":
            _DEVICE["interval"] += 5
        return dict(done=False, wait=_DEVICE["interval"])
    _DEVICE.clear()
    raise UpdateError({"expired_token": "the code ran out - start again", "access_denied": "you said no on github.com"}.get(err, "GitHub: " + str(err or "unknown answer")))


def save_token(token, verify=True):
    token = str(token or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-]{20,255}", token):
        raise UpdateError("that does not look like a GitHub token")
    if verify:
        req = urllib.request.Request(api_base() + "/user", headers={"User-Agent": UA, "Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"})
        try:
            urllib.request.build_opener(_Redirects()).open(req, timeout=20).close()
        except urllib.error.HTTPError as e:
            raise UpdateError("GitHub does not accept this token" if e.code == 401 else _http_problem(e))
        except (urllib.error.URLError, OSError) as e:
            raise UpdateError(f"can't reach GitHub: {getattr(e, 'reason', e)}")
    _vault().set(GH_VAULT_KEY, token)


def forget_token():
    try:
        _vault().delete(GH_VAULT_KEY)
    except Exception:
        pass


def github_status():
    """Signed in or not, as whom, and how many API calls are left this hour (asking for this does not count)."""
    out = dict(signed_in=bool(github_token()), client_id=bool(client_id()), login="", limit=None, remaining=None, reset=None, error="")
    try:
        with _open(f"{api_base()}/rate_limit") as r:
            core = json.loads(r.read().decode("utf-8"))["resources"]["core"]
        out.update(limit=core.get("limit"), remaining=core.get("remaining"), reset=core.get("reset"))
        if out["signed_in"]:
            with _open(f"{api_base()}/user") as r:
                out["login"] = str(json.loads(r.read().decode("utf-8")).get("login", ""))
    except (UpdateError, ValueError, KeyError) as e:
        out["error"] = str(e)
    return out


def api_base():
    return API


def releases():
    """Published releases of the project, newest version first. Drafts and odd tags (like '.untested') are ignored."""
    with _open(f"{api_base()}/repos/{REPO}/releases?per_page=30") as r:
        data = json.loads(r.read().decode("utf-8"))
    out = []
    for x in data if isinstance(data, list) else []:
        tag = str(x.get("tag_name", ""))
        if x.get("draft") or not TAG_OK.match(tag):
            continue
        out.append(dict(tag=tag, version=tag[1:], prerelease=bool(x.get("prerelease")), url=x.get("html_url", ""), notes=str(x.get("body") or ""),
                        published=x.get("published_at", ""),
                        assets=[dict(name=a.get("name", ""), size=a.get("size", 0), url=a.get("browser_download_url", "")) for a in x.get("assets", [])]))
    out.sort(key=lambda r: ssc_version.parse(r["tag"]), reverse=True)
    return out


def default_channel():
    """What the server is set to follow. Desktop apps always use releases (they download a file for their system)."""
    if flavor() != "server":
        return "releases"
    try:
        import serverconf
        return serverconf.load()["update"]["channel"]
    except Exception:
        return "commits"


def check(current=None, include_prerelease=True, channel=None):
    channel = channel or default_channel()
    if channel == "commits":
        return check_commits(current)
    cur = current or ssc_version.VERSION
    rels = [r for r in releases() if include_prerelease or not r["prerelease"]]
    latest = rels[0] if rels else None
    return dict(current=cur, flavor=flavor(), channel="releases", latest=latest["version"] if latest else None, tag=latest["tag"] if latest else None,
                update_available=bool(latest and ssc_version.is_newer(latest["tag"], cur)), url=latest["url"] if latest else "",
                notes=(latest["notes"][:4000] if latest else ""), asset=(pick_asset(latest) or {}).get("name") if latest else None)


# ------------------------------------------------------------------ following commits
def _json(url):
    with _open(url) as r:
        return json.loads(r.read().decode("utf-8"))


def installed_commit(root=None):
    """The commit this install was made from ('' if unknown: installed from a release, or an old image)."""
    try:
        v = (Path(root or os.environ.get("SSC_SERVER_ROOT", "/opt/ssc")) / "COMMIT").read_text().strip()
    except OSError:
        return ""
    return v if SHA_RE.match(v) else ""


def latest_commit():
    d = _json(f"{api_base()}/repos/{REPO}/commits/{BRANCH}")
    sha = str(d.get("sha", ""))
    if not SHA_RE.match(sha):
        raise UpdateError("GitHub sent something unexpected for the newest commit")
    c = d.get("commit") or {}
    return dict(sha=sha, message=str(c.get("message", "")).strip().splitlines()[0][:200] if c.get("message") else "",
                date=str(((c.get("committer") or {}).get("date")) or ""), url=str(d.get("html_url", "")))


def remote_version(sha):
    """VERSION of ssc_version.py at that commit."""
    import base64
    d = _json(f"{api_base()}/repos/{REPO}/contents/ssc_version.py?ref={sha}")
    try:
        text = base64.b64decode(str(d.get("content", ""))).decode("utf-8", "replace")
    except ValueError:
        text = ""
    m = re.search(r'^VERSION\s*=\s*"([^"]+)"', text, re.M)
    if not m:
        raise UpdateError("could not read the version of the newest commit")
    return m.group(1)


def ci_state(sha):
    """Result of the repository's automatic tests for that commit: 'passed', 'failed', 'pending' or 'unknown' (nothing ran / no answer)."""
    try:
        runs = _json(f"{api_base()}/repos/{REPO}/commits/{sha}/check-runs?per_page=100").get("check_runs") or []
    except UpdateError:
        return "unknown"
    seen = [(r.get("status"), r.get("conclusion")) for r in runs]
    if any(c in ("failure", "timed_out", "action_required", "startup_failure") for _, c in seen):
        return "failed"
    if any(s != "completed" for s, _ in seen):
        return "pending"
    return "passed" if any(c == "success" for _, c in seen) else "unknown"


def check_commits(current=None):
    cur = current or ssc_version.VERSION
    c = latest_commit()
    ver = remote_version(c["sha"])
    have = installed_commit()
    state = ci_state(c["sha"])
    avail = c["sha"] != have if have else True                  # unknown origin (a release install): offer it once; afterwards the commit is known
    return dict(current=cur, current_commit=have, flavor=flavor(), channel="commits", latest=f"{ver} ({c['sha'][:7]})", version=ver, tag=c["sha"], sha=c["sha"],
                update_available=avail, url=c["url"], notes=c["message"], date=c["date"], ci=state, asset=None)


def flavor():
    """'server' (installed from the SSC Server image), 'app' (a packaged desktop app) or 'source' (run from a folder)."""
    if getattr(sys, "frozen", False):
        return "app"
    here = Path(__file__).resolve().parent
    if here == Path(os.environ.get("SSC_SERVER_ROOT", "/opt/ssc")).resolve():
        return "server"
    return "source"


# ------------------------------------------------------------------ desktop apps: download + verify
def pick_asset(release, platform=None):
    plat = platform or sys.platform
    want = "windows.zip" if plat.startswith("win") else "linux.tar.gz" if plat.startswith("linux") else None
    if not want:
        return None                                    # no prebuilt app is attached for macOS: build it with build_app.sh
    return next((a for a in release["assets"] if a["name"].endswith(want)), None)


def parse_sums(text):
    out = {}
    for line in str(text).splitlines():
        m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$", line)
        if m:
            out[m.group(2)] = m.group(1).lower()
    return out


def download(url, dest, sha256=None, progress=None):
    """Stream to a temporary file, check size and SHA-256, and only then move it into place."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    h, n = hashlib.sha256(), 0
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".download-")
    try:
        with os.fdopen(fd, "wb") as f, _open(url, timeout=60) as r:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                n += len(chunk)
                if n > MAX_DOWNLOAD:
                    raise UpdateError("the download is far bigger than expected - stopped")
                h.update(chunk)
                f.write(chunk)
                if progress:
                    progress(n)
        if sha256 and h.hexdigest() != sha256.lower():
            raise UpdateError("the download does not match its checksum - it was NOT saved")
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return dest


def download_app(dest_dir, tag=None, platform=None, progress=None):
    rels = releases()
    rel = next((r for r in rels if r["tag"] == tag), None) if tag else (rels[0] if rels else None)
    if not rel:
        raise UpdateError("no release found")
    asset = pick_asset(rel, platform)
    if not asset:
        raise UpdateError("this release has no prebuilt app for this system (on a Mac: build it with ./build_app.sh)")
    sums = next((a for a in rel["assets"] if a["name"] == "SHA256SUMS"), None)
    if not sums:
        raise UpdateError("this release has no SHA256SUMS - refusing to download an unchecked file")
    with _open(sums["url"]) as r:
        expected = parse_sums(r.read().decode("utf-8", "replace")).get(asset["name"])
    if not expected:
        raise UpdateError(f"SHA256SUMS has no entry for {asset['name']}")
    return download(asset["url"], Path(dest_dir) / asset["name"], expected, progress), rel["version"]


# ------------------------------------------------------------------ SSC Server: install the code
def allowed(path, extra=()):
    return any(fnmatch.fnmatch(path, pat) for pat in (*ALLOWED, *extra))


PATTERN_OK = re.compile(r"^[A-Za-z0-9_./*-]{1,100}$")


def incoming_patterns(tar_path):
    """The file list (ALLOWED) of the version that is being installed, read from its updater.py WITHOUT running it. Without this, an old updater
    silently leaves out any new kind of file or folder the new version brings (that is how a server once got the terminal page but not its
    JavaScript). Only plain patterns are taken: no '..', not absolute."""
    import ast
    try:
        with tarfile.open(tar_path, "r:gz") as tar:
            for m in tar:
                parts = [p for p in m.name.split("/") if p not in ("", ".")]
                if len(parts) == 2 and parts[1] == "updater.py" and m.isreg() and m.size < 1_000_000:
                    tree = ast.parse(tar.extractfile(m).read().decode("utf-8", "replace"))
                    for node in tree.body:
                        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "ALLOWED" for t in node.targets):
                            vals = ast.literal_eval(node.value)
                            return [v for v in vals if isinstance(v, str) and PATTERN_OK.match(v) and ".." not in v and not v.startswith(("/", "*", "."))]
    except (OSError, tarfile.TarError, SyntaxError, ValueError):
        pass
    return []


def safe_extract(tar_path, stage, extra=()):
    """Unpack only whitelisted regular files (the archive's top folder is dropped). Anything odd aborts the update."""
    stage, count = Path(stage), 0
    with tarfile.open(tar_path, "r:gz") as tar:
        for m in tar:
            parts = [p for p in m.name.split("/") if p not in ("", ".")]
            if len(parts) < 2:
                continue
            rel = "/".join(parts[1:])
            if m.isdir():
                continue
            if not m.isreg():
                raise UpdateError(f"the archive contains something that is not a plain file ({rel}) - stopped")
            if ".." in parts or m.name.startswith("/") or any(p.startswith("..") for p in parts):
                raise UpdateError(f"unsafe path in the archive ({m.name}) - stopped")
            if not allowed(rel, extra):
                continue
            if m.size > 8 * 1024 * 1024:
                raise UpdateError(f"{rel} is unexpectedly large - stopped")
            target = (stage / rel).resolve()
            if stage.resolve() not in target.parents:
                raise UpdateError(f"unsafe path in the archive ({m.name}) - stopped")
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(m) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            count += 1
    return count


def _run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120, **kw)


def verify_stage(stage):
    missing = [f for f in REQUIRED if not (Path(stage) / f).exists()]
    if missing:
        raise UpdateError("the release is missing files: " + ", ".join(missing))
    for f in Path(stage).rglob("*.py"):
        r = _run([sys.executable, "-m", "py_compile", str(f)])
        if r.returncode != 0:
            raise UpdateError(f"{f.name} does not compile: {(r.stderr or r.stdout).strip()[-200:]}")
    scratch = tempfile.mkdtemp(prefix="ssc-smoke-")
    try:     # the new code must at least import (and read its settings) on this machine
        code = "import sys;sys.path[:0]=[%r,%r];import core,serverconf,auth,serverapp,ssc_version,updater;print(ssc_version.VERSION)" % (str(stage), str(Path(stage) / "server"))
        r = _run([sys.executable, "-I", "-c", code], env={**os.environ, "SSC_DATA_DIR": scratch, "SSC_VAULT": "file"})
        if r.returncode != 0:
            raise UpdateError("the new version does not start: " + (r.stderr or r.stdout).strip()[-300:])
        return r.stdout.strip()
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def install_server(tag=None, root="/opt/ssc", run=None, log=print, channel=None, sha=None, force=False):
    """Install the newest commit of the main branch (channel 'commits') or the newest / the given release into `root`. Returns the new
    version. Raises UpdateError and changes nothing if anything looks wrong."""
    run = run or _run
    root = Path(root)
    channel = "releases" if tag else (channel or default_channel())
    commit = None
    if channel == "commits":
        info = check_commits()
        commit = sha or info["sha"]
        if not SHA_RE.match(commit):
            raise UpdateError("not a commit id")
        if info["ci"] == "failed" and not force:
            raise UpdateError(f"the automatic tests of the newest commit ({commit[:7]}) failed - not installing it")
        if installed_commit(root) == commit:
            raise UpdateError(f"already up to date ({ssc_version.VERSION}, {commit[:7]})")
        expect = None
        url = (f"https://codeload.github.com/{REPO}/tar.gz/{commit}" if not _TEST_ALLOW_LOCAL else f"{api_base()}/tarball/{commit}")
        label = f"commit {commit[:7]}"
    else:
        rels = releases()
        rel = next((r for r in rels if r["tag"] == tag), None) if tag else (rels[0] if rels else None)
        if not rel:
            raise UpdateError("no release found")
        if tag is None and not ssc_version.is_newer(rel["tag"], ssc_version.VERSION):
            raise UpdateError(f"already up to date ({ssc_version.VERSION})")
        expect = rel["version"]
        url = (f"https://codeload.github.com/{REPO}/tar.gz/refs/tags/{rel['tag']}" if not _TEST_ALLOW_LOCAL else f"{api_base()}/tarball/{rel['tag']}")
        label = rel["tag"]
    log(f"Downloading {label} ...")
    work = Path(tempfile.mkdtemp(prefix="ssc-update-", dir=str(root.parent)))
    try:
        tarball = download(url, work / "src.tar.gz")
        stage = work / "stage"
        n = safe_extract(tarball, stage, incoming_patterns(tarball))
        log(f"Unpacked {n} files; checking them ...")
        version = verify_stage(stage)
        if expect is not None and version != expect:
            raise UpdateError(f"the code says it is {version}, but the release is {expect} - stopped")
        if commit and ssc_version.parse(version) and ssc_version.parse(ssc_version.VERSION) and ssc_version.parse(version) < ssc_version.parse(ssc_version.VERSION):
            raise UpdateError(f"that commit is version {version}, older than the installed {ssc_version.VERSION} - stopped")
        (stage / "VERSION").write_text(version + "\n")
        if commit:
            (stage / "COMMIT").write_text(commit + "\n")
        for dirpath, dirs, files in os.walk(stage):
            os.chmod(dirpath, 0o755)
            for f in files:
                os.chmod(os.path.join(dirpath, f), 0o644)
        prev = root.parent / (root.name + ".prev")
        if prev.exists():
            shutil.rmtree(prev)
        if root.exists():
            os.rename(root, prev)
        try:
            os.rename(stage, root)
        except OSError:
            if prev.exists() and not root.exists():
                os.rename(prev, root)                       # could not swap: put the old one back
            raise
        run(["systemctl", "restart", "ssc-server"])
        log(f"Installed {version}{' (' + commit[:7] + ')' if commit else ''}. The previous version is kept in {prev} (ssconfig update --rollback).")
        return version
    finally:
        shutil.rmtree(work, ignore_errors=True)


def rollback(root="/opt/ssc", run=None):
    run = run or _run
    root = Path(root)
    prev = root.parent / (root.name + ".prev")
    if not prev.exists():
        raise UpdateError("there is no previous version to go back to")
    swap = root.parent / (root.name + ".rolledback")
    if swap.exists():
        shutil.rmtree(swap)
    os.rename(root, swap)
    os.rename(prev, root)
    run(["systemctl", "restart", "ssc-server"])
    return (root / "VERSION").read_text().strip() if (root / "VERSION").exists() else "previous"
