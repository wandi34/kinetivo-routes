# Kinetivo Strecken-Server

Eigener Server für fertige Incyclist-Videostrecken. Er speichert pro Strecke die
Incyclist-XML, die GPX-Datei, das Originalvideo und eine **auf dem Server
erzeugte Ogg-Theora-Fassung** (Godot spielt nur Theora). Dazu kommen ein
Vorschaubild und ein Höhenprofil. Die Kinetivo-App lädt veröffentlichte Strecken
über eine versionierte JSON-API herunter und muss selbst nichts mehr
transkodieren.

- **Admin-Oberfläche** (deutsch) unter `/admin`: Strecken hochladen (einzelne
  Dateien oder ZIP des Incyclist-Ordners), Metadaten bearbeiten,
  veröffentlichen, löschen, Transkodierung beobachten und neu starten,
  Geräte-Tokens verwalten, Zwei-Faktor-Anmeldung.
- **Download-API** unter `/api/v1/…` mit Token pro Gerät, SHA-256-Prüfsummen und
  HTTP-Range zum Fortsetzen großer Downloads. Beschreibung in
  [`docs/API.md`](docs/API.md), maschinenlesbar in
  [`docs/openapi.json`](docs/openapi.json).

## Aufbau und Technik

| Teil | Wahl | Warum |
|---|---|---|
| Web | Python 3.13, FastAPI, Jinja2 (serverseitig gerendert) | Wenig Code, gute Typen für die OpenAPI-Beschreibung, keine Frontend-Toolchain |
| Datenbank | SQLite (WAL) im Datenvolume | Kein eigener Datenbankdienst; Sicherung ist eine Datei; für eine Person und einige hundert Strecken mehr als ausreichend |
| Hintergrundjobs | eigener Worker-Container, Jobs in der SQLite-Tabelle `jobs` | Kein Redis/Celery nötig; ein Job nach dem anderen passt zu einer CPU-lastigen Transkodierung |
| Video | ffmpeg aus Debian (libtheora, libdav1d für AV1) | Bewährt, im Image enthalten |
| Passwörter | argon2id (`argon2-cffi`) | Aktueller Standard (RFC 9106) |
| XML | `defusedxml` | Kein XXE, keine Entity-Expansion |
| Speicher | Schnittstelle `Storage`, heute `LocalStorage` im Volume | Später gegen S3-kompatiblen Speicher austauschbar, ohne den Rest zu ändern |
| TLS | vorhandener Traefik | Zertifikate verwaltet Traefik, die App spricht intern nur HTTP |

```
kinetivo_routes/
  config.py      Einstellungen aus Umgebungsvariablen (KR_*)
  db.py          SQLite-Schema und Zugriff
  parsing.py     Incyclist-XML und GPX sicher lesen, Distanz/Höhenmeter berechnen
  security.py    Passwörter, Sitzungen, Sperre bei Fehlversuchen, TOTP, API-Tokens, Proxy-Header
  storage.py     Speicher-Schnittstelle und lokales Backend
  uploads.py     fortsetzbare Uploads in Teilstücken
  services.py    Strecke anlegen, ZIP prüfen, Dateien und Jobs verwalten
  media.py       ffprobe, Vorschaubild, Höhenprofil, Theora-Transkodierung
  worker.py      Job-Schleife (Import, Transkodierung)
  cli.py         Kommandozeile (serve, worker, create-admin, …)
  web/           FastAPI-App: admin.py (Oberfläche), api.py (Download-API), ranges.py (HTTP-Range)
  templates/, static/
tests/           pytest
docs/            API-Beschreibung, OpenAPI, Traefik-Beispiel
```

Zwei Container aus demselben Image: `web` (Oberfläche und API, Port 8000 nur
im Docker-Netz) und `worker` (ffmpeg, ohne Netzwerk). Beide laufen als
Benutzer `app` (UID 10001) mit schreibgeschütztem Dateisystem, ohne
Linux-Capabilities und mit `no-new-privileges`. Alle Daten liegen im benannten
Volume `kinetivo-routes_data` (`/data`): `db.sqlite3`, `storage/` (Dateien der
Strecken), `uploads/` (laufende Uploads), `work/` (Zwischendateien).

## Schnellstart lokal (ohne Proxy)

```sh
cp .env.example .env
# in .env: COMPOSE_FILE=compose.yaml:compose.dev.yaml
docker compose up -d --build
docker compose exec web kinetivo-routes create-admin --username andreas
```

Danach http://127.0.0.1:8000/admin öffnen. `compose.dev.yaml` bindet den Port
nur an `127.0.0.1` und schaltet Secure-Cookies ab, weil lokal kein HTTPS läuft.

