# py-charge-amps

[![Build and Publish Docker Image](https://github.com/andiburger/py-charge-amps/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/andiburger/py-charge-amps/actions/workflows/docker-publish.yml)
[![Release](https://github.com/andiburger/py-charge-amps/actions/workflows/release.yml/badge.svg)](https://github.com/andiburger/py-charge-amps/actions/workflows/release.yml)

A modern Flask web application for querying, previewing, and exporting EV charging sessions from the **Charge Amps Cloud API** into formatted Excel (`.xlsx`) billing reports.

## Features

- **User Management, Biometric Passkeys & Optional OIDC SSO:**
  - First-run administrator setup protects your charging data and settings out of the box
  - **1-Tap Biometric & Passkey Sign-In** via **Apple Face ID (iOS)**, **Touch ID (macOS)**, **Windows Hello**, passkey managers (**iCloud Keychain**, **KeePassium**, **1Password**, **Bitwarden**), or **Password** (PBKDF2-HMAC-SHA256 + brute-force rate limiting)
  - **Optional OpenID Connect (OIDC / SSO):** Connect **authentik**, **Keycloak**, **Authelia**, or **Pocket ID** (Authorization Code + PKCE `S256` + JWKS verification + group-to-admin mapping), toggleable on or off live in the Admin UI or via `OIDC_ENABLED`
  - Role-based access control: **`admin`** (full configuration & user management) and **`user`** (session preview, charts & Excel/PDF/CSV exports)
- **Multi-Language UI & Exports (i18n):** Switch seamlessly between **Deutsch (`DE`)**, **English (`EN`)**, and **Svenska (`SV`)** at any time — translating the entire dashboard, settings, API validation messages, and generated Excel workbooks.
- **Decoupled Configuration:** Electricity pricing (`ct/kWh`) and API connection credentials (`Email`, `Password`, `API Key`, `Base URL`) are managed and saved completely independently of one another.
- **Hardened Security & Reliability:**
  - Fernet-encrypted credentials stored atomically with `0600` file permissions
  - Full TLS certificate verification (`ca-certificates`), SSRF-safe HTTPS Base URL validation, HTTP security headers (`CSP`, `X-Frame-Options`, `no-store`), and spreadsheet formula-injection protection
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
         - ./config:/data  # persists cfg.ini and .env
       environment:
         - ENV_PATH=/data/.env
         - CFG_PATH=/data/cfg.ini
         - TZ=Europe/Berlin
         - LOG_LEVEL=INFO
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

Your encrypted configuration (`cfg.ini`) and encryption key (`.env`) are persisted in `./config`.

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

1. **Initial Admin & Passkey Setup:** On first visit, create your administrator account at `/setup`. Click **👤 `<username>`** in the top bar → **➕ Add Passkey** to link macOS Touch ID (`localhost` or `https://`), iOS Face ID (`https://<hostname>`), or your passkey vault. You can also add standard `user` accounts in the **User Management** tab.
2. **Set Electricity Price:** Enter your price in `ct/kWh` (e.g., `27.43` or `27,43`) directly on the main dashboard. Click **Save as Default** to persist it independently of your API credentials, or type a one-off price for a single export.
3. **Configure API Connection:** Click **⚙️ Connection & API** in the top bar, enter your Charge Amps `Email`, `Password`, `API Key`, and `Base URL` (`https://eapi.charge.space`), optionally click **🔌 Test Connection**, and save.
4. **Preview & Export:** Select a date range, optionally filter by station/connector or click an RFID chip, and click **🔍 Preview** (toggle between **Sessions** and **Monthly** chart view) or export as **Excel (`.xlsx`)**, **PDF (`.pdf`)**, or **CSV (`.csv`)**.

---

## Home Assistant MQTT Auto-Discovery

`py-charge-amps` includes an optional, live-toggleable **Home Assistant MQTT Auto-Discovery** bridge (`utils/mqtt_ha.py`) covering Charge Amps EAPI v5:

- **Sensors & Binary Sensors (with accurate units & `device_class`/`state_class`):** Station connectivity, status (`Online`/`Offline`), load balancing flag, total & per-connector power (`kW`), session energy (`kWh`, `total_increasing`), session cost (`EUR`), electricity price (`EUR/kWh`), installation current (`A`), active phases, per-phase `L1–L3` current (`A`), voltage (`V`), and power (`kW`), session type/ID/start timestamp, schedule count, override status, and firmware version.
- **Interactive Controls:** Downlight (`light` On/Off), LED Ring (`light` On/Off + 3-step brightness), LED Ring Level (`select`: `Off`/`Low`/`Medium`/`High`), station & connector max current (`number`: `A`), connector mode (`select`: `Off`/`On`/`Schedule`), connector power switch (`switch`), **RFID Lock** (`switch`), **Cable Lock** (`switch`), **Remote Start** / **Remote Stop** / **Override Schedule** / **Reboot** (`button`).
- **Configuration:** Enable and configure directly in **⚙️ Connection & API → 🏠 Home Assistant (MQTT)** (password stored Fernet-encrypted in `cfg.ini`) or via environment variables (`MQTT_ENABLED`, `MQTT_HOST`, `MQTT_PORT`, `MQTT_USERNAME`, `MQTT_PASSWORD`, `MQTT_TLS`, `MQTT_DISCOVERY_PREFIX`, `MQTT_BASE_TOPIC`, `MQTT_POLL_INTERVAL`). Setting `MQTT_ENABLED=false` disables MQTT regardless of UI settings.

---

## HTTPS for iOS Face ID over Wi-Fi / LAN

WebAuthn Passkeys (Face ID / Touch ID) work immediately on `http://localhost:5000` on macOS, and require **HTTPS on a hostname/domain** (`https://<hostname>`, not plain HTTP or raw IP addresses) when accessed remotely (e.g., from an iPhone over Wi-Fi):

- **Behind a Reverse Proxy (Caddy / Nginx / Synology / Tailscale):** Set `TRUST_PROXY=true` in `docker-compose.yml` so Flask recognizes `X-Forwarded-Proto: https`.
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
