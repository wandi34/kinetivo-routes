# Download-API v1

Für die Kinetivo-App. Maschinenlesbar: [`openapi.json`](openapi.json)
(OpenAPI 3.1). Eingeloggte Admins finden dieselbe Datei unter `/admin/api`.

## Authentifizierung

Jedes Gerät bekommt in der Admin-Oberfläche („Geräte-Tokens“) ein eigenes
Token, z. B. `krt_3Jx…`. Es wird nur einmal angezeigt; die App speichert es
lokal (z. B. in den Einstellungen) und schickt es bei jedem Aufruf mit:

```
Authorization: Bearer krt_3Jx…
```

Ohne gültiges Token antwortet jeder Endpunkt mit `401` und
`WWW-Authenticate: Bearer`. Ein widerrufenes Token ist sofort ungültig.
`GET /api/v1/me` eignet sich, um ein eingegebenes Token zu prüfen.

## Ablauf in der App

1. `GET /api/v1/routes` → Liste der veröffentlichten Strecken mit Titel, Land,
   Distanz, Anstieg, Dauer, Lizenz, `revision`, `package_size` und
   `thumbnail_url`.
2. Für eine gewählte Strecke `GET /api/v1/routes/{id}/package` → Manifest.
   Das Manifest am besten unverändert als `manifest.json` neben den Dateien
   speichern.
3. Jede Datei aus `files` von `url` laden (Pfad relativ zur Server-Adresse),
   in eine temporäre Datei schreiben, danach Größe und `sha256` prüfen und
   erst dann umbenennen.
4. Abgebrochene Downloads fortsetzen: Größe der Teil-Datei als Startwert
   nehmen und
   ```
   Range: bytes=<bereits geladen>-
   If-Range: "<sha256 aus dem Manifest>"
   ```
   senden. Antwort `206` → anhängen. Antwort `200` → die Datei hat sich
   geändert, von vorn schreiben. Antwort `416` → Teil-Datei ist schon
   vollständig oder zu groß; verwerfen und neu laden.
5. Aktualisierungen erkennen: ist `revision` in der Liste größer als im
   gespeicherten Manifest, das Paket neu laden. `ETag` jeder Datei ist ihre
   SHA-256 in Anführungszeichen; `If-None-Match` liefert `304`, wenn sich nichts
   geändert hat.

## Endpunkte

| Methode und Pfad | Antwort |
|---|---|
| `GET /api/v1/me` | `{"token_name": "...", "api_version": "1"}` |
| `GET /api/v1/routes` | `{"routes": [RouteSummary, …]}`, nach Titel sortiert |
| `GET /api/v1/routes/{id}` | `RouteDetail` |
| `GET /api/v1/routes/{id}/package` | `PackageManifest` |
| `GET /api/v1/routes/{id}/files/{role}` | Dateiinhalt; `Range`, `If-Range`, `If-None-Match` |
| `HEAD /api/v1/routes/{id}/files/{role}` | nur Header (`Content-Length`, `ETag`, `X-Content-SHA256`) |

Nur veröffentlichte Strecken mit fertigem Theora-Video sind sichtbar; alles
andere ist `404`. Läuft für eine veröffentlichte Strecke eine neue
Transkodierung, bleibt das bisherige Video abrufbar, bis das neue es ersetzt
(dann steigt `revision`).

### Dateien (`role`)

| Rolle | Inhalt | Typ |
|---|---|---|
| `video` | Ogg Theora, ohne Ton, höchstens 720p, Schlüsselbild jede Sekunde (bei 30 fps) | `video/ogg` |
| `gpx` | Original-GPX der Strecke (1 Punkt pro Sekunde Videozeit bei Incyclist) | `application/gpx+xml` |
| `xml` | Original-Incyclist-XML (`<gpx-import>`) | `application/xml` |
| `thumbnail` | Vorschaubild, 640 px breit | `image/jpeg` |
| `profile` | Höhenprofil, 800×200 | `image/png` |

Das Originalvideo (z. B. AV1/MP4) wird über die API nicht ausgeliefert.

### Wichtige Felder

- `distance_m`, `ascent_m`, `descent_m`, `min_ele_m`, `max_ele_m`: vom Server
  aus der GPX berechnet. Infotexte nennen manchmal andere Werte; maßgeblich
  sind diese Felder.
- `duration_s`: Videodauer.
- `framerate`, `start_frame`, `end_frame`: aus der Incyclist-XML; Zuordnung
  Video ↔ GPX wie in Incyclist (GPX-Zeit = Videozeit).
- `video`: Breite, Höhe und fps der Theora-Datei, `source_codec` des Originals.
- `infos`: Texte, die ab `distance_m` (Meter auf der Strecke) eingeblendet
  werden; `texts` hat einen Eintrag pro Sprache (`de`, `en`, …), Zeilenumbrüche
  als `\n`.
- `license`: `license` (z. B. `CC BY-NC-SA 4.0`), `attribution` (Text der
  Namensnennung), `source_name`, `source_url`. Die App sollte die
  Namensnennung beim Abspielen anzeigen.
- `profile`: verkleinertes Höhenprofil als Liste `[distanz_m, höhe_m]`
  (höchstens etwa 400 Punkte), zum Zeichnen in der App.
- `revision`: wächst, wenn sich ausgelieferte Dateien ändern (z. B. neue
  Transkodierung).

### Beispiel

```sh
T=krt_…
curl -H "Authorization: Bearer $T" https://strecken.example.org/api/v1/routes
curl -H "Authorization: Bearer $T" https://strecken.example.org/api/v1/routes/<id>/package
curl -H "Authorization: Bearer $T" -C - -o video.ogv \
  https://strecken.example.org/api/v1/routes/<id>/files/video
```

## Fehler

JSON `{"detail": "…"}` mit `401` (Token), `404` (Strecke oder Datei nicht
vorhanden bzw. nicht veröffentlicht), `416` (Range außerhalb der Datei),
`422` (ungültige Rolle oder Parameter).

## Versionierung

Der Pfad enthält die Hauptversion (`/api/v1`). Neue Felder können ohne neue
Version hinzukommen; die App soll unbekannte Felder ignorieren. Inkompatible
Änderungen bekommen `/api/v2`. Das Manifest trägt `format_version`.