## Einstellungen (`.env`)

Alle Variablen stehen mit Erklärung in [`.env.example`](.env.example). Die
wichtigsten:

| Variable | Bedeutung |
|---|---|
| `COMPOSE_FILE` | `compose.yaml:compose.traefik.yaml` für den Betrieb, `compose.yaml:compose.dev.yaml` lokal |
| `KR_DOMAIN` | öffentlicher Hostname, z. B. `strecken.example.org` |
| `KR_TRAEFIK_NETWORK` | externes Docker-Netz, in dem Traefik hängt (z. B. `proxy`) |
| `KR_TRAEFIK_ENTRYPOINT`, `KR_TRAEFIK_CERTRESOLVER` | Namen aus der Traefik-Konfiguration |
| `KR_TRUSTED_PROXIES` | IPs/Netze, deren `X-Forwarded-*`-Header gelten (Subnetz des Traefik-Netzes) |
| `KR_COOKIE_SECURE` | `true` (Standard). Nur für lokale Tests über HTTP `false` |
| `KR_MAX_UPLOAD_BYTES` | Höchstgröße einer Datei, Standard 50 GiB |
| `KR_TRANSCODE_QUALITY` | Theora-Qualität 0–10, Standard 5 (siehe „Transkodierung“) |
| `KR_TRANSCODE_GOP` | Abstand der Schlüsselbilder in Frames, Standard 30 (1 s bei 30 fps, gut zum Springen) |
| `KR_TRANSCODE_MAX_HEIGHT` | größere Videos werden auf diese Höhe verkleinert, Standard 720 |

`.env` steht in `.gitignore` und darf nicht ins Repository.

## Erster Admin

Es gibt kein Standardpasswort. Zwei Wege:

1. **Kommandozeile** (empfohlen):
   `docker compose exec web kinetivo-routes create-admin --username NAME`
   fragt das Passwort zweimal ab (mindestens 12 Zeichen). Für Skripte:
   `--password-stdin`.
2. **Bootstrap über `.env`:** `KR_BOOTSTRAP_ADMIN_USERNAME` und
   `KR_BOOTSTRAP_ADMIN_PASSWORD` setzen und starten. Der Admin wird nur angelegt,
   solange es noch keinen Benutzer gibt. Danach das Passwort sofort wieder aus
   `.env` entfernen (der Server warnt im Log, solange es gesetzt ist).

Weitere Befehle: `reset-password --username NAME` (beendet alle Sitzungen),
`disable-totp --username NAME` (wenn das Handy mit der Authenticator-App weg ist).

## Betrieb hinter Traefik

Traefik übernimmt TLS und Zertifikate. Die App lauscht nur auf HTTP-Port 8000
im Docker-Netz und wird nicht auf dem Host veröffentlicht.

1. In `.env`: `COMPOSE_FILE=compose.yaml:compose.traefik.yaml`, `KR_DOMAIN`,
   `KR_TRAEFIK_NETWORK`, `KR_TRAEFIK_ENTRYPOINT`, `KR_TRAEFIK_CERTRESOLVER`.
2. `KR_TRUSTED_PROXIES` auf das Subnetz des Traefik-Netzes setzen:
   `docker network inspect proxy -f '{{range .IPAM.Config}}{{.Subnet}}{{end}}'`.
   Nur von dort werden `X-Forwarded-For` und `X-Forwarded-Proto` übernommen.
   Ohne diese Einstellung sieht die App jede Anfrage als HTTP von Traefik:
   Dann fehlt HSTS, und die Sperre nach Fehlversuchen trifft alle Nutzer
   gemeinsam statt einzelner IP-Adressen.
3. `docker compose up -d --build`.

Die Labels stehen in [`compose.traefik.yaml`](compose.traefik.yaml). Kommen die
Zertifikate per certbot als Dateien in Traefik (File-Provider) statt über einen
ACME-Resolver, die Zeile mit `tls.certresolver` dort löschen. Ein
kommentiertes Beispiel für Traefiks statische und dynamische Konfiguration
liegt in [`docs/traefik-example.yml`](docs/traefik-example.yml).

**Große Uploads:** Traefik v3 bricht Anfragen, deren Body länger als 60 s
braucht, ab (`entryPoints.<name>.transport.respondingTimeouts.readTimeout`,
Standard 60 s). Die Admin-Oberfläche lädt deshalb in Teilstücken hoch und passt
deren Größe so an, dass jede Anfrage etwa 10 s dauert (höchstens 32 MiB). Damit
reicht die Standardeinstellung. Bricht ein Upload trotzdem ab, dieselben
Dateien erneut wählen und auf „Hochladen“ klicken: Er setzt am letzten Stand
fort. Eine Erhöhung des Timeouts ist nicht nötig; wer es trotzdem will, findet
das Beispiel in `docs/traefik-example.yml`.

