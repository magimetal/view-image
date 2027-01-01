#!/usr/bin/env python3
"""Build and exercise view-image without contacting a provider (macOS)."""

import base64
from collections import deque
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
from threading import Thread

ROOT = Path(__file__).resolve().parent.parent
LIMIT = 8 * 1024 * 1024
STATE = ".magi-ai-image-tools"
USAGE = (
    b"Usage: view-image login | models | logout\n"
    b"       view-image --model MODEL IMAGE [IMAGE ...] PROMPT\n"
    b"       Pass 1 to 4 images (up to 8 MiB each) and one nonempty prompt.\n"
)
SIGNED_OUT = b"Not signed in. Run view-image login.\n"
UNSAFE = b"~/.magi-ai-image-tools must be a private directory (mode 0700), not a symlink.\n"
LOGOUT = b"Signed out.\n"
READ_ERROR = b"Could not read image 2. Use a readable regular file no larger than 8 MiB.\n"
FORMAT_ERROR = b"Unsupported format for image 2. Use PNG, JPEG, WebP, or a non-animated GIF.\n"
ACCESS, ACCOUNT = "synthetic-access-secret", "synthetic-account"
PROMPT = 'What does "設定" mean?\nLine 2: \\'
# A 1x1 logical screen, a two-color palette, and LZW codes clear, 0, end.
GIF_SCREEN = bytes.fromhex("01000100800000000000ffffff")
GIF_FRAME = bytes.fromhex("2c0000000001000100000202440100")
GIF_COMMENT = b"\x21\xfe\x02\x2c\x3b\x00"


def require(ok, label):
    # Never include actual CLI output, request bodies or wire headers in logs.
    if not ok:
        raise SystemExit(f"FAIL: {label}")


def sandbox_args(home, *other_homes, port=None):
    policy = "(version 1) (allow default) (deny network*)"
    args = ["/usr/bin/sandbox-exec"]
    # Resolve only the homes, not their protected children. Seatbelt parameters
    # keep path characters out of the policy source.
    homes = dict.fromkeys(path.resolve(strict=True) for path in (home, *other_homes))
    for i, path in enumerate(homes):
        name = f"AUTH_STATE_{i}"
        args += ["-D", f"{name}={path / STATE}"]
        policy += f' (deny file-read* file-write* (subpath (param "{name}")))'
    if port is not None:
        policy += f' (allow network-outbound (remote ip "localhost:{port}"))'
    return [*args, "-p", policy]


def build(scratch, lane, sandbox, fixture_url=None, *, tls=False):
    project = scratch / lane
    project.mkdir()
    for source in sorted(ROOT.glob("[!.]*.blood")) + [ROOT / "package.lock"]:
        require(not source.is_symlink(), "build inputs must not be symlinks")
        shutil.copyfile(source, project / source.name)
    if fixture_url is not None:
        # Enable blood-codex's loopback Client only in a disposable source copy.
        # No alternate CLI logic or runtime switch.
        main = project / "main.blood"
        source = main.read_text(encoding="utf-8")
        store = 'store: std.path.join(dir, "auth.json")'
        original = f"codex.Client {{ {store} }}"
        require(source.count(original) == 1, "fixture client source anchor")
        client = (
            f'codex.Client {{ {store}, responses_url: "{fixture_url}/reply", models_url: "{fixture_url}/models",'
            f' token_url: "{fixture_url}/token", allow_loopback: true }}'
        )
        source = source.replace(original, client)
        if tls:
            original = "codex.Verified(codex.SYSTEM_CA)"
            require(source.count(original) == 1, "fixture TLS provider source anchor")
            source = source.replace(original, 'codex.Verified("fixture-ca.pem")')
        main.write_text(source, encoding="utf-8")

    env = os.environ.copy()
    for key in ("BLOOD_TOOLCHAIN", "BLOOD_CC", "VIEW_IMAGE_REQUIRE_OPENSSL"):
        env.pop(key, None)
    env["BLOOD_NO_VERDICT_CACHE"] = "1"
    if lane != "stub":
        wrapper = project / "scripts/openssl-cc"
        wrapper.parent.mkdir()
        require(not (ROOT / "scripts/openssl-cc").is_symlink(), "compiler wrapper must not be a symlink")
        shutil.copy2(ROOT / "scripts/openssl-cc", wrapper)
        env["BLOOD_CC"] = str(wrapper)
        env["VIEW_IMAGE_REQUIRE_OPENSSL"] = "1"

    def blood(*args, capture=False):
        print(f"[{lane}] blood {' '.join(args)}", flush=True)
        result = subprocess.run([*sandbox, "blood", *args], cwd=project, env=env,
                                stdout=subprocess.PIPE if capture else None, text=True)
        if capture:
            print(result.stdout.rstrip(), flush=True)
        require(result.returncode == 0, f"{lane}: blood {' '.join(args)} (exit {result.returncode})")
        return result.stdout

    pins = re.findall(r'^[ \t]*toolchain:[ \t]*"([0-9]+\.[0-9]+\.[0-9]+)"[ \t]*,?[ \t]*$',
                      (project / "package.blood").read_text(encoding="utf-8"), re.MULTILINE)
    require(len(pins) == 1, f"{lane}: expected one toolchain pin in package.blood")
    version = blood("--version", capture=True).split()
    require(version[:2] == ["blood", pins[0]], f"{lane}: expected Blood {pins[0]} from package.blood")

    blood("pkg", "fetch", "--offline")
    blood("check")
    if lane == "shipping":
        blood("lint")
        blood("test", "-k", "OpenSSL readiness")
        blood("test", "--dev")
        blood("test", "--dev", "--guard")
        blood("test", "--release", "--guard")
    blood("build", "--release", "--frozen", "-o", "view-image")
    return project / "view-image"


