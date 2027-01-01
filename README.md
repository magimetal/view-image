# view-image

Ask a Codex model one question about up to four local images. The CLI uses your ChatGPT subscription through [blood-codex](https://github.com/magimetal/blood-codex). It does not need an OpenAI API key or the official Codex CLI.

## Build

Live requests require Apple silicon macOS, Blood 0.0.30, and Homebrew OpenSSL. Install Xcode Command Line Tools that provide Apple Clang 17 or newer at `/usr/bin/clang`. The `scripts/openssl-cc` wrapper always runs that compiler, regardless of `PATH`. From this directory, with no toolchain override:

```sh
unset BLOOD_TOOLCHAIN
blood --version  # Expect 0.0.30 from the package pin.
brew install openssl
blood pkg fetch
BLOOD_CC="$PWD/scripts/openssl-cc" blood check
BLOOD_CC="$PWD/scripts/openssl-cc" blood build --release --frozen -o ./view-image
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

## Agent skill

See [`skills/view-image/SKILL.md`](skills/view-image/SKILL.md) for agent instructions on inspecting images with the CLI.

## Tests

Run the offline suite from the repo root on Apple silicon macOS:

```sh
python3 scripts/test-offline.py
```

Use Python 3 and the [build prerequisites](#build). Run `blood pkg fetch` once if you need to populate the locked dependency cache. The suite checks that cache offline.

The suite builds the unmodified CLI with the OpenSSL wrapper and checks OpenSSL and the system CA file without signing in. It also checks that a stub build refuses to sign in. Both CLIs run with disposable homes and no network access. The suite runs Blood tests in dev, guarded dev, and guarded release. Separate builds from temporary source copies connect only to loopback fixtures. With synthetic credentials, they check model filtering, image bytes and order, size limits, streamed replies, and retries. The HTTPS fixture checks that a trusted certificate works and that an untrusted certificate causes the handshake to fail without a complete HTTP request. The shipped CLI has no fixture switch. The suite never opens the sign-in port. The sandbox denies Blood and CLI subprocesses read and write access to your real sign-in directory.

For quick checks without OpenSSL, run `blood check`, `blood lint`, and `blood test`. They do not replace the full suite.

**Optional live smoke test (not part of the suite):** Only with the account owner's authorization, run the wrapper-built binary with a new temporary `HOME`. Sign in there, list models, and send one harmless prompt with a small, non-sensitive image you have permission to share. Log out with the same temporary `HOME` and remove it. This sends the image and prompt to Codex and checks real authentication, TLS, and provider acceptance, which the loopback fixture cannot verify.
