# Environment Variables

This reference groups environment variables by the process that reads them:

- API server settings read from `.env` or the process environment
- host variables required by Docker Compose
- runtime container variables
- SDK / CLI variables commonly used after deployment

[`apps/api-server/app/config.py`](../apps/api-server/app/config.py) uses `pydantic-settings`.
The API reads `.env` from its working directory. Server settings use the `VERGE_` prefix.
The supplied Compose service uses the repository root as its working directory.

## 1. API Server

Set these variables in the API process environment or its working directory's `.env` file.
For the supplied Compose service, that file is at the repository root.

| Variable                               | Default                                    | Required        | Description                                                                                                                                    |
| -------------------------------------- | ------------------------------------------ | --------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| `VERGE_APP_NAME`                       | `verge-browser`                            | No              | Service name.                                                                                                                                  |
| `VERGE_ENV`                            | `development`                              | No              | Runtime environment. Outside `development`, secret strength validation is enforced.                                                            |
| `VERGE_HOST`                           | `0.0.0.0`                                  | No              | Bind host for the API server.                                                                                                                  |
| `VERGE_PORT`                           | `8000`                                     | No              | Bind port for the API server.                                                                                                                  |
| `VERGE_LOG_LEVEL`                      | `info`                                     | No              | Log level.                                                                                                                                     |
| `VERGE_SANDBOX_BASE_DIR`               | `.local/sandboxes`                         | Recommended     | Root directory for sandbox metadata and workspace state. In Docker deployments this should usually be set explicitly to the mounted host path. |
| `VERGE_ADMIN_STATIC_DIR`               | `apps/api-server/app/static/admin`         | No              | Admin web static assets directory. Usually only overridden in development or tests.                                                            |
| `VERGE_WORKSPACE_SUBDIR`               | `workspace`                                | No              | Workspace directory name inside a sandbox.                                                                                                     |
| `VERGE_DOWNLOADS_SUBDIR`               | `downloads`                                | No              | Downloads directory name.                                                                                                                      |
| `VERGE_UPLOADS_SUBDIR`                 | `uploads`                                  | No              | Uploads directory name.                                                                                                                        |
| `VERGE_BROWSER_PROFILE_SUBDIR`         | `browser-profile`                          | No              | Browser profile directory name.                                                                                                                |
| `VERGE_SANDBOX_DEFAULT_KIND`           | `xvfb_vnc`                                 | No              | Default runtime kind when creating a sandbox.                                                                                                  |
| `VERGE_SANDBOX_RUNTIME_IMAGE`          | `verge-browser-runtime-xvfb:latest`        | No              | Generic runtime image setting. Current code paths prefer the kind-specific image settings below.                                               |
| `VERGE_SANDBOX_RUNTIME_IMAGE_XVFB_VNC` | `verge-browser-runtime-xvfb:latest`        | No              | Runtime image for `xvfb_vnc`.                                                                                                                  |
| `VERGE_SANDBOX_RUNTIME_IMAGE_XPRA`     | `verge-browser-runtime-xpra:latest`        | No              | Runtime image for `xpra`.                                                                                                                      |
| `VERGE_SANDBOX_RUNTIME_NETWORK`        | `bridge`                                   | No              | Docker network used by runtime containers. Compose overrides this to its project network so the API can reach them.                              |
| `VERGE_SANDBOX_RUNTIME_MODE`           | `docker`                                   | No              | Runtime launch mode. The current implementation uses Docker.                                                                                   |
| `VERGE_SANDBOX_DEFAULT_URL`            | `https://github.com/zzzgydi/verge-browser` | No              | Default URL opened by the browser.                                                                                                             |
| `VERGE_SANDBOX_DEFAULT_WIDTH`          | `1440`                                     | No              | Default browser window width.                                                                                                                  |
| `VERGE_SANDBOX_DEFAULT_HEIGHT`         | `900`                                      | No              | Default browser window height.                                                                                                                 |
| `VERGE_SANDBOX_SESSION_PORT`           | `6080`                                     | No              | Generic default session port. Current code paths use the kind-specific values below.                                                           |
| `VERGE_SANDBOX_SESSION_PORT_XVFB_VNC`  | `6080`                                     | No              | Session port for `xvfb_vnc`.                                                                                                                   |
| `VERGE_SANDBOX_SESSION_PORT_XPRA`      | `14500`                                    | No              | Session port for `xpra`.                                                                                                                       |
| `VERGE_SANDBOX_DISPLAY`                | `:99`                                      | No              | Generic default display. Current code paths use the kind-specific values below.                                                                |
| `VERGE_SANDBOX_DISPLAY_XVFB_VNC`       | `:99`                                      | No              | Display for `xvfb_vnc`.                                                                                                                        |
| `VERGE_SANDBOX_DISPLAY_XPRA`           | `:100`                                     | No              | Display for `xpra`.                                                                                                                            |
| `VERGE_SANDBOX_DEFAULT_SESSION_PATH`   | `/`                                        | No              | Default session URL path.                                                                                                                      |
| `VERGE_ADMIN_AUTH_TOKEN`               | `dev-admin-token`                          | Production: Yes | Admin bearer token. Outside development it must be non-default and at least 16 characters long.                                                |
| `VERGE_TICKET_SECRET`                  | `ticket-secret`                            | Production: Yes | Session ticket secret. Outside development it must be non-default and at least 32 characters long.                                             |
| `VERGE_TICKET_TTL_SEC`                 | `60`                                       | No              | Default ticket lifetime in seconds.                                                                                                            |
| `VERGE_FILE_UPLOAD_LIMIT_BYTES`        | `104857600`                                | No              | File upload size limit.                                                                                                                        |
| `VERGE_SANDBOX_START_TIMEOUT_SEC`      | `60`                                       | No              | Sandbox startup timeout in seconds.                                                                                                            |