def invoke(sandbox, binary, home, label, args, status=0, out=b"", err=b""):
    try:
        result = subprocess.run(
            [*sandbox, str(binary), *args],
            cwd=home, env={"HOME": str(home), "TMPDIR": str(home), "PATH": "/usr/bin:/bin"},
            stdin=subprocess.DEVNULL, capture_output=True, timeout=25,
        )
    except subprocess.TimeoutExpired:
        raise SystemExit(f"FAIL: {label}: CLI timed out") from None
    require(result.returncode == status, f"{label}: exit {result.returncode}, expected {status}")
    require(result.stdout == out, f"{label}: stdout differs")
    require(result.stderr == err, f"{label}: stderr differs")


def sign_in(state):
    auth = state / "auth.json"
    auth.write_text(json.dumps(dict(access=ACCESS, refresh="synthetic-refresh-secret",
                                    account_id=ACCOUNT, login_id="synthetic-login",
                                    expires_at_ms=9_000_000_000_000)), encoding="utf-8")
    auth.chmod(0o600)
    return auth


def local_checks(scratch, sandbox, shipping, stub, image):
    home = scratch / "local-home"
    home.mkdir(mode=0o700)
    state = home / STATE

    def cli(label, args, **expected):
        invoke(sandbox, shipping, home, label, args, **expected)
        print(f"PASS shipping: {label}", flush=True)

    for args in ([], ["-h"], ["--help"]):
        cli(f"help {args or '(no args)'}", args, out=USAGE)
    ask = ["--model", "vision", image]
    for label, args in [
        ("unknown command", ["unknown"]), ("extra operand", ["models", "extra"]),
        ("invalid model ID", ["--model", "vision;route", image, PROMPT]),
        ("blank prompt", [*ask, " \n "]), ("five images", [*ask, *([image] * 4), PROMPT]),
    ]:
        cli(label, args, status=2, err=b"Invalid arguments.\n" + USAGE + b"\n")

    cli("logout with no state directory", ["logout"], err=LOGOUT)
    require(not state.exists(), "logout with no state did not create a directory")
    for mode in ("missing directory", "missing auth"):
        if mode == "missing auth":
            state.mkdir(mode=0o700)
        cli(f"models with {mode}", ["models"], status=1, err=SIGNED_OUT)
        cli(f"image request with {mode}", [*ask, PROMPT], status=1, err=SIGNED_OUT)

    auth = sign_in(state)
    cli("logout with synthetic auth", ["logout"], err=LOGOUT)
    require(not auth.exists(), "logout removed synthetic sign-in")
    cli("logout again", ["logout"], err=LOGOUT)
    require(not auth.exists(), "repeated logout left sign-in absent")
    auth.write_bytes(b"corrupt synthetic sign-in")
    auth.chmod(0o600)
    cli("logout with corrupt auth", ["logout"], status=1,
        err=b"Sign-in must be renewed. Run view-image login.\n")
    require(auth.read_bytes() == b"corrupt synthetic sign-in", "corrupt sign-in left intact")
    auth.unlink()
    state.chmod(0o755)
    cli("unsafe state permissions", ["models"], status=1, err=UNSAFE)
    state.chmod(0o700)
    # Logout can leave a lock file behind; keep the target inside the test home.
    target = home / "symlink-target"
    state.rename(target)
    sentinel = sign_in(target).read_bytes()
    state.symlink_to(target, target_is_directory=True)
    cli("state symlink", ["logout"], status=1, err=UNSAFE)
    require(state.is_symlink() and (target / "auth.json").read_bytes() == sentinel,
            "symlink and its target were not changed")
    state.unlink()
    state.write_bytes(b"not a directory")
    cli("state is a regular file", ["models"], status=1, err=UNSAFE)

    home = scratch / "stub-home"
    home.mkdir(mode=0o700)
    invoke(sandbox, stub, home, "stub login preflight", ["login"], status=1,
           err=b"Sign-in unavailable. Rebuild with OpenSSL headers and scripts/openssl-cc.\n")
    require(not list(home.iterdir()), "stub login did not create state")
    print("PASS stub: OpenSSL unavailable before sign-in", flush=True)