**Sicherheits-Header** (HSTS, CSP, `X-Frame-Options`, `nosniff`,
`Referrer-Policy`, `Permissions-Policy`) setzt die App selbst. Traefik-Middlewares
dafür sind nicht nötig; doppelte Header schaden aber nicht.

## Strecken hochladen

`/admin/routes/new`: entweder XML, GPX und Video einzeln oder ein ZIP des
Incyclist-Ordners. Die XML (`<gpx-import>`) und die GPX werden sofort geprüft;
Fehler erscheinen direkt. Danach übernimmt der Worker:

1. **Import:** Video übernehmen, mit ffprobe prüfen, Vorschaubild (bei 10 % der
   Laufzeit) und Höhenprofil (PNG) erzeugen.
2. **Transkodierung:** ffmpeg nach Ogg Theora, ohne Ton, höchstens 720p.
   Fortschritt in Prozent auf der Streckenseite. „Transkodierung neu starten“
   bricht eine laufende ab und beginnt neu (z. B. nach geänderten
   `KR_TRANSCODE_*`).

**Qualität und Größe:** Theora ist deutlich weniger effizient als H.264
oder AV1; die Theora-Datei ist größer als das Original. Gemessen mit „Le petit
Menglonnais“ (AV1, 1280×720, 30 fps, 29:43 min, Original 735 MB):

| `KR_TRANSCODE_QUALITY` | Größe (ganze Strecke) | Bitrate | SSIM (30-s-Ausschnitt) |
|---|---|---|---|
| 7 | 3,6 GiB | 17,4 Mbit/s | 0,984 |
| 5 (Standard) | 2,1 GiB | 10,3 Mbit/s | 0,966 |
| 4 | ca. 1,6 GiB (hochgerechnet) | – | 0,955 |

Im Ausschnitt waren 4 und 7 bei 100 % kaum zu unterscheiden. Die
Kodierung läuft etwa in Echtzeit pro CPU-Kern (libtheora nutzt nur einen
Kern; AV1-Dekodierung kommt dazu): auf 2 CPUs rund 28 Minuten für die
30-Minuten-Strecke.

**Kennzahlen:** Distanz, Anstieg, Abstieg und Höhen werden aus der GPX
berechnet, nicht aus den Infotexten (die oft falsch sind: bei „Le petit
Menglonnais“ behauptet der englische Text 365 hm, die GPX ergibt rund 150 hm).
Distanz: Summe der Haversine-Abstände. Anstieg: Summe der Höhenzuwächse mit
0,5 m Hysterese, damit Rauschen nicht mitzählt.

**Lizenz und Quelle** sind eigene Felder. Beim Import werden sie aus den
Infotexten erkannt (z. B. „CC BY-NC-SA 4.0“ und „cycling.vangestel.online“) und
sind danach editierbar. Veröffentlichen geht erst, wenn die Transkodierung
fertig ist und Lizenz und Namensnennung ausgefüllt sind.

**Infotexte** werden als `Distanz | de: Text | en: Text` pro Zeile bearbeitet,
Zeilenumbrüche im Text als `\n`.

**Server-Import ohne Upload:** Liegt ein Incyclist-Ordner schon auf dem Server,
`KR_IMPORT_DIR` auf das übergeordnete Verzeichnis setzen (wird schreibgeschützt
unter `/import` eingebunden) und
`docker compose exec web kinetivo-routes import-dir /import/ORDNER` ausführen.
Das Video wird kopiert, das Original bleibt unberührt.

Nicht abgeschlossene Uploads werden nach drei Tagen gelöscht.

## Sicherung

Zu sichern ist das Volume `kinetivo-routes_data`. Die Datenbank zuerst
konsistent kopieren, dann alles archivieren:

```sh
docker compose exec web kinetivo-routes backup-db /data/backup.sqlite3
docker run --rm -v kinetivo-routes_data:/data:ro -v "$PWD":/backup debian:trixie-slim \
  tar -C /data -cf /backup/kinetivo-routes-$(date +%F).tar backup.sqlite3 storage
```

`uploads/` und `work/` sind Zwischenstände und müssen nicht mitgesichert
werden. Die Theora-Videos lassen sich aus den Originalen jederzeit neu
erzeugen; wer Platz sparen will, sichert `storage/routes/*/video.ogv` nicht mit
und startet nach einer Wiederherstellung die Transkodierung neu.

Wiederherstellen: Dienste stoppen, Archiv ins Volume entpacken,
`backup.sqlite3` nach `db.sqlite3` umbenennen, Dienste starten.