### Recommended minimal `.env`

Use default secrets only for local development. For a deployment, configure the following settings with your own path and random secrets.
Do not commit `.env` or real secrets.

```dotenv
VERGE_ENV=production
VERGE_SANDBOX_BASE_DIR=/absolute/path/to/verge-browser/.local/sandboxes
VERGE_ADMIN_AUTH_TOKEN=replace-with-a-long-random-token
VERGE_TICKET_SECRET=replace-with-an-even-longer-random-secret
```

## 2. Docker Compose / Host Environment

These variables are not API server settings, but the current deployment assets depend on them.

| Variable       | Default | Required | Description                                                                                                                                                                                                                                    |
| -------------- | ------- | -------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `PROJECT_ROOT` | None    | Yes      | Used by [`deployments/docker-compose.yml`](../deployments/docker-compose.yml) for `working_dir`, source mounts, and `VERGE_SANDBOX_BASE_DIR`. It must be the absolute repository path on the host. |

The current Compose setup effectively injects this value into the API container:

```dotenv
VERGE_SANDBOX_BASE_DIR=${PROJECT_ROOT}/.local/sandboxes
```

## 3. Runtime Container Environment

Runtime images define some variables. The API supplies others when it creates a runtime container.
Normally, you do not set these variables on the host.
Use this reference when customizing an image or diagnosing a runtime failure.

### 3.1 Variables injected by the API server

