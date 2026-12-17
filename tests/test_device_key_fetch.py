"""A receiver moves its update fetches from the install token to its own device key.

Exercised end to end against real git: a small local server speaks git smart-HTTP through
the stock git-http-backend and checks basic auth the way the CieloTrack proxy does (the
install token, or a claimed receiver's own device ID and key). Nothing here needs root or
touches the live receiver.

    python3 tests/test_device_key_fetch.py
"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
from wsgiref.simple_server import WSGIRequestHandler, make_server

SRC = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
TOKEN = "install-token-abc"
DEVICE, KEY = "rx-1", "device-key-1"

results = []


def check(name, condition, detail=""):
    print(f"  {'PASS' if condition else 'FAIL'}  {name}{'  - ' + detail if detail else ''}")
    results.append(bool(condition))


def git(*args, cwd=None, env=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})})


def backend():
    return os.path.join(git("--exec-path").stdout.strip(), "git-http-backend")


class Proxy:
    """Basic-auth gate in front of git-http-backend, like /v1/git on the server."""

    def __init__(self, root):
        self.root = root
        self.accept_device_keys = True
        self.seen = []

    def allowed(self, environ):
        auth = environ.get("HTTP_AUTHORIZATION", "")
        if not auth.startswith("Basic "):
            return False
        user, _, password = base64.b64decode(auth[6:]).decode().partition(":")
        self.seen.append(user)
        if password == TOKEN:
            return True
        return self.accept_device_keys and (user, password) == (DEVICE, KEY)

    def __call__(self, environ, start_response):
        if not self.allowed(environ):
            start_response("401 Unauthorized", [("WWW-Authenticate", 'Basic realm="x"')])
            return [b"no\n"]
        length = int(environ.get("CONTENT_LENGTH") or 0)
        body = environ["wsgi.input"].read(length) if length else b""
        env = {"GIT_PROJECT_ROOT": self.root, "GIT_HTTP_EXPORT_ALL": "1",
               "PATH_INFO": environ["PATH_INFO"], "REQUEST_METHOD": environ["REQUEST_METHOD"],
               "QUERY_STRING": environ.get("QUERY_STRING", ""),
               "CONTENT_TYPE": environ.get("CONTENT_TYPE", ""),
               "CONTENT_LENGTH": str(len(body)), "PATH": os.environ["PATH"]}
        if environ.get("HTTP_GIT_PROTOCOL"):
            env["GIT_PROTOCOL"] = environ["HTTP_GIT_PROTOCOL"]
        out = subprocess.run([backend()], input=body, env=env, capture_output=True).stdout
        head, _, payload = out.partition(b"\r\n\r\n")
        status, headers = "200 OK", []
        for line in head.decode().split("\r\n"):
            name, _, value = line.partition(": ")
            if name.lower() == "status":
                status = value
            elif name:
                headers.append((name, value))
        start_response(status, headers)
        return [payload]


class Quiet(WSGIRequestHandler):
    def log_message(self, *a):
        pass


def setup(tmp):
    work, bare = os.path.join(tmp, "work"), os.path.join(tmp, "srv", "receiver.git")
    git("init", "-q", "-b", "main", work)
    with open(os.path.join(work, "payload.txt"), "w") as f:
        f.write("v1\n")
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", ".", cwd=work)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "v1", cwd=work)
    git("tag", "v1.0.0", cwd=work)
    os.makedirs(os.path.dirname(bare))
    git("clone", "-q", "--bare", work, bare)

    proxy = Proxy(os.path.dirname(bare))
    srv = make_server("127.0.0.1", 0, proxy, handler_class=Quiet)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}/receiver.git"

    install = os.path.join(tmp, "install")
    r = git("clone", "-q", base.replace("http://", f"http://x:{TOKEN}@"), install)
    assert r.returncode == 0, r.stderr
    # The checkout carries the receiver's own scripts, as a real install would.
    for name in ("adopt_device_key.sh", "git-credential-cielotrack"):
        dst = os.path.join(install, name)
        with open(os.path.join(SRC, name)) as s, open(dst, "w") as d:
            d.write(s.read())
        os.chmod(dst, 0o755)
    return proxy, srv, base, install, os.path.join(tmp, "libexec"), os.path.join(tmp, "creds.json")


def write_creds(path, api_key):
    with open(path, "w") as f:
        json.dump({"device_id": DEVICE, "bootstrap_secret": "b", "api_key": api_key}, f)


def adopt(install, creds, libexec):
    return subprocess.run([os.path.join(install, "adopt_device_key.sh"), install, creds, libexec],
                          capture_output=True, text=True, env={**os.environ})


def remote(install):
    return git("remote", "get-url", "origin", cwd=install).stdout.strip()


def test_helper_answers_only_get():
    with tempfile.TemporaryDirectory() as tmp:
        creds = os.path.join(tmp, "c.json")
        write_creds(creds, KEY)
        helper = os.path.join(SRC, "git-credential-cielotrack")
        run = lambda *a: subprocess.run([helper, *a], input="protocol=https\nhost=x\n\n",
                                        capture_output=True, text=True).stdout
        check("get hands git the device ID and key",
              run("--file", creds, "get") == f"username={DEVICE}\npassword={KEY}\n")
        check("store and erase say nothing", run("--file", creds, "store") == ""
              and run("--file", creds, "erase") == "")
        write_creds(creds, None)
        check("an unclaimed receiver has nothing to give", run("--file", creds, "get") == "")
        check("a missing file is not an error",
              run("--file", os.path.join(tmp, "nope.json"), "get") == "")


def test_moves_over_only_when_it_safely_can():
    with tempfile.TemporaryDirectory() as tmp:
        proxy, srv, base, install, libexec, creds = setup(tmp)
        tokened = remote(install)

        write_creds(creds, None)
        r = adopt(install, creds, libexec)
        check("unclaimed: the install token stays", remote(install) == tokened)
        check("...and says why", "not claimed yet" in r.stderr, r.stderr.strip())
        check("the helper is installed outside the checkout either way",
              os.access(os.path.join(libexec, "git-credential-cielotrack"), os.X_OK))

        write_creds(creds, KEY)
        proxy.accept_device_keys = False
        r = adopt(install, creds, libexec)
        check("server not ready: the install token stays", remote(install) == tokened)
        check("...with no helper left registered",
              git("config", "--get-regexp", "credential", cwd=install).stdout == "",
              git("config", "--get-regexp", "credential", cwd=install).stdout)
        check("...and updates still fetch",
              git("fetch", "-q", "--tags", "origin", cwd=install).returncode == 0)

        proxy.accept_device_keys = True
        r = adopt(install, creds, libexec)
        check("claimed and accepted: the remote loses its token",
              remote(install) == base, remote(install))
        check("...and says so", "own device key" in r.stderr, r.stderr.strip())

        # A new release appears; the plain remote fetches it with the device key alone.
        work = os.path.join(tmp, "work")
        with open(os.path.join(work, "payload.txt"), "w") as f:
            f.write("v2\n")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "v2", cwd=work)
        git("tag", "v1.1.0", cwd=work)
        git("push", "-q", os.path.join(tmp, "srv", "receiver.git"), "main", "--tags", cwd=work)
        proxy.seen.clear()
        f = git("fetch", "-q", "--tags", "origin", cwd=install)
        check("the next update fetches with the device key",
              f.returncode == 0 and "v1.1.0" in git("tag", cwd=install).stdout, f.stderr)
        check("...authenticating as the receiver, not the account", DEVICE in proxy.seen
              and "x" not in proxy.seen, str(proxy.seen))

        r = adopt(install, creds, libexec)
        check("running again changes nothing", remote(install) == base and r.stderr == "",
              r.stderr)
        srv.shutdown()


def test_a_public_clone_is_left_alone():
    with tempfile.TemporaryDirectory() as tmp:
        proxy, srv, base, install, libexec, creds = setup(tmp)
        git("remote", "set-url", "origin", "https://github.com/thetopnach/cielotrack-receiver.git",
            cwd=install)
        write_creds(creds, KEY)
        r = adopt(install, creds, libexec)
        check("a GitHub remote is not touched",
              remote(install) == "https://github.com/thetopnach/cielotrack-receiver.git")
        check("...and no helper is registered for it",
              git("config", "--get-regexp", "credential", cwd=install).stdout == "")
        srv.shutdown()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            print(name)
            fn()
    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)