## Update

```sh
git pull
docker compose build --pull
docker compose up -d
```

Das Schema wird beim Start angelegt (`CREATE TABLE IF NOT EXISTS`). Ein
laufender Job wird beim Neustart des Workers von vorn begonnen.

## Sicherheit

- **Anmeldung:** Benutzername und Passwort (argon2id), mindestens 12 Zeichen.
  Optional TOTP (Authenticator-App) unter „Konto“; ein Code gilt nur einmal.
- **Sperre:** 5 Fehlversuche pro Benutzer in 15 Minuten sperren den Benutzer
  für 15 Minuten, 20 Fehlversuche pro IP-Adresse sperren die Adresse.
- **Sitzungen:** zufällige ID, in der Datenbank nur als SHA-256 gespeichert,
  neue ID bei jeder Anmeldung. Cookie `__Host-kr_session` mit `HttpOnly`,
  `Secure`, `SameSite=Strict`, Laufzeit 12 Stunden. Passwortwechsel beendet
  alle Sitzungen.
- **CSRF:** jedes Formular und jeder Upload trägt ein Token der Sitzung; die
  Anmeldeseite nutzt ein eigenes Double-Submit-Cookie. Zusätzlich werden
  `POST`-Anfragen mit fremdem `Origin` abgelehnt.
- **API-Tokens:** pro Gerät, 256 Bit zufällig, Präfix `krt_`, nur als SHA-256
  gespeichert, nur einmal angezeigt, jederzeit widerrufbar. Jeder API-Aufruf
  braucht ein Token; die Admin-Sitzung gilt dort nicht.
- **Eingaben:** XML und GPX über `defusedxml` (keine DTD, kein XXE, keine
  Entity-Bomben). HTML-Entities wie `&auml;` aus Incyclist-Dateien werden vorher
  über eine feste Tabelle ersetzt. Dateiverweise in der XML dürfen nicht
  absolut sein und kein `..` enthalten. ZIP: keine absoluten Pfade, kein `..`,
  keine Symlinks, keine verschlüsselten Einträge, höchstens 200 Einträge,
  Größenlimit; Ziel-Dateinamen bestimmt der Server, nie das Archiv.
  Videos werden an den ersten Bytes (Signatur) und mit ffprobe geprüft.
- **Header:** strikte CSP ohne Inline-Skripte, `X-Frame-Options: DENY`, HSTS bei
  HTTPS, `Cache-Control: no-store` für Admin und API.
- **Container:** nicht-root, Dateisystem schreibgeschützt, keine Capabilities,
  Worker ohne Netzwerk, Python-Abhängigkeiten mit Hash-Prüfung
  (`requirements.lock`).

Hinweis zur Lizenz der Inhalte: Viele Incyclist-Strecken stehen unter
CC BY-NC-SA. Der Server zeigt Lizenz und Namensnennung pro Strecke in der API an;
die App sollte sie beim Abspielen anzeigen.

## API-Überblick

Alle Aufrufe mit `Authorization: Bearer krt_…`.

| Methode und Pfad | Inhalt |
|---|---|
| `GET /api/v1/me` | Token prüfen |
| `GET /api/v1/routes` | veröffentlichte Strecken (Kurzform) |
| `GET /api/v1/routes/{id}` | Details inkl. Infotexte, Höhenprofil, Dateien |
| `GET /api/v1/routes/{id}/package` | Paket-Manifest: alle Dateien mit Größe und SHA-256 |
| `GET`/`HEAD /api/v1/routes/{id}/files/{role}` | Datei (`gpx`, `xml`, `video`, `thumbnail`, `profile`) mit Range/ETag |

Details und Ablauf für die App: [`docs/API.md`](docs/API.md).

## Entwicklung und Tests

```sh
uv venv -p 3.13 .venv && uv pip install -p .venv -e '.[test]'
.venv/bin/python -m pytest -q
```

Der Test der Theora-Transkodierung braucht ein ffmpeg mit `libtheora` (unter
macOS fehlt es in Homebrew). Alle Tests im Image:

```sh
docker build --target test -t kinetivo-routes:test . && docker run --rm kinetivo-routes:test
```

Nach Änderungen an der API die OpenAPI-Datei neu schreiben (ein Test prüft das):
`KR_DATA_DIR=$(mktemp -d) .venv/bin/kinetivo-routes export-openapi docs/openapi.json`.

Abhängigkeiten aktualisieren:
`uv pip compile pyproject.toml --python-version 3.13 --python-platform x86_64-unknown-linux-gnu --generate-hashes -o requirements.lock`
(und mit `--extra test` nach `requirements-test.lock`).
