#!/usr/bin/env bash
set -euo pipefail

DISPLAY_NUM="${DISPLAY:-:100}"
BROWSER_WINDOW_WIDTH="${BROWSER_WINDOW_WIDTH:-1440}"
BROWSER_WINDOW_HEIGHT="${BROWSER_WINDOW_HEIGHT:-900}"
BROWSER_LOCALE="${BROWSER_LOCALE:-zh-CN}"
BROWSER_USER_DATA_DIR="${BROWSER_USER_DATA_DIR:-/workspace/browser-profile}"
BROWSER_DOWNLOAD_DIR="${BROWSER_DOWNLOAD_DIR:-/workspace/downloads}"
DEFAULT_URL="${DEFAULT_URL:-https://github.com/zzzgydi/verge-browser}"

mkdir -p "${BROWSER_USER_DATA_DIR}" "${BROWSER_DOWNLOAD_DIR}" /tmp/chrome-cache
rm -f "${BROWSER_USER_DATA_DIR}"/Singleton{Cookie,Lock,Socket} || true

export XMODIFIERS="@im=fcitx"
export GTK_IM_MODULE="fcitx"
export QT_IM_MODULE="fcitx"
export LANG="${LANG:-zh_CN.UTF-8}"
export LC_ALL="${LC_ALL:-${LANG}}"
export LC_CTYPE="${LC_CTYPE:-${LC_ALL}}"

MAX_RETRIES=30
COUNT=0
until xdpyinfo -display "${DISPLAY_NUM}" >/dev/null 2>&1 || [ "${COUNT}" -eq "${MAX_RETRIES}" ]; do
  echo "Waiting for xpra display on ${DISPLAY_NUM}... (${COUNT}/${MAX_RETRIES})"
  sleep 1
  COUNT=$((COUNT + 1))
done

if [ "${BROWSER_ENGINE:-chromium}" = "cloakbrowser" ]; then
  exec /opt/sandbox/cloak-venv/bin/python /opt/sandbox/cloak/cloak_runtime.py launch
fi

GPU_FLAGS=("--disable-gpu")
if [ "${GPU_ENABLED:-false}" = "true" ]; then
  if [ -e /dev/nvidia0 ]; then
    # NVIDIA GPU injected via nvidia-container-toolkit: use EGL backed by NVIDIA driver
    echo "NVIDIA GPU detected, using EGL (nvidia-container-toolkit)."
    GPU_FLAGS=(
      "--ignore-gpu-blocklist"
      "--enable-webgl"
      "--enable-webgl2"
      "--use-gl=egl"
    )
  elif compgen -G "/dev/dri/renderD*" > /dev/null 2>&1; then
    # Intel/AMD: Mesa EGL via DRI render node
    echo "Intel/AMD GPU detected (/dev/dri/renderD*), using Mesa EGL."
    GPU_FLAGS=(
      "--ignore-gpu-blocklist"
      "--enable-webgl"
      "--enable-webgl2"
      "--use-gl=egl"
    )
  else
    # No hardware GPU available, fall back to SwiftShader (CPU software rendering)
    echo "No hardware GPU found, falling back to SwiftShader (CPU software rendering)."
    GPU_FLAGS=(
      "--ignore-gpu-blocklist"
      "--enable-webgl"
      "--enable-webgl2"
      "--use-gl=angle"
      "--use-angle=swiftshader"
    )
  fi
fi

PROXY_FLAGS=()
if [ -n "${HTTP_PROXY:-}" ] || [ -n "${HTTPS_PROXY:-}" ]; then
  if [ -n "${HTTP_PROXY:-}" ] && [ -n "${HTTPS_PROXY:-}" ]; then
    _proxy_server="http=${HTTP_PROXY};https=${HTTPS_PROXY}"
  elif [ -n "${HTTP_PROXY:-}" ]; then
    _proxy_server="${HTTP_PROXY}"
  else
    _proxy_server="${HTTPS_PROXY}"
  fi
  PROXY_FLAGS+=("--proxy-server=${_proxy_server}")
fi
if [ -n "${NO_PROXY:-}" ]; then
  PROXY_FLAGS+=("--proxy-bypass-list=${NO_PROXY}")
fi

if [ "${BROWSER_ENGINE:-chromium}" = "fingerprint-chromium" ]; then
  FP_BIN="${FINGERPRINT_CHROMIUM_BIN:-/opt/verge/fingerprint-chromium/chrome}"
  if [ ! -f "${FP_BIN}" ] || [ ! -x "${FP_BIN}" ]; then
    echo "BINARY_MISSING: fingerprint-chromium binary not found or not executable at ${FP_BIN}; mount a Linux x86_64 build at /opt/verge/fingerprint-chromium." >&2
    exit 1
  fi
  FP_HELPER="${FINGERPRINT_CHROMIUM_HELPER:-/opt/sandbox/cloak/fingerprint_chromium_runtime.py}"
  FP_SEED="$("${PYTHON_BIN:-python3}" "${FP_HELPER}" resolve-seed)"
  FP_BRAND="${FINGERPRINT_BRAND:-Chrome}"
  exec "${FP_BIN}" \
    --fingerprint="${FP_SEED}" \
    --fingerprint-brand="${FP_BRAND}" \
    --lang="${BROWSER_LOCALE}" \
    --display="${DISPLAY_NUM}" \
    --no-sandbox \
    --no-first-run \
    --no-default-browser-check \
    --disable-background-networking \
    --disable-dev-shm-usage \
    --disable-blink-features=AutomationControlled \
    --force-webrtc-ip-handling-policy=disable_non_proxied_udp \
    "${GPU_FLAGS[@]}" \
    --disable-features=TranslateUI \
    "${PROXY_FLAGS[@]+"${PROXY_FLAGS[@]}"}" \
    --window-position=0,0 \
    --window-size="${BROWSER_WINDOW_WIDTH},${BROWSER_WINDOW_HEIGHT}" \
    --start-maximized \
    --user-data-dir="${BROWSER_USER_DATA_DIR}" \
    --remote-debugging-address=127.0.0.1 \
    --remote-debugging-port=9222 \
    --disk-cache-dir=/tmp/chrome-cache \
    --force-color-profile=srgb \
    -- \
    "${DEFAULT_URL}"
fi

exec chromium \
  --lang="${BROWSER_LOCALE}" \
  --display="${DISPLAY_NUM}" \
  --no-sandbox \
  --no-first-run \
  --no-default-browser-check \
  --disable-background-networking \
  --disable-dev-shm-usage \
  --disable-blink-features=AutomationControlled \
  --force-webrtc-ip-handling-policy=disable_non_proxied_udp \
  "${GPU_FLAGS[@]}" \
  --disable-features=TranslateUI \
  "${PROXY_FLAGS[@]+"${PROXY_FLAGS[@]}"}" \
  --window-position=0,0 \
  --window-size="${BROWSER_WINDOW_WIDTH},${BROWSER_WINDOW_HEIGHT}" \
  --start-maximized \
  --user-data-dir="${BROWSER_USER_DATA_DIR}" \
  --remote-debugging-address=127.0.0.1 \
  --remote-debugging-port=9222 \
  --disk-cache-dir=/tmp/chrome-cache \
  --force-color-profile=srgb \
  "${DEFAULT_URL}"
