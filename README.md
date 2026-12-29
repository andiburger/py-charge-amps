# py-charge-amps

[![Build and Publish Docker Image](https://github.com/andiburger/py-charge-amps/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/andiburger/py-charge-amps/actions/workflows/docker-publish.yml)
[![Release](https://github.com/andiburger/py-charge-amps/actions/workflows/release.yml/badge.svg)](https://github.com/andiburger/py-charge-amps/actions/workflows/release.yml)

A modern Flask web application for querying, live wallbox monitoring & power curve graphing, exporting EV charging sessions from the **Charge Amps Cloud API** into formatted Excel (`.xlsx`), PDF (`.pdf`), and CSV (`.csv`) billing reports with historical electricity tariff support, and bridging Charge Amps stations to **Home Assistant** via MQTT Auto-Discovery.

## Features

- **User Management, Biometric Passkeys & Optional OIDC SSO:**
  - First-run administrator setup protects your charging data and settings out of the box
  - **1-Tap Biometric & Passkey Sign-In** via **Apple Face ID (iOS)**, **Touch ID (macOS)**, **Windows Hello**, passkey managers (**iCloud Keychain**, **KeePassium**, **1Password**, **Bitwarden**), or **Password** (PBKDF2-HMAC-SHA256 + brute-force rate limiting)
  - **Optional OpenID Connect (OIDC / SSO):** Connect **authentik**, **Keycloak**, **Authelia**, or **Pocket ID** (Authorization Code + PKCE `S256` + JWKS verification + group-to-admin mapping), toggleable on or off live in the Admin UI or via `OIDC_ENABLED`
  - Role-based access control: **`admin`** (full configuration & user management) and **`user`** (session preview, charts & Excel/PDF/CSV exports)
- **Multi-Language UI, Exports & MQTT Statuses (i18n):** Switch seamlessly between **Deutsch (`DE`)**, **English (`EN`)**, and **Svenska (`SV`)** at any time — translating the entire dashboard, settings, API validation messages, generated Excel/PDF/CSV reports, and all 12 Charge Amps OCPP 1.6 / CAPI Home Assistant MQTT connector statuses (preserving the original English value in the `raw_status` attribute).
- **Decoupled Configuration & Tariff History:**
  - Electricity pricing (`ct/kWh`) and API connection credentials (`Email`, `Password`, `API Key`, `Base URL`) are managed and saved completely independently of one another
  - **Historical Electricity Tariffs (`[PRICE_HISTORY]`):** Define effective-date tariffs (`YYYY-MM-DD → ct/kWh`) applied automatically per session across live preview, monthly charts, Excel (per row in column F), PDF (noting multi-tariff ranges), CSV exports, and Home Assistant MQTT cost sensors — with a toggle to override using a single flat rate
- **Interactive Charging Power Curves & 24/7 Telemetry:**
  - Click the **Live Wallbox Status Strip**, connector pills, or any session row's chart button to open an interactive SVG charging power curve (`kW` over time) with touch/pointer inspection
  - Supports optional per-phase **`L1–L3`** overlay, separates active charging duration from overnight parked idle time (`0 kW`), and persists multi-year telemetry curves in an embedded SQLite WAL database (`power_telemetry.db`, with automatic one-time migration from legacy `power_telemetry.json`)
- **Home Assistant MQTT Auto-Discovery:** Built-in, live-toggleable bridge exposing Charge Amps EAPI v5 sensors, interactive controls (Downlight, LED Ring, locks, modes, current limits, selectable **Remote Start RFID**, controllable **CAPI schedule switches**, remote start/stop, reboot), active/last RFID & last session sensors, per-RFID monthly aggregates, `expand=settings` API-call optimization, `ownerReadOnly` safety guard, low-latency command dispatch, and offline `session_kwh` spike protection (see details below).
- **Complete Charge Amps EAPI v5 Client & Opt-In Enterprise Organisations UI:** `chargeampsclient.py` and `chargeampsdata.py` cover the full Swagger EAPI v5 specification — including opt-in Enterprise (`/organisations/*`), Partner RFID (`/partners/{id}/rfids/*`), and user registration (`POST /auth/register`) methods. The web app also includes an **optional Organisations mode** (disabled by default via `ORG_ENABLED=false` with zero visual, functional, or API-call impact on private wallboxes): enable it under **⚙️ Connection & API → 🏢 Organisations** to unlock a **Scope** switcher on the dashboard (fleet-wide or per-station previews, charts, and Excel/PDF/CSV exports) plus an admin management panel (KPI summary, partner info, RFID tag create/revoke, organisation user creation, and station overview).
- **Hardened Security & Reliability:**
  - Fernet-encrypted credentials stored atomically with `0600` file permissions
  - Full TLS certificate verification (`ca-certificates`), SSRF-safe HTTPS Base URL validation, OIDC admin auto-link guard (when `admin_group` is configured), HTTP security headers (`CSP`, `X-Frame-Options`, `no-store`), CSRF same-origin checks, and spreadsheet formula-injection protection
- **Built-in Connection Test:** Verify your Charge Amps API credentials directly from the UI and inspect discovered charge points and connectors.
- **Modern Mobile-Ready Dashboard with Dark Mode:**
  - Smartphone-optimized responsive layout (mobile session cards, bottom-sheet settings modal, `44px` touch targets, iOS/Android safe-area & home-screen web-app support)
  - Automatic and toggleable **Dark / Light Mode**
  - **1-Click Date Range Presets** (*Current Month*, *Last Month*, *Last Quarter*, *This Year*)
  - **Live Wallbox Status Strip:** Compact real-time status bar displaying station online/offline state, connector status, active phases, and live charging power (`kW`)
  - Clickable **RFID Tag Chips** with customizable **RFID Aliases / Friendly Names** (e.g. `9C8BE8DF` → *Company Car*) plus ChargePoint and connector filtering
  - **Live Session Preview, Monthly Chart & KPIs** (*Session Count*, *Total kWh*, *Total Cost in €*) with segmented **Sessions / Monthly** view, proportional monthly energy bar chart, and instant client-side cost recalculation
- **Multiple Export Formats & iOS Email Sharing:**
  - **Excel (`.xlsx`):** Formatted spreadsheet with individual sessions, kWh consumption, unit price, and dynamic `SUM` formulas
  - **Printable PDF Statement (`.pdf`):** Multi-page A4 billing receipt for employer or tax reimbursement (zero external native dependencies)
  - **UTF-8 CSV (`.csv`):** Spreadsheet-ready export with UTF-8 BOM
  - **Direct iPhone / Mobile Email Attachment (Web Share API):** On iOS / mobile devices, tapping Excel or PDF opens the native share sheet to attach the report directly to an email (Mail, Outlook, Gmail) or save to Files, with compact `≤ 40`-character filenames
- **Production-Ready Container:**
  - Built-in `/healthz` endpoint and Docker `HEALTHCHECK`
  - Structured stdout logging (`LOG_LEVEL=INFO|DEBUG`) with automatic secret/token/email redaction and Hypercorn access logs
  - Optional HTTP Basic Auth UI protection via `APP_USERNAME` / `APP_PASSWORD`
  - Multi-arch images (`linux/amd64`, `linux/arm64`) published to GitHub Container Registry (`ghcr.io`)

---

## Quick Start with Docker Compose (Recommended)

1. Download `docker-compose.yml` (or clone this repository):

   ```yaml
   services:
     py-charge-amps:
       image: ghcr.io/andiburger/py-charge-amps:latest
       container_name: py-charge-amps
       ports:
         - "5000:5000"
       volumes:
         - ./config:/data  # persists cfg.ini, users.json, power_telemetry.db, and .env
       environment:
         - ENV_PATH=/data/.env
         - CFG_PATH=/data/cfg.ini
         - TZ=Europe/Berlin
         - LOG_LEVEL=INFO
         # Optional: set TRUST_PROXY=true behind an HTTPS reverse proxy / Cloudflare Tunnel
         # - TRUST_PROXY=true
         # Optional: OpenID Connect / SSO (e.g. authentik, Keycloak)
         # - OIDC_ENABLED=true
         # - OIDC_PROVIDER_NAME=authentik
         # - OIDC_ISSUER_URL=https://sso.example.com/application/o/charge-amps/
         # - OIDC_CLIENT_ID=your-client-id
         # - OIDC_CLIENT_SECRET=your-client-secret
         # - OIDC_ADMIN_GROUP=authentik Admins
         # Optional: Home Assistant MQTT Auto-Discovery
         # - MQTT_ENABLED=true
         # - MQTT_HOST=mosquitto
         # - MQTT_PORT=1883
         # - MQTT_USERNAME=mqtt-user
         # - MQTT_PASSWORD=your-mqtt-password
         # - MQTT_TLS=false
         # - MQTT_DISCOVERY_PREFIX=homeassistant
         # - MQTT_BASE_TOPIC=chargeamps
         # - MQTT_POLL_INTERVAL=30
         # - MQTT_CLIENT_ID=py-charge-amps
         # Optional: opt-in Enterprise Organisations mode (disabled by default; zero impact on private wallboxes)
         # - ORG_ENABLED=false
         # Optional: protect the web UI with HTTP Basic Auth
         # - APP_USERNAME=admin
         # - APP_PASSWORD=change-me
       restart: unless-stopped
   ```

2. Start the container:

   ```bash
   docker compose up -d
   ```

3. Open [http://localhost:5000](http://localhost:5000) in your browser.

Your encrypted configuration (`cfg.ini`), user/passkey store (`users.json`), recorded power curves (`power_telemetry.db` — SQLite WAL, auto-migrated from `power_telemetry.json`), and encryption key (`.env`) are persisted in `./config`.

### Run Directly with `docker run`

```bash
docker run -d \
  --name py-charge-amps \
  -p 5000:5000 \
  -v "$(pwd)/config:/data" \
  -e ENV_PATH=/data/.env \
  -e CFG_PATH=/data/cfg.ini \
  -e TZ=Europe/Berlin \
  ghcr.io/andiburger/py-charge-amps:latest
```

---

## Local Installation & Usage

### Requirements

- Python **3.10+** (tested on Python 3.13)

### Using the Startup Script (macOS / Linux)

```bash
git clone https://github.com/andiburger/py-charge-amps.git
cd py-charge-amps
./start_py_charge_amps.sh
```

The script automatically sets up a virtual environment if needed, creates the `./data` directory, and starts the web server at [http://127.0.0.1:5000](http://127.0.0.1:5000).

### Manual Setup

```bash
python3 -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

For production ASGI deployment, `hypercorn` is included:

```bash
hypercorn app:app --bind 0.0.0.0:5000
```

---

## How to Use

1. **Initial Admin, Passkey & Optional SSO Setup:** On first visit, create your administrator account at `/setup`. Click **👤 `<username>`** in the top bar → **➕ Add Passkey** to link macOS Touch ID (`localhost` or `https://`), iOS Face ID (`https://<hostname>`), or your passkey vault. Admins can manage standard `user` accounts in the **User Management** tab and configure/toggle **authentik / OIDC** in the **SSO (OIDC)** tab.
2. **Set Electricity Price & Tariff History:** Enter your default price in `ct/kWh` (e.g., `27.43` or `27,43`) directly on the main dashboard and click **Save as Default**. Admins can also add effective-date entries (`YYYY-MM-DD → ct/kWh`) under **Tarif-Historie / Tariff History** so exports spanning tariff changes calculate exact per-session costs automatically.
3. **Configure API, Home Assistant (MQTT) & Optional Organisations:** Click **⚙️ Connection & API** in the top bar. Use the **Charge Amps API** tab to enter your `Email`, `Password`, `API Key`, and `Base URL` (`https://eapi.charge.space`) and verify via **🔌 Test Connection**. Optionally switch to the **Home Assistant (MQTT)** tab to connect your MQTT broker, test connectivity, and enable Auto-Discovery, or to the **🏢 Organisations** tab to opt in to Enterprise fleet/organisation views and RFID/user management (left off for private wallboxes).
4. **Preview, Power Curves & Export:** Select a date range, optionally filter by station/connector or click an RFID chip, and click **🔍 Preview** (toggle between **Sessions** and **Monthly** chart view). Click the **Live Wallbox Status Strip**, connector pills, or any session row's chart button to inspect the interactive **Charging Power Curve** (`kW` / `L1–L3`), or export as **Excel (`.xlsx`)**, **PDF (`.pdf`)**, or **CSV (`.csv`)**.

---

## Home Assistant MQTT Auto-Discovery

`py-charge-amps` includes an optional, live-toggleable **Home Assistant MQTT Auto-Discovery** bridge (`utils/mqtt_ha.py`) covering Charge Amps EAPI v5:

- **Sensors & Binary Sensors (with accurate units & `device_class`/`state_class`):** Station connectivity, status (`Online`/`Offline`), load balancing flag, total & per-connector power (`kW`), session energy (`kWh`, `total_increasing`), session cost (`EUR`), electricity price (`EUR/kWh`), installation current (`A`), active phases, per-phase `L1–L3` current (`A`), voltage (`V`), and power (`kW`), localized connector status (`DE`/`EN`/`SV` with original English value in the `raw_status` attribute, synced immediately on language changes), session type/ID/start timestamp, schedule count, override status, firmware version, `OCPP Version`, `Owner Read Only`, and conditional `Connector User ID` (when assigned).
- **Active RFID, Last Session & Per-RFID Monthly Sensors (`v1.10.0`):**
  - Per connector: `Active RFID` (alias or tag), `Last Session RFID`, `Last Session Energy` (`kWh`), `Last Session Cost` (`EUR`, using tariff history), `Last Session Duration` (`min`), and `Last Session End` (`timestamp`)
  - Per RFID tag / alias (monthly totals): `RFID <Alias> Month Energy` (`kWh`, `total_increasing`), `RFID <Alias> Month Cost` (`EUR`, `monetary` / `total`), and `RFID <Alias> Month Sessions`
  - Smart session caching fetches `chargingsessions` on startup, on session/alias changes, or every 5 minutes (without double-counting ongoing sessions)
- **Interactive Controls:** Downlight (`light` On/Off), LED Ring (`light` On/Off + 3-step brightness), LED Ring Level (`select`: `Off`/`Low`/`Medium`/`High`), station & connector max current (`number`: `A`), connector mode (`select`: `Off`/`On`/`Schedule`), connector power switch (`switch`), **RFID Lock** (`switch`), **Cable Lock** (`switch`), **Remote Start RFID** (`select`: `None` + configured RFID aliases/tags, with automatic `Hex`/`Dec` byte-length calculation and direct MQTT payload override), **CAPI Schedule Switches** (`switch` per schedule with `start_time`, `end_time`, `days`, `time_zone`, and `connectors` attributes), and **Remote Start** / **Remote Stop** / **Override Schedule** / **Reboot** (`button`). Stations with `ownerReadOnly=true` automatically omit and block writable controls (zero impact on private wallboxes).
- **Low-Latency & Energy-Dashboard-Safe Architecture:**
  - Runs a continuous `asyncio` worker loop with a persistent authenticated Charge Amps API session (transparent 1× retry on HTTP `401`, explicit `aiohttp` response release), cached station/connector settings, and **immediate retained MQTT state updates** right after `PUT` succeeds — control commands execute instantly regardless of `poll_interval`
  - **Offline / Reboot Spike Guard:** Preserves the last known `session_kwh` across transient Cloud failures, station `Offline` reports with empty `connectorStatuses`, `null` energy values, or idle `0.0` glitches, resetting only on a genuine new session (preventing false double-counts in Home Assistant `total_increasing` Energy Dashboard statistics)
  - **Reduced Cloud API Traffic (`expand=settings`):** Fetches `installationCurrent` via `/settings` on the first poll, then switches to a single `GET /api/v5/chargepoints/{id}?expand=settings` call per poll instead of separate station/connector `/settings` requests (with automatic fallback to `/settings` on errors)
  - **Instant Price Sync for HA Energy Dashboard:** Saving a default electricity price or tariff-history entry publishes the updated `sensor.<station>_electricity_price` (`EUR/kWh`) plus recalculated session/monthly cost sensors immediately via retained MQTT (zero Cloud API wait) — link that entity directly in the Home Assistant Energy Dashboard as the current price entity
  - **Deduplicated Cloud Polling:** The background power telemetry sampler automatically pauses its own API requests while the MQTT bridge is connected and actively syncing
- **Configuration:** Enable and configure directly in **⚙️ Connection & API → 🏠 Home Assistant (MQTT)** (password stored Fernet-encrypted in `cfg.ini`) or via environment variables (`MQTT_ENABLED`, `MQTT_HOST`, `MQTT_PORT`, `MQTT_USERNAME`, `MQTT_PASSWORD`, `MQTT_TLS`, `MQTT_DISCOVERY_PREFIX`, `MQTT_BASE_TOPIC`, `MQTT_POLL_INTERVAL`, `MQTT_CLIENT_ID`). Setting `MQTT_ENABLED=false` disables MQTT regardless of UI settings.

---

## HTTPS for iOS Face ID over Wi-Fi / LAN

WebAuthn Passkeys (Face ID / Touch ID) work immediately on `http://localhost:5000` on macOS, and require **HTTPS on a hostname/domain** (`https://<hostname>`, not plain HTTP or raw IP addresses) when accessed remotely (e.g., from an iPhone over Wi-Fi):

- **Behind a Reverse Proxy / Tunnel (Cloudflare Tunnel `cloudflared`, Caddy, Nginx, Traefik, Synology, Tailscale):** Set `TRUST_PROXY=true` in `docker-compose.yml` so Flask recognizes `X-Forwarded-Proto: https`.
- **Direct Container / Local HTTPS (e.g., via [`mkcert`](https://github.com/FiloSottile/mkcert)):** Place `tls.crt` and `tls.key` into `./config` (or `./data` locally) and set `TLS_CERT_FILE=/data/tls.crt` and `TLS_KEY_FILE=/data/tls.key`.

---

## Logging & Troubleshooting

Logs are written to `stdout` (including Hypercorn access logs inside Docker) so `docker logs py-charge-amps` shows startup info, upstream API status codes, session counts, and export timings out of the box.

- Set `LOG_LEVEL=DEBUG` (default: `INFO`) for verbose troubleshooting (session opening, token refresh flow, Basic Auth challenges).
- Passwords, API keys, JWTs, `Bearer` headers, and email addresses are automatically redacted (`***`) before any log line or exception traceback is emitted.

---

## Testing & Releases

Run the unit and endpoint test suite:

```bash
python -m unittest test.py -v
```

New releases (creating a Git tag, GitHub Release notes, and versioned multi-arch Docker images at `ghcr.io/andiburger/py-charge-amps:<version>`) can be triggered via **Actions → Release → Run workflow** on GitHub or by pushing a semantic version tag (`git tag v1.0.1 && git push origin v1.0.1`).

## License

MIT License. See [LICENSE](LICENSE) for details.