| Variable                | Runtime    | Source     | Description                                                 |
| ----------------------- | ---------- | ---------- | ----------------------------------------------------------- |
| `SANDBOX_ID`            | All        | API server | Sandbox identifier.                                         |
| `DISPLAY`               | All        | API server | Runtime display.                                            |
| `BROWSER_WINDOW_WIDTH`  | All        | API server | Browser window width.                                       |
| `BROWSER_WINDOW_HEIGHT` | All        | API server | Browser window height.                                      |
| `DEFAULT_URL`           | All        | API server | Initial browser URL.                                        |
| `TZ`                    | All        | API server | IANA timezone (injected when `timezone` is set on the sandbox). |
| `BROWSER_LOCALE`        | All        | API server | BCP-47 browser locale passed to Chromium `--lang` (injected when `locale` is set on the sandbox; defaults to `zh-CN`). |
| `LANG` / `LC_ALL`       | All        | API server | POSIX UTF-8 locale derived from `locale` (injected when `locale` is set on the sandbox). |
| `HTTP_PROXY`            | All        | API server | HTTP proxy URL (injected when `http_proxy` is set on the sandbox). Both upper and lower-case variants are injected. |
| `HTTPS_PROXY`           | All        | API server | HTTPS proxy URL (injected when `https_proxy` is set on the sandbox). Both upper and lower-case variants are injected. |
| `NO_PROXY`              | All        | API server | Comma-separated proxy bypass list. Injected when `no_proxy` is set, or automatically defaults to `localhost,127.0.0.1` when any proxy is active. Both upper and lower-case variants are injected. |
| `XPRA_DISPLAY`          | `xpra`     | API server | Xpra display.                                               |
| `XPRA_PORT`             | `xpra`     | API server | Xpra HTML5 service port.                                    |
| `XVFB_WHD`              | `xvfb_vnc` | API server | Xvfb screen geometry and depth, for example `1440x900x24`.  |
| `WEBSOCKET_PROXY_PORT`  | `xvfb_vnc` | API server | noVNC / websockify exposed port.                            |

### 3.2 Defaults baked into runtime images

| Variable                        | `xvfb_vnc` default            | `xpra` default                | Description                                                 |
| ------------------------------- | ----------------------------- | ----------------------------- | ----------------------------------------------------------- |
| `BROWSER_REMOTE_DEBUGGING_PORT` | `9222`                        | `9222`                        | Internal Chromium CDP port.                                 |
| `EXPOSED_CDP_PORT`              | `9223`                        | `9223`                        | Exposed CDP relay port.                                     |
| `BROWSER_DOWNLOAD_DIR`          | `/workspace/downloads`        | `/workspace/downloads`        | Browser downloads directory.                                |
| `BROWSER_USER_DATA_DIR`         | `/workspace/browser-profile`  | `/workspace/browser-profile`  | Browser profile directory.                                  |
| `DEFAULT_URL`                   | `about:blank`                 | `about:blank`                 | Fallback initial URL when not overridden by the API server. |
| `VNC_SERVER_PORT`               | `5900`                        | N/A                           | x11vnc listen port.                                         |
| `WEBSOCKET_PROXY_PORT`          | `6080`                        | N/A                           | noVNC / websockify port.                                    |
| `NOVNC_WEB_ROOT`                | `/usr/share/novnc`            | N/A                           | noVNC static assets path.                                   |
| `XVFB_WHD`                      | `1440x900x24`                 | N/A                           | Xvfb screen geometry and depth.                             |
| `XPRA_BIND_HOST`                | N/A                           | `0.0.0.0`                     | Xpra bind address.                                          |
| `XPRA_PORT`                     | N/A                           | `14500`                       | Xpra HTML5 port.                                            |
| `XPRA_HTML5`                    | N/A                           | `on`                          | Enables the Xpra HTML5 client.                              |
| `XPRA_RUNTIME_DIR`              | N/A                           | `/run/user/0/xpra`            | Xpra runtime directory.                                     |
| `OPENBOX_CONFIG`                | `/opt/sandbox/openbox/rc.xml` | N/A                           | Openbox config path for `xvfb_vnc`.                         |
| `OPENBOX_RC`                    | N/A                           | `/opt/sandbox/openbox/rc.xml` | Openbox config path for `xpra`.                             |
| `XMODIFIERS`                    | `@im=fcitx`                   | `@im=fcitx`                   | Input method environment.                                   |
| `GTK_IM_MODULE`                 | `fcitx`                       | `fcitx`                       | GTK input method module.                                    |
| `QT_IM_MODULE`                  | `fcitx`                       | `fcitx`                       | Qt input method module.                                     |
| `LC_ALL`                        | `zh_CN.UTF-8`                 | `zh_CN.UTF-8`                 | Container locale.                                           |
| `LANG`                          | `zh_CN.UTF-8`                 | `zh_CN.UTF-8`                 | Container locale.                                           |

## 4. SDK / CLI Variables

SDKs, CLIs, and test scripts read these variables. They do not configure the API server.

