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
import select
import shutil
import subprocess
import sys
import tempfile
from threading import Event, Thread
from time import monotonic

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


def build(scratch, lane, sandbox, port=None, mutate=None):
    project = scratch / lane
    project.mkdir()
    for source in sorted(ROOT.glob("[!.]*.blood")) + [ROOT / "package.lock"]:
        require(not source.is_symlink(), "build inputs must not be symlinks")
        shutil.copyfile(source, project / source.name)
    if port is not None:
        # Follow Codex's tests/native/main.blood: enable its loopback Client only
        # in a disposable source copy. No alternate CLI logic or runtime switch.
        main = project / "main.blood"
        source = main.read_text(encoding="utf-8")
        store = 'store: std.path.join(dir, "auth.json")'
        original = f"codex.Client {{ {store} }}"
        require(source.count(original) == 1, "fixture client source anchor")
        url = f"http://127.0.0.1:{port}"
        client = (
            f'codex.Client {{ {store}, responses_url: "{url}/reply", models_url: "{url}/models",'
            f' token_url: "{url}/token", allow_loopback: true }}'
        )
        main.write_text(source.replace(original, client), encoding="utf-8")

    if mutate is not None:
        mutate(project)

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

    def blood(*args):
        print(f"[{lane}] blood {' '.join(args)}", flush=True)
        result = subprocess.run([*sandbox, "blood", *args], cwd=project, env=env)
        require(result.returncode == 0, f"{lane}: blood {' '.join(args)} (exit {result.returncode})")

    blood("pkg", "fetch", "--offline")
    blood("check")
    if lane == "shipping":
        blood("lint")
        blood("test", "-k", "OpenSSL readiness")
        blood("test")
        blood("test", "--release", "--guard")
    blood("build", "--frozen", "-o", "view-image")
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
        stall = self.server.stall
        self.server.stall = None
        self.send_header("Content-Length", str(sum(map(len, chunks)) + (100 if stall else 0)))
        self.end_headers()
        for chunk in chunks:
            self.wfile.write(chunk)
            self.wfile.flush()
        if stall:
            started, disconnected = stall
            started.set()
            try:
                if self.connection.recv(1) == b"":
                    disconnected.set()
            except ConnectionResetError:
                disconnected.set()
            except TimeoutError:
                pass  # The test, not the fixture, reports a missed cancellation.

    do_GET = do_POST = submit


class FixtureServer(HTTPServer):
    failed = False

    def handle_error(self, _request, _client_address):
        self.failed = True
        print("HTTP fixture: unexpected server error", file=sys.stderr, flush=True)


@contextmanager
def fixture():
    with FixtureServer(("127.0.0.1", 0), Handler) as server:
        server.requests, server.replies, server.stall = [], deque(), None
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
         err=b"Codex did not list any models for this account.\n")
    completed = stream(output("Completed answer.\n"), COMPLETE)
    ask("one image, keep final newline", images[:1], [completed], out=b"Completed answer.\n")
    ask("four images, including GIF89a and exactly 8 MiB", images, [completed], out=b"Completed answer.\n")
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


TOOL = "ask_codex_about_images"
FRAME = 65_536
LEGACY = ("2025-06-18", "2025-11-25")
MODERN = "2026-07-28"
ARGS = dict(model="vision", question=PROMPT, image_ids=["image_1"])