def event(kind, **fields):
    return b"data: " + json.dumps(dict(type=kind, **fields)).encode() + b"\n\n"


def output(text):
    return event("response.output_item.done",
                 item=dict(type="message", role="assistant", content=[dict(type="output_text", text=text)]))


COMPLETE = event("response.completed", response=dict(id="fixture", status="completed"))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass  # No request lines or raw data in diagnostics.

    def handle(self):
        self.connection.settimeout(5)
        super().handle()

    def submit(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.requests.append((self.command, self.path, self.headers, body))
        status, mime, chunks = self.server.replies.popleft() if self.server.replies else (400, "text/plain", [])
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(sum(map(len, chunks))))
        self.end_headers()
        for chunk in chunks:
            self.wfile.write(chunk)
            self.wfile.flush()

    do_GET = do_POST = submit


class FixtureServer(HTTPServer):
    failed = False
    tls = None

    def get_request(self):
        conn, addr = super().get_request()
        if self.tls is not None:
            conn.settimeout(5)
            try:
                conn = self.tls.wrap_socket(conn, server_side=True)
            except OSError as error:
                self.handshake_errors.append(error.reason if isinstance(error, ssl.SSLError) else type(error).__name__)
                conn.close()
                raise
        return conn, addr

    def handle_error(self, _request, _client_address):
        self.failed = True
        print("HTTP fixture: unexpected server error", file=sys.stderr, flush=True)


@contextmanager
def fixture(tls=None):
    with FixtureServer(("127.0.0.1", 0), Handler) as server:
        server.tls = tls
        server.requests, server.replies, server.handshake_errors = [], deque(), []
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()
        require(not server.failed, "HTTP fixture failed")


def json_reply(value, status=200):
    return status, "application/json", [json.dumps(value).encode()]


def stream(*events):
    return 200, "text/event-stream", events


def wire(request, images, label):
    _, _, headers, body = request
    try:
        data = json.loads(body)
    except ValueError:
        raise SystemExit(f"FAIL: {label}: request is not JSON") from None
    require(isinstance(data, dict), f"{label}: request object")
    require(data.get("model") == "vision", f"{label}: model ID")
    require(data.get("stream") is True and data.get("store") is False, f"{label}: stream, no store")
    require(data.get("tools") == [] and data.get("parallel_tool_calls") is False, f"{label}: no tools")
    thread = headers.get("session-id")
    require(thread and headers.get("thread-id") == thread == data.get("prompt_cache_key"), f"{label}: request ID")
    content = [dict(type="input_text", text=PROMPT)]
    for path, mime in images:
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        content.append(dict(type="input_image", image_url=f"data:{mime};base64,{encoded}"))
    require(data.get("input") == [dict(type="message", role="user", content=content)],
            f"{label}: prompt and original image bytes in order")


