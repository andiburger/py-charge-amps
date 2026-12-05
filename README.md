# py-charge-amps

[![Build and Publish Docker Image](https://github.com/andiburger/py-charge-amps/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/andiburger/py-charge-amps/actions/workflows/docker-publish.yml)
[![Release](https://github.com/andiburger/py-charge-amps/actions/workflows/release.yml/badge.svg)](https://github.com/andiburger/py-charge-amps/actions/workflows/release.yml)

A modern Flask web application for querying, previewing, and exporting EV charging sessions from the **Charge Amps Cloud API** into formatted Excel (`.xlsx`) billing reports.

## Features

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
- **Multiple Export Formats:**
  - **Excel (`.xlsx`):** Formatted spreadsheet with individual sessions, kWh consumption, unit price, and dynamic `SUM` formulas
  - **Printable PDF Statement (`.pdf`):** Multi-page A4 billing receipt for employer or tax reimbursement (zero external native dependencies)
  - **UTF-8 CSV (`.csv`):** Spreadsheet-ready export with UTF-8 BOM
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

1. **Set Electricity Price:** Enter your price in `ct/kWh` (e.g., `27.43` or `27,43`) directly on the main dashboard. Click **Save as Default** to persist it independently of your API credentials, or type a one-off price for a single export.
2. **Configure API Connection:** Click **⚙️ Connection & API** in the top bar, enter your Charge Amps `Email`, `Password`, `API Key`, and `Base URL` (`https://eapi.charge.space`), optionally click **🔌 Test Connection**, and save.
3. **Preview & Export:** Select a date range, optionally filter by station/connector or click an RFID chip, and click **🔍 Preview** to inspect sessions live or **📥 Excel (.xlsx)** to download the spreadsheet.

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
