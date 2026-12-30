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

Pass one to four image paths followed by a single quoted prompt. Quote each path that contains spaces. The model receives all images in one message, in the order you supply them. Each file can be a PNG, JPEG, WebP, or non-animated GIF up to 8 MiB. The CLI checks the file signature, not the GIF frame count.

A successful image request prints only the completed answer to stdout. Errors go to stderr. Exit status is 2 for bad arguments and 1 for an operation that fails.

The prompt and image bytes are sent to Codex. The CLI does not save them or the reply. It keeps sign-in state in `~/.magi-ai-image-tools/`, separate from other Codex tools. Use a trusted local home directory and keep this directory private (mode 0700). `logout` removes this CLI's local sign-in.

## Agent skill

See [`skills/view-image/SKILL.md`](skills/view-image/SKILL.md) for agent instructions on inspecting images with the CLI.

## Tests

Run the offline checks without an account or OpenSSL:

```sh
blood pkg fetch
blood check
blood lint
BLOOD_NO_VERDICT_CACHE=1 blood test
BLOOD_NO_VERDICT_CACHE=1 blood test --release --guard
```

On macOS with Homebrew OpenSSL, use the wrapper and require the offline check for the native adapter and system roots:

```sh
BLOOD_CC="$PWD/scripts/openssl-cc" VIEW_IMAGE_REQUIRE_OPENSSL=1 BLOOD_NO_VERDICT_CACHE=1 blood test
BLOOD_CC="$PWD/scripts/openssl-cc" VIEW_IMAGE_REQUIRE_OPENSSL=1 BLOOD_NO_VERDICT_CACHE=1 blood test --release --guard
```

These tests do not open the sign-in port or send requests to Codex.
