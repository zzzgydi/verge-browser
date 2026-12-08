# Fingerprint-Chromium

`fingerprint-chromium` is an optional open-source Chromium-based fingerprint browser engine ([`adryfish/fingerprint-chromium`](https://github.com/adryfish/fingerprint-chromium)).

- **No license key required.**
- **Native CDP support**: works with `POST /sandbox/{id}/cdp/apply`, `agent-browser --cdp`, screenshots, and GUI actions.
- **Supports both `xvfb_vnc` and `xpra`**, plus GPU flags, proxies, timezone, locale, and persistent profiles (`/workspace/browser-profile`).
- **Not bundled in the default runtime images**: mount an extracted Linux `x86_64` (amd64) build from the Docker host to keep the default runtime images lightweight and multi-architecture.

## 1. Download and extract a Linux `x86_64` build

Obtain a Linux `x86_64` release archive from [`adryfish/fingerprint-chromium`](https://github.com/adryfish/fingerprint-chromium/releases) and extract it to an absolute directory on the Docker host (for example `.local/fingerprint-chromium`):

```bash
mkdir -p .local/fingerprint-chromium
# Extract the downloaded Linux x86_64 archive so the `chrome` executable is inside the directory:
tar -xf ungoogled-chromium_*_linux.tar.xz --strip-components=1 -C .local/fingerprint-chromium
chmod +x .local/fingerprint-chromium/chrome
```

> Note: Linux `x86_64` (amd64) is required. Containers are launched with `--platform linux/amd64`, and the host directory is mounted read-only at `/opt/verge/fingerprint-chromium`.

## 2. Configure the API server

Set these environment variables in your API process or `.env`:

```dotenv
VERGE_FINGERPRINT_CHROMIUM_ENABLED=true
VERGE_FINGERPRINT_CHROMIUM_BINARY_DIR=/absolute/path/to/verge-browser/.local/fingerprint-chromium
# Optional: override if the executable inside the directory has a different relative path
VERGE_FINGERPRINT_CHROMIUM_BINARY=chrome
```

Verify readiness with `GET /runtime/engines`:

```bash
curl -H "Authorization: Bearer $VERGE_BROWSER_TOKEN" \
  "$VERGE_BROWSER_URL/runtime/engines"
```

When configured, the `fingerprint-chromium` entry reports `"available": true`, `"automation": "cdp"`, and `"kinds": ["xvfb_vnc", "xpra"]`.

## 3. Create and automate a sandbox

Create a sandbox with `--browser-engine fingerprint-chromium`. You may optionally pass `--fingerprint-seed` (a positive 32-bit integer between `1` and `2147483647`). If omitted, Verge deterministically derives a stable 32-bit positive seed from the sandbox ID so the fingerprint remains consistent across pause, resume, and browser restarts.

```bash
verge-browser sandbox create \
  --alias fp-demo \
  --browser-engine fingerprint-chromium \
  --fingerprint-seed 123456789 \
  --locale en-US \
  --timezone America/New_York \
  --json

CDP_URL="$(verge-browser sandbox cdp fp-demo --mode reusable --ttl-sec 300 --json | jq -r '.cdp_url')"
agent-browser --cdp "$CDP_URL" snapshot -i
```

By default, Verge launches `fingerprint-chromium` with:

- `--fingerprint=<seed>` (custom or deterministic per-sandbox seed)
- `--fingerprint-brand=Chrome`
- Layer 1 flags (`--disable-blink-features=AutomationControlled`, `--force-webrtc-ip-handling-policy=disable_non_proxied_udp`, `--remote-debugging-address=127.0.0.1`, `--lang=<locale>`, `TZ`, persistent `--user-data-dir=/workspace/browser-profile`, GPU flags, and proxy flags)
