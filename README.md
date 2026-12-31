# view-image

Ask a Codex model one question about up to four local images. The CLI uses your ChatGPT subscription through [magi-code-blood's Codex client](https://github.com/magimetal/magi-code-blood/tree/main/packages/codex). It does not need an OpenAI API key or the official Codex CLI.

## Build

Live requests require Apple silicon macOS, Blood 0.0.27, the Xcode Command Line Tools, and Homebrew OpenSSL. From this directory, with no toolchain override:

```sh
unset BLOOD_TOOLCHAIN
blood --version  # Expect 0.0.27 from the package pin.
brew install openssl
blood pkg fetch
BLOOD_CC="$PWD/scripts/openssl-cc" blood check
BLOOD_CC="$PWD/scripts/openssl-cc" blood build --frozen -o ./view-image
```

`blood pkg fetch` verifies the locked dependencies. `blood check` records the checked source for the frozen build.

Use the compiler wrapper above. Without it, the Codex dependency builds a stub that cannot make live requests. The client verifies TLS with OpenSSL and uses the system roots at `/etc/ssl/cert.pem`. This integration is experimental and not for production use.

## Install

After building, copy the binary into a directory on your PATH:

```sh
mkdir -p "$HOME/.local/bin"
install -m 755 ./view-image "$HOME/.local/bin/view-image"
view-image --help
```

If `~/.local/bin` is not on your PATH, add `export PATH="$HOME/.local/bin:$PATH"` to `~/.zshrc` and open a new terminal. The installed binary still needs Homebrew OpenSSL. To update it, rebuild and repeat the `install` command.

## Use

```sh
view-image login
view-image models
view-image --model MODEL_ID "./my screenshot.png" 'What does the error message say?'
view-image --model MODEL_ID before.png after.png 'What changed from image 1 to image 2?'
view-image logout
```

Open the URL printed by `login` in a browser on the same machine. Keep the CLI running so it can receive the callback on local port 1455. Copy a model ID from `models` into `--model`. The account's model list can include models that do not accept images.

Pass one to four image paths followed by a single quoted prompt. Quote each path that contains spaces. The model receives all images in one message, in the order you supply them. Each file can be a PNG, JPEG, WebP, or single-frame GIF up to 8 MiB. The CLI checks the file signature and uses Blood's image decoder to check that a GIF has one decoded frame followed by a trailer. It sends the original bytes unchanged.

The GIF canvas and frame are capped at 8,294,400 pixels (3840 × 2160) to bound the decoder's canvas and pixel index buffers. The decoder caps GIF records and extension sub-blocks at 65,536 chunks to bound the work on files with many small metadata blocks. The 8 MiB file limit bounds the image-data sub-blocks.

A successful image request prints only the completed answer to stdout. Errors go to stderr. Exit status is 2 for bad arguments and 1 for an operation that fails.

The prompt and image bytes are sent to Codex. The CLI does not save them or the reply. It keeps sign-in state in `~/.magi-ai-image-tools/`, separate from other Codex tools. Use a trusted local home directory and keep this directory private (mode 0700). `logout` removes this CLI's local sign-in.

## Experimental MCP server

This is an opt-in prototype for local, text-only MCP hosts. The tool ID is `ask_codex_about_images`. Its display title is **Send prompt and image bytes to Codex (separate sign-in and account quota)**. Each call sends the prompt and approved image bytes to Codex using view-image's separate local sign-in. It uses that account's quota. The host also sees the prompt and answer.

Configure the host to start the built binary over stdio. For example, set the command and arguments to:

```text
/absolute/path/to/view-image mcp --approve-codex-upload "/absolute/path/to/before.png" "/absolute/path/to/after.png"
```

Supply absolute paths to one to four approved files. Use only files from a location you trust at startup. The server loads and validates them once before discovery. It keeps snapshots in memory until exit, so replacing a file after startup does not change what a call sends. The first file is `image_1`, the second is `image_2`, and so on. No path or bytes appear in the MCP catalog. Restart the server when the approvals need to change. With no approved files, the host can list the tool but cannot use it.

Keep per-call approval enabled in your host. Before approving the call, check the question and match the requested IDs against the startup list. Do not enable this tool in a host that runs it automatically without your consent. Tool annotations and descriptions inform the host but do not enforce its approval policy. A host with its own vision may not need this tool.

Discovery works without signing in or using a network connection. Actual calls need the OpenSSL build and the CLI's private sign-in store. Run `view-image login` or `view-image logout` outside the host. There are no MCP sign-in tools or caller-supplied credentials, URLs, or trust options.

Send a model ID (up to 128 bytes), a nonblank question (up to 4,096 UTF-8 bytes), and an ordered array of one to four approved IDs. For example:

```json
{"model":"MODEL_ID","question":"What changed?","image_ids":["image_1","image_2"]}
```

The server handles one Codex call at a time and accepts JSON-RPC lines up to 64 KiB. It returns completed text only, or a short error if the answer is empty or over 8 KiB. Cancellation stops local waiting but cannot undo a submission or guarantee that Codex did not use quota. The host must read the server's stdout pipe to make progress. No HTTP MCP transport, downstream tools, or MCP image results are provided.

## Agent skill

See [`skills/view-image/SKILL.md`](skills/view-image/SKILL.md) for agent instructions on inspecting images with the CLI.

## Tests

Run the offline suite from the repo root on Apple silicon macOS:

```sh
python3 scripts/test-offline.py
```

Use Python 3 and the [build prerequisites](#build). Run `blood pkg fetch` once if you need to populate the locked dependency cache. The suite checks that cache offline.

The suite builds the unmodified CLI with the OpenSSL wrapper and checks OpenSSL and the system CA file without signing in. It also checks that a stub build refuses to sign in. Both CLIs run with disposable homes and no network access. A separate build in a temporary source copy may connect only to the loopback HTTP fixture. It uses synthetic credentials to check model filtering, image bytes and order, the size limit, streamed replies, and retries. The shipped CLI has no fixture switch. The suite never opens the sign-in port. The sandbox denies Blood and CLI subprocesses read and write access to your real sign-in directory.

The suite also drives the MCP binary over real pipes using all three protocol versions supported by its Blood dependency. It checks discovery, ordered snapshots, validation, redaction, size limits, cancellation, EOF, and a closed stdout pipe. The same loopback fixture handles MCP provider calls.

For quick checks without OpenSSL, run `blood check`, `blood lint`, and `blood test`. They do not replace the full suite.

**Optional live smoke test (not part of the suite):** Only with the account owner's authorization, run the wrapper-built binary with a new temporary `HOME`. Sign in there, list models, and send one harmless prompt with a small, non-sensitive image you have permission to share. Log out with the same temporary `HOME` and remove it. This sends the image and prompt to Codex and checks real authentication, TLS, and provider acceptance, which the loopback fixture cannot verify.