def provider_checks(scratch, sandbox, binary, server, images, oversized):
    home = scratch / "fixture-home"
    home.mkdir(mode=0o700)
    state = home / STATE
    state.mkdir(mode=0o700)
    sign_in(state)

    def call(label, args, replies=(), *, sent=None, status=0, out=b"", err=b""):
        server.requests.clear()
        server.replies = deque(replies)
        invoke(sandbox, binary, home, label, args, status, out, err)
        requests = server.requests
        require(len(requests) == len(replies), f"{label}: got {len(requests)} submissions, expected {len(replies)}")
        for method, path, headers, body in requests:
            route = ("GET", "/models?client_version=0.177.3") if sent is None else ("POST", "/reply")
            require((method, path) == route, f"{label}: method and path")
            require(headers.get("Authorization") == f"Bearer {ACCESS}" and
                    headers.get("chatgpt-account-id") == ACCOUNT, f"{label}: synthetic sign-in headers")
        if sent and requests:
            wire(requests[0], sent, label)
            # Include IDs and the raw body, not just the decoded image content.
            require(all(req[:2] == requests[0][:2] and dict(req[2]) == dict(requests[0][2]) and
                        req[3] == requests[0][3] for req in requests[1:]), f"{label}: retry changed request")
        print(f"PASS fixture: {label} ({len(requests)} submissions)", flush=True)

    def ask(label, selected, replies=(), **expected):
        args = ["--model", "vision", *(path for path, _ in selected), PROMPT]
        call(label, args, replies, sent=selected, **expected)

    models = [dict(slug=slug, visibility=visibility) for slug, visibility in [
        ("vision", "list"), ("hidden", "hide"), ("vision;unsafe", "list"),
        ("-flag", "list"), ("設定", "list"), ("", "list"), ("Vision_2.1-beta", "list"),
    ]]
    call("model filtering and order", ["models"], [json_reply(dict(models=models))], out=b"vision\nVision_2.1-beta\n")
    call("no safe model IDs", ["models"], [json_reply(dict(models=models[1:-1]))], status=1,
         err=b"Codex returned no usable model IDs.\n")
    call("empty model list", ["models"], [json_reply(dict(models=[]))], status=1,
         err=b"Codex did not list any models for this account.\n")
    completed = stream(output("Completed answer.\n"), COMPLETE)
    ask("one image, keep final newline", images[:1], [completed], out=b"Completed answer.\n")
    ask("four images, including GIF89a and exactly 8 MiB", images, [completed], out=b"Completed answer.\n")
    ask("four images at 8 MiB each", [images[1]] * 4, [completed], out=b"Completed answer.\n")
    still = scratch / "still87.gif"
    still.write_bytes(b"GIF87a" + GIF_SCREEN + GIF_FRAME + b";")
    ask("single-frame GIF87a", [(still, "image/gif")], [completed], out=b"Completed answer.\n")

    animated = scratch / "animated.gif"
    animated.write_bytes(b"GIF89a" + GIF_SCREEN + GIF_FRAME * 2 + b";")
    ask("animated second image", [images[0], (animated, "image/gif"), images[1]], status=1, err=FORMAT_ERROR)
    large_gif = scratch / "large.gif"
    large_gif.write_bytes(b"GIF89a\x01\x0f\x70\x08" + GIF_SCREEN[4:] + GIF_FRAME + b";")  # 3841x2160
    ask("GIF over the pixel limit as second image", [images[0], (large_gif, "image/gif")],
        status=1, err=b"GIF image 2 exceeds the 8,294,400-pixel limit.\n")

    invalid = scratch / "not an image.png"
    invalid.write_bytes(b"not an image")
    for label, path, error in [
        ("one byte over 8 MiB", oversized, READ_ERROR), ("missing second image", scratch / "missing", READ_ERROR),
        ("directory as second image", home, READ_ERROR), ("unsupported second image", invalid, FORMAT_ERROR),
    ]:
        ask(label, [images[0], (path, None)], status=1, err=error)

    # Deliberately echo sensitive-looking data in raw errors; none belongs in
    # stdout, stderr, or test diagnostics. All material is synthetic.
    private = f"raw provider message: {ACCESS} {PROMPT} data:image/png;base64,iVBORw0KGgo="
    def failed(code):
        return event("response.failed", response=dict(status="failed", error=dict(code=code, message=private)))

    partial = event("response.output_text.delta", delta="Discarded partial text")
    transient = stream(partial, output("Discarded assistant item"), failed("server_error"))
    reasoning = event("response.output_item.done", item=dict(type="reasoning", summary=[dict(text="Private summary")]))
    completed_retry = stream(event("response.reasoning_summary_text.delta", delta="Private reasoning delta"),
                             reasoning, output("Final answer."), COMPLETE)
    one = images[:1]
    ask("partial output then successful retry", one, [transient, completed_retry], out=b"Final answer.\n")
    ask("transient retries exhausted, no extra CLI retry", one, [transient] * 4, status=1,
        err=b"Provider still unavailable after retries. Try again later.\n")
    ask("empty completion", one, [stream(COMPLETE)], status=1, err=b"Codex returned no text.\n")
    ask("terminal context error after partial output", one, [stream(partial, failed("context_length_exceeded"))],
        status=1, err=b"The model's context is full. Try a shorter prompt or a smaller image.\n")
    ask("terminal quota error, no retry", one,
        [json_reply(dict(error=dict(code="insufficient_quota", message=private)), status=429)],
        status=1, err=b"Account usage limit reached. Check subscription.\n")

    # Both bodies cross Codex's 64 KiB error-body bound. Put the quota code
    # past the short prose fallback but before the cut in the message.
    large_message = private + "x" * 65_536
    ask("oversized 429 with a complete quota code, no retry", one,
        [json_reply(dict(error=dict(detail="x" * 400, code="usage_not_included", message=large_message)), status=429)],
        status=1, err=b"Account usage limit reached. Check subscription.\n")
    unavailable = json_reply(dict(error=dict(message=large_message)), status=503)
    ask("oversized 503 preserves status and bounded retries", one, [unavailable] * 4,
        status=1, err=b"Codex refused request (503).\n")


