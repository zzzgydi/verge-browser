FROM python:3.11-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:100 \
    XPRA_DISPLAY=:100 \
    XPRA_BIND_HOST=0.0.0.0 \
    XPRA_PORT=14500 \
    XPRA_HTML5=on \
    BROWSER_REMOTE_DEBUGGING_PORT=9222 \
    EXPOSED_CDP_PORT=9223 \
    BROWSER_WINDOW_WIDTH=1440 \
    BROWSER_WINDOW_HEIGHT=900 \
    BROWSER_DOWNLOAD_DIR=/workspace/downloads \
    BROWSER_USER_DATA_DIR=/workspace/browser-profile \
    DEFAULT_URL=about:blank

RUN apt-get update && apt-get install -y --no-install-recommends \
    chromium \
    chromium-l10n \
    xpra \
    libjs-jquery \
    python3-pil \
    openbox \
    socat \
    xdotool \
    wmctrl \
    x11-utils \
    imagemagick \
    curl \
    supervisor \
    fonts-noto-core \
    fonts-noto-cjk \
    fonts-noto-color-emoji \
    fonts-liberation \
    fontconfig \
    libgl1-mesa-dri \
    libglapi-mesa \
    libosmesa6 \
    mesa-utils \
    fcitx \
    fcitx-bin \
    fcitx-table-all \
    fcitx-googlepinyin \
    fcitx-config-gtk \
    fcitx-frontend-all \
    fcitx-frontend-gtk2 \
    fcitx-frontend-gtk3 \
    fcitx-ui-classic \
    dbus-x11 \
    locales \
    tzdata \
    && printf "en_US.UTF-8 UTF-8\nzh_CN.UTF-8 UTF-8\n" > /etc/locale.gen \
    && locale-gen \
    && rm -rf /var/lib/apt/lists/*

ENV XMODIFIERS="@im=fcitx" \
    GTK_IM_MODULE="fcitx" \
    QT_IM_MODULE="fcitx" \
    LC_ALL=zh_CN.UTF-8 \
    LANG=zh_CN.UTF-8

RUN mkdir -p /workspace/downloads /workspace/uploads /workspace/browser-profile /var/log/sandbox /run/sandbox /opt/sandbox/scripts /root/.config/fcitx

COPY apps/runtime-common/requirements-cloak.txt /opt/sandbox/requirements-cloak.txt
# Install only the wrapper; the proprietary browser stays in a private volume.
RUN if [ "$(dpkg --print-architecture)" = "amd64" ]; then \
      python3 -m venv /opt/sandbox/cloak-venv && \
      /opt/sandbox/cloak-venv/bin/pip install --no-cache-dir --only-binary=:all: --require-hashes \
        -r /opt/sandbox/requirements-cloak.txt; \
    fi

COPY apps/runtime-common/*.py /opt/sandbox/cloak/
COPY apps/runtime-xpra/scripts/ /opt/sandbox/scripts/
COPY apps/runtime-xpra/openbox/ /opt/sandbox/openbox/
COPY apps/runtime-xpra/supervisor/supervisord.conf /etc/supervisor/conf.d/supervisord.conf
COPY apps/runtime-xpra/fcitx/profile /root/.config/fcitx/profile

RUN chmod +x /opt/sandbox/scripts/*.sh

RUN fc-cache -f

EXPOSE 9223 14500

LABEL io.verge.browser.engines="chromium fingerprint-chromium" \
      io.verge.browser.experimental-engines="cloakbrowser-linux-amd64" \
      io.verge.browser.launcher-version="1"

CMD ["/bin/bash", "/opt/sandbox/scripts/start_all.sh"]