class Mcp:
    def __init__(self, process, version):
        self.process, self.version = process, version
        self.buf = bytearray()
        self.id = 0

    def send(self, method, params=None, *, notify=False):
        message = dict(jsonrpc="2.0", method=method)
        if not notify:
            self.id += 1
            message["id"] = self.id
            if self.version == MODERN:
                params = dict(params or {}, _meta={
                    "io.modelcontextprotocol/protocolVersion": MODERN,
                    "io.modelcontextprotocol/clientCapabilities": {},
                })
        if params is not None:
            message["params"] = params
        self.raw(json.dumps(message).encode() + b"\n")
        return self.id

    def raw(self, data):
        try:
            self.process.stdin.write(data)
            self.process.stdin.flush()
        except OSError:
            require(False, "MCP stdin closed prematurely")

    def receive(self):
        end = monotonic() + 8
        pipe = self.process.stdout
        while b"\n" not in self.buf:
            require(select.select([pipe], [], [], max(0, end - monotonic()))[0], "MCP reply timed out")
            chunk = os.read(pipe.fileno(), 4096)
            require(chunk, "MCP stdout closed before reply")
            self.buf.extend(chunk)
            require(len(self.buf) <= FRAME + 1, "MCP reply exceeds frame bound")
        line, _, self.buf = self.buf.partition(b"\n")
        try:
            reply = json.loads(line)
        except ValueError:
            require(False, "MCP stdout is not JSON-RPC")
        require(isinstance(reply, dict) and reply.get("jsonrpc") == "2.0", "MCP envelope")
        return reply

    def rpc(self, method, params=None):
        call = self.send(method, params)
        reply = self.receive()
        require(reply.get("id") == call, "MCP reply ID")
        return reply

    def discover(self):
        if self.version == MODERN:
            result = self.rpc("server/discover").get("result", {})
            require(result.get("supportedVersions") == [MODERN], "MCP modern discovery")
        else:
            params = dict(protocolVersion=self.version, capabilities={}, clientInfo=dict(name="offline", version="1"))
            result = self.rpc("initialize", params).get("result", {})
            require(result.get("protocolVersion") == self.version, "MCP handshake version")
            self.send("notifications/initialized", notify=True)
        require(set(result.get("capabilities", {})) == {"tools"}, "MCP offers tools only")
        tools = self.rpc("tools/list").get("result", {}).get("tools", [])
        require(len(tools) == 1 and tools[0].get("name") == TOOL, "MCP exposes one Codex tool")
        tool = tools[0]
        require("prompt and image bytes to Codex" in tool.get("title", "") and
                "separate local sign-in" in tool.get("description", "") and "quota" in tool["description"],
                "MCP discovery discloses upload, sign-in and quota")
        schema = tool["inputSchema"]
        require(set(schema["required"]) == set(ARGS) and schema["additionalProperties"] is False,
                "MCP argument schema")
        require(tool["annotations"]["openWorldHint"] is True and tool["annotations"]["readOnlyHint"] is False,
                "MCP approval hints disclose external effect")

    def answer(self, args, text, *, error=False):
        reply = self.rpc("tools/call", dict(name=TOOL, arguments=args))
        result = reply.get("result", {})
        require(result.get("isError", False) is error, "MCP tool result status")
        require(result.get("content") == [dict(type="text", text=text)] and "structuredContent" not in result,
                "MCP text-only result differs")

    def stop(self, *, broken_pipe=False):
        pipe = self.process.stdout if broken_pipe else self.process.stdin
        pipe.close()
        try:
            status = self.process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            require(False, "MCP did not stop on closed stdout" if broken_pipe else "MCP did not stop on EOF")
        require(status == 0 and self.process.stderr.read() == b"", "MCP shutdown status or stderr")
        require(not self.buf and (broken_pipe or not self.process.stdout.read()), "MCP emitted an extra frame")