def tls_checks(scratch, offline, homes, image):
    cert, key = scratch / "fixture-cert.pem", scratch / "fixture-key.pem"
    result = subprocess.run(
        [*offline, "/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
         "-keyout", key, "-out", cert],
        capture_output=True,
    )
    require(result.returncode == 0, "generate disposable localhost certificate")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)

    home = scratch / "tls-home"
    home.mkdir(mode=0o700)
    state = home / STATE
    state.mkdir(mode=0o700)
    sign_in(state)
    roots = home / "fixture-ca.pem"
    shutil.copyfile(cert, roots)
    args = ["--model", "vision", image, PROMPT]
    with fixture(tls) as server:
        port = server.server_port
        binary = build(scratch, "tls-fixture", offline, f"https://localhost:{port}", tls=True)
        loopback = sandbox_args(*homes, port=port)
        server.replies.append(stream(output("Verified answer."), COMPLETE))
        invoke(loopback, binary, home, "verified localhost TLS", args, out=b"Verified answer.\n")
        require(not server.handshake_errors, "verified TLS: no handshake errors")
        require(len(server.requests) == 1, "verified TLS: one request")
        require(server.requests[0][:2] == ("POST", "/reply"), "verified TLS: method and path")
        wire(server.requests[0], [(image, "image/png")], "verified TLS")

        shutil.copyfile("/etc/ssl/cert.pem", roots)
        server.requests.clear()
        invoke(loopback, binary, home, "untrusted localhost TLS", args, status=1,
               err=b"TLS verification failed. Check system roots and network.\n")
    require(server.handshake_errors == ["TLSV1_ALERT_UNKNOWN_CA"], "untrusted TLS: expected an unknown-CA alert")
    require(not server.requests, "untrusted TLS: no complete HTTP request")
    print("PASS fixture: verified TLS; untrusted TLS sent an unknown-CA alert and no complete HTTP request", flush=True)


def main():
    require(sys.platform == "darwin", "the built CLI suite needs macOS and the OpenSSL wrapper")
    commit = subprocess.check_output(["git", "rev-parse", "--verify", "HEAD"], cwd=ROOT, text=True).strip()
    changes = subprocess.check_output(
        ["git", "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"], cwd=ROOT,
    )
    print(f"Commit: {commit} (worktree: {'dirty' if changes else 'clean'})", flush=True)
    # Capture both homes before setting disposable HOME for CLI subprocesses.
    homes = (Path.home(), Path(pwd.getpwuid(os.getuid()).pw_dir))
    offline = sandbox_args(*homes)
    with tempfile.TemporaryDirectory(prefix="view-image-offline-") as temp:
        scratch = Path(temp).resolve()
        png, jpeg, webp, gif, oversized = [scratch / name for name in
                                          ("spaced image.dat", "limit.jpg", "third.webp", "fourth.gif", "over.jpg")]
        png.write_bytes(b"\x89PNG\r\n\x1a\n")
        webp.write_bytes(b"RIFFabcdWEBP")
        gif.write_bytes(b"GIF89a" + GIF_SCREEN + GIF_COMMENT + GIF_FRAME + b";")
        for path, size in ((jpeg, LIMIT), (oversized, LIMIT + 1)):
            with path.open("wb") as file:
                file.write(b"\xff\xd8\xff")
                file.truncate(size)
        shipping = build(scratch, "shipping", offline)
        stub = build(scratch, "stub", offline)
        local_checks(scratch, offline, shipping, stub, png)
        with fixture() as server:
            driver = build(scratch, "fixture", offline, f"http://127.0.0.1:{server.server_port}")
            loopback = sandbox_args(*homes, port=server.server_port)
            images = [(png, "image/png"), (jpeg, "image/jpeg"), (webp, "image/webp"), (gif, "image/gif")]
            provider_checks(scratch, loopback, driver, server, images, oversized)
        tls_checks(scratch, offline, homes, png)
    print("PASS: all offline checks", flush=True)


if __name__ == "__main__":
    main()