| Variable              | Default                 | Description                                        |
| --------------------- | ----------------------- | -------------------------------------------------- |
| `VERGE_BROWSER_URL`   | `http://127.0.0.1:8000` | Default API base URL for the Python and Node SDKs. |
| `VERGE_BROWSER_TOKEN` | None                    | Default bearer token for the Python and Node SDKs. |

## 5. Usage Notes

### Optional CloakBrowser engine

Chromium does not require these settings. The [Cloak Compose overlay](guides/cloak.md) mounts the key and private binary volume into the API container.

| Variable | Default | Description |
| --- | --- | --- |
| `VERGE_CLOAK_ENABLED` | `false` | Enable the optional engine in the normal API and admin console. |
| `VERGE_CLOAK_LICENSE_FILE` | unset | Absolute Docker-host key path, mounted read-only at the same path inside the API. |
| `VERGE_CLOAK_BINARY_DIR` | `/opt/verge/cloak` | API-side read-only mount of the installed binary volume. |
| `VERGE_CLOAK_BINARY_VOLUME` | `verge-browser-cloak-binaries` | Docker volume shared by installer, API and Cloak sandboxes. |
| `VERGE_CLOAK_RUNTIME_IMAGE` | `verge-browser-runtime-xvfb:latest` | Linux amd64 Xvfb runtime and installer image with Cloak launcher, but no bundled proprietary binary. |
| `VERGE_CLOAK_RUNTIME_IMAGE_XPRA` | `verge-browser-runtime-xpra:latest` | Linux amd64 Xpra runtime with Cloak launcher. Rebuild on upgrade; real Xpra acceptance is still required. |
| `VERGE_CLOAK_LOCALE` | `zh-CN` | Initial locale, stored per profile. |
| `VERGE_CLOAK_TIMEZONE` | `UTC` | Initial IANA timezone, stored per profile. |

- For production, at minimum set `VERGE_ENV`, `VERGE_SANDBOX_BASE_DIR`, `VERGE_ADMIN_AUTH_TOKEN`, and `VERGE_TICKET_SECRET`.
- When using [`deployments/docker-compose.yml`](../deployments/docker-compose.yml), export `PROJECT_ROOT` before starting Compose.
- If the API runs in a container, use the same absolute `VERGE_SANDBOX_BASE_DIR` path on the host and inside the API container. Mismatched paths cause runtime workspace mounts to fail.
- When debugging session or CDP issues, start by checking `DISPLAY`, `XPRA_PORT`, `WEBSOCKET_PROXY_PORT`, and `EXPOSED_CDP_PORT`.

## Optional Camoufox

- `VERGE_CAMOUFOX_ENABLED`: defaults to `false`.
- `VERGE_CAMOUFOX_BINARY_DIR`: absolute Docker-host path of a separately obtained complete Linux browser build; must also be visible at that path to the API.
- `VERGE_CAMOUFOX_RUNTIME_IMAGE`: defaults to `verge-browser-runtime-camoufox:local`.

See [Camoufox setup and license boundary](guides/camoufox.md). It does not change the default Chromium engine.

## Optional Fingerprint-Chromium

`fingerprint-chromium` uses the standard lightweight `xvfb_vnc` / `xpra` runtime images and mounts a separately downloaded Linux `x86_64` (amd64) build from the host. No license key is required.

| Variable | Default | Description |
| --- | --- | --- |
| `VERGE_FINGERPRINT_CHROMIUM_ENABLED` | `false` | Enable the optional `fingerprint-chromium` engine in the API and admin console. |
| `VERGE_FINGERPRINT_CHROMIUM_BINARY_DIR` | unset | Absolute Docker-host directory containing the extracted Linux `x86_64` `fingerprint-chromium` build; mounted read-only at `/opt/verge/fingerprint-chromium`. |
| `VERGE_FINGERPRINT_CHROMIUM_BINARY` | `chrome` | Relative path to the executable inside `VERGE_FINGERPRINT_CHROMIUM_BINARY_DIR`. |

See [Fingerprint-Chromium setup](guides/fingerprint-chromium.md).
