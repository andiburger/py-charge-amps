# py-charge-amps

[![Build and Publish Docker Image](https://github.com/andiburger/py-charge-amps/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/andiburger/py-charge-amps/actions/workflows/docker-publish.yml)
[![Release](https://github.com/andiburger/py-charge-amps/actions/workflows/release.yml/badge.svg)](https://github.com/andiburger/py-charge-amps/actions/workflows/release.yml)

Eine moderne Flask-Webanwendung zum Abrufen, Auswerten und Exportieren von Ladevorgängen aus der **Charge Amps Cloud API** als fertig formatierte Excel-Abrechnung (`.xlsx`).

## Features

- **Entkoppelte Konfiguration:** Strompreis (`ct/kWh`) und API-/Verbindungsdaten (`E-Mail`, `Passwort`, `API-Key`, `Base URL`) sind vollständig unabhängig voneinander konfigurier- und speicherbar.
- **Verschlüsselte Zugangsdaten:** E-Mail, Passwort und API-Key werden mit Fernet (`cryptography`) verschlüsselt in `cfg.ini` abgelegt; bestehende Secrets bleiben bei Teil-Updates erhalten.
- **Integrierter Verbindungstest:** Live-Prüfung der Charge Amps API-Verbindung inklusive Anzeige gefundener Ladestationen und Anschlüsse.
- **Effizientes Dashboard mit Dark Mode:**
  - Automatischer & umschaltbarer **Dark / Light Mode**
  - **1-Klick-Zeiträume** (*Aktueller Monat*, *Letzter Monat*, *Letztes Quartal*, *Dieses Jahr*)
  - Direkt anklickbare **RFID-Tag-Chips** sowie Filterung nach Ladestation & Anschluss
  - **Live-Vorschautabelle & KPIs** (*Anzahl*, *Gesamt-kWh*, *Gesamtkosten in €*) mit Echtzeit-Neuberechnung bei Preisänderungen
- **Excel-Export (`.xlsx`):** Formatierte Abrechnungstabelle mit Einzelvorgängen, Verbräuchen und Summenformeln.
- **Multi-Arch Docker Image:** Fertige Images für `linux/amd64` und `linux/arm64` (z. B. Raspberry Pi, NAS, Linux-Server) über GitHub Container Registry (`ghcr.io`).

---

## Schnellstart mit Docker Compose (Empfohlen)

1. `docker-compose.yml` herunterladen (oder Repository klonen):

   ```yaml
   services:
     py-charge-amps:
       image: ghcr.io/andiburger/py-charge-amps:latest
       container_name: py-charge-amps
       ports:
         - "5000:5000"
       volumes:
         - ./config:/data  # persistiert cfg.ini und .env
       environment:
         - ENV_PATH=/data/.env
         - CFG_PATH=/data/cfg.ini
         - TZ=Europe/Berlin
       restart: unless-stopped
   ```

2. Container starten:

   ```bash
   docker compose up -d
   ```

3. Im Browser öffnen: [http://localhost:5000](http://localhost:5000)

Die verschlüsselte Konfiguration (`cfg.ini`) sowie der Schlüssel (`.env`) werden persistent im lokalen Ordner `./config` gespeichert.

### Direkt mit `docker run` starten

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

## Lokale Installation & Ausführung

### Voraussetzungen

- Python **3.10+** (getestet mit Python 3.13)

### Start per Start-Skript (macOS / Linux)

```bash
git clone https://github.com/andiburger/py-charge-amps.git
cd py-charge-amps
./start_py_charge_amps.sh
```

Das Skript richtet bei Bedarf automatisch eine virtuelle Umgebung ein, legt das `./data`-Verzeichnis an und startet den Server unter [http://127.0.0.1:5000](http://127.0.0.1:5000).

### Manueller Start

```bash
python3 -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

Für den produktiven ASGI-Betrieb wird `hypercorn` mitgeliefert:

```bash
hypercorn app:app --bind 0.0.0.0:5000
```

---

## Bedienung

1. **Strompreis festlegen:** Direkt auf der Hauptseite im Feld **Strompreis (Tarif)** den Preis in `ct/kWh` (z. B. `27,43`) eintragen. Über **Als Standard speichern** wird er unabhängig von den API-Daten dauerhaft hinterlegt; für einzelne Exporte kann jederzeit ein abweichender Wert eingetragen werden.
2. **API-Verbindung einrichten:** Oben rechts auf **⚙️ Verbindung & API** klicken, Charge Amps `E-Mail`, `Passwort`, `API-Key` sowie `Base URL` (`https://eapi.charge.space`) eintragen, optional per **🔌 Verbindung testen** prüfen und speichern.
3. **Auswerten & Exportieren:** Zeitraum wählen, optional Station/Anschluss oder einen RFID-Chip anklicken und entweder per **🔍 Vorschau** im Browser prüfen oder direkt über **📥 Excel (.xlsx)** exportieren.

---

## Tests & Releases

Unit- und Endpunkt-Tests ausführen:

```bash
python -m unittest test.py -v
```

Neue Releases (inklusive Git-Tag, GitHub Release Notes und versioniertem Multi-Arch-Docker-Image auf `ghcr.io/andiburger/py-charge-amps:<version>`) können direkt in GitHub unter **Actions → Release → Run workflow** oder per Tag-Push (`git tag v1.0.0 && git push origin v1.0.0`) ausgelöst werden.

## Lizenz

MIT License – siehe [LICENSE](LICENSE).