@contextmanager
def mcp_process(sandbox, binary, home, files=(), version=LEGACY[1]):
    args = [*sandbox, str(binary), "mcp"]
    if files:
        args += ["--approve-codex-upload", *files]
    with subprocess.Popen(args, cwd=home, env={"HOME": str(home), "TMPDIR": str(home), "PATH": "/usr/bin:/bin"},
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            yield Mcp(process, version)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def mcp_local_checks(scratch, sandbox, binary, png):
    home = scratch / "mcp-signed-out"
    home.mkdir(mode=0o700)
    invoke(sandbox, binary, home, "MCP help", ["mcp", "--help"], err=(
        b"Usage: view-image mcp [--approve-codex-upload FILE ...]\n"
        b"Approves up to four absolute file paths for this session. IDs are image_1 through image_4 in file order.\n"
        b"Sends your prompt and the approved image bytes to Codex using view-image's separate local sign-in. "
        b"Uses that account's quota. Returns text only. Use only with the user's approval for this prompt and these images.\n"))
    for version in (*LEGACY, MODERN):
        with mcp_process(sandbox, binary, home, [png], version) as client:
            client.discover()
            client.answer(ARGS, SIGNED_OUT.decode().strip(), error=True)
            client.stop()
        print(f"PASS MCP signed-out discovery, tools/list, call and EOF: {version}", flush=True)
    with mcp_process(sandbox, binary, home) as client:
        client.discover()
        client.stop(broken_pipe=True)  # stdin remains open and there is no pending output
    require(not (home / STATE).exists(), "MCP discovery and signed-out call did not create state")
    print("PASS MCP idle closed stdout with stdin still open", flush=True)


def mcp_approval_checks(scratch, sandbox, binary, server, home, png, oversized):
    fifo = scratch / "image-fifo"
    os.mkfifo(fifo)
    for label, path, err, status in [
        ("directory", home, READ_ERROR, 1), ("FIFO", fifo, READ_ERROR, 1),
        ("oversized", oversized, READ_ERROR, 1), ("missing", scratch / "missing", READ_ERROR, 1),
        ("animated", scratch / "animated.gif", FORMAT_ERROR, 1),
        ("unsupported", scratch / "not an image.png", FORMAT_ERROR, 1),
        ("URL", "https://example.invalid/image.png", b"MCP approvals require absolute local file paths.\n", 2),
    ]:
        server.requests.clear()
        invoke(sandbox, binary, home, f"MCP approval {label}",
               ["mcp", "--approve-codex-upload", png, path], status=status, err=err)
        require(not server.requests, f"MCP approval {label}: expected zero submissions")
    print("PASS MCP startup rejects non-files, missing and oversized files, animated GIF, unsupported formats and URLs", flush=True)


def mcp_provider_checks(scratch, sandbox, binary, server, home, images):
    staged = scratch / "approved snapshot.png"
    staged.write_bytes(images[0][0].read_bytes())
    cases = [
        ("path", dict(ARGS, image_ids=[str(staged)])),
        ("parent traversal", dict(ARGS, image_ids=["../image_1"])),
        ("URL", dict(ARGS, image_ids=["https://example.invalid/image.png"])),
        ("unknown ID", dict(ARGS, image_ids=["image_5"])),
        ("invalid later ID", dict(ARGS, image_ids=["image_1", "unknown"])),
        ("empty IDs", dict(ARGS, image_ids=[])), ("five IDs", dict(ARGS, image_ids=["image_1"] * 5)),
        ("wrong type", dict(ARGS, image_ids="image_1")),
        ("blank question", dict(ARGS, question=" \n\t")), ("missing question", dict(model="vision", image_ids=["image_1"])),
        ("long question", dict(ARGS, question="é" * 2049)),
        ("unsafe model", dict(ARGS, model="vision;routing")), ("long model", dict(ARGS, model="m" * 129)),
        *((k, dict(ARGS, **{k: "synthetic"})) for k in ("credentials", "endpoint", "trust")),
    ]
    invalid = "Expected a model, nonblank question and one to four approved image IDs."
    with mcp_process(sandbox, binary, home, [staged, *(p for p, _ in images[1:])]) as client:
        client.discover()
        staged.unlink()
        staged.symlink_to(images[1][0])  # requests must use the original bytes, not re-open the name
        server.requests.clear()
        for label, args in cases:
            client.answer(args, invalid, error=True)
            require(not server.requests, f"MCP {label}: expected zero submissions")
        client.raw(b"x" * (FRAME + 1) + b"\n")
        require(client.receive().get("error", {}).get("code") == -32600, "MCP oversized frame rejected")
        client.rpc("tools/list")  # the oversized line was skipped without desynchronizing framing
        require(not server.requests, "MCP invalid inputs submitted to Codex")
        print("PASS MCP invalid arguments and oversized frame with zero submissions; framing recovers", flush=True)

        private = f"raw provider error {ACCESS} {staged} {PROMPT} data:image/png;base64,iVBORw0KGgo="
        partial = event("response.output_text.delta", delta="Discarded partial text")
        transient = event("response.failed", response=dict(status="failed", error=dict(code="server_error", message=private)))
        reasoning = event("response.output_item.done", item=dict(type="reasoning", summary=[dict(text="Private summary")]))
        server.replies = deque([stream(partial, output("Discarded item"), transient),
                                stream(reasoning, output("Final answer."), COMPLETE)])
        ordered = ["image_4", "image_2", "image_1", "image_3"]
        client.answer(dict(ARGS, image_ids=ordered), "Final answer.")
        require(len(server.requests) == 2, "MCP retry submission count")
        first, second = server.requests
        wire(first, [images[i] for i in (3, 1, 0, 2)], "MCP four images")
        require(first[:2] == ("POST", "/reply") and second[:2] == first[:2] and
                first[3] == second[3] and dict(first[2]) == dict(second[2]) and
                first[2].get("Authorization") == f"Bearer {ACCESS}" and
                first[2].get("chatgpt-account-id") == ACCOUNT, "MCP retries use identical wire and synthetic sign-in")
        print("PASS MCP approved snapshot, four ordered images (including 8 MiB), no downstream tools, retry and final text", flush=True)

        for reply, case, expected in [
            (stream(output("\x01" * 8192), COMPLETE), "exact text limit", "\x01" * 8192),
            (stream(output("é" * 4097), COMPLETE), "oversized answer", "Codex answer exceeds the MCP text limit."),
            (stream(COMPLETE), "empty reply", "Codex returned no text."),
            (json_reply(dict(error=dict(code="insufficient_quota", message=private)), status=429), "quota", "Codex request failed."),
            (stream(partial, event("response.failed", response=dict(status="failed", error=dict(
                code="context_length_exceeded", message=private)))), "terminal context", "Codex request failed."),
        ]:
            server.replies.append(reply)
            before = len(server.requests)
            client.answer(ARGS, expected, error=case != "exact text limit")
            require(len(server.requests) == before + 1, f"MCP {case}: expected one submission")
        client.stop()
        print("PASS MCP bounded text, empty and terminal replies, no raw errors or partial text", flush=True)


def mcp_busy_check(sandbox, binary, server, home, png, mode):
    with mcp_process(sandbox, binary, home, [png]) as client:
        client.discover()
        server.requests.clear()
        started, disconnected = Event(), Event()
        server.stall = (started, disconnected)
        server.replies = deque([stream(event("response.output_text.delta", delta="Do not return me"))])
        call = client.send("tools/call", dict(name=TOOL, arguments=ARGS))
        require(started.wait(4), "MCP provider did not enter busy stream")
        if mode == "cancel":
            client.answer(ARGS, "Only one Codex call may run at a time.", error=True)
            client.send("notifications/cancelled", dict(requestId=call + 100), notify=True)
            require("result" in client.rpc("ping"), "MCP responsive while provider busy")
            require(not disconnected.is_set(), "MCP cancelled the wrong request")
            client.send("notifications/cancelled", dict(requestId=call), notify=True)
        else:
            client.stop(broken_pipe=mode == "closed stdout")
        require(disconnected.wait(3), f"MCP {mode}: busy provider socket did not close")
        require(len(server.requests) == 1, f"MCP {mode}: expected one submission")
        if mode == "cancel":
            require("result" in client.rpc("ping"), "MCP stayed usable after cancel without a late reply")
            client.stop()
    print(f"PASS MCP {mode} while provider busy: upstream socket closed", flush=True)


def main():
    require(sys.platform == "darwin", "the built CLI suite needs macOS and the OpenSSL wrapper")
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
            driver = build(scratch, "fixture", offline, server.server_port)
            loopback = sandbox_args(*homes, port=server.server_port)
            images = [(png, "image/png"), (jpeg, "image/jpeg"), (webp, "image/webp"), (gif, "image/gif")]
            provider_checks(scratch, loopback, driver, server, images, oversized)
            mcp_local_checks(scratch, offline, shipping, png)
            home = scratch / "fixture-home"
            mcp_approval_checks(scratch, loopback, driver, server, home, png, oversized)
            mcp_provider_checks(scratch, loopback, driver, server, home, images)
            for mode in ("cancel", "EOF", "closed stdout"):
                mcp_busy_check(loopback, driver, server, home, png, mode)
    print("PASS: all offline checks", flush=True)


if __name__ == "__main__":
    main()
