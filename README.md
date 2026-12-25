# Klangdock

Lokaler Audio-Downloader und -Konverter mit Web-UI für YouTube, YouTube Music, SoundCloud und Spotify. Läuft als Docker-Container unter Linux und legt die Musik einheitlich benannt auf dem NAS ab.

![Downloads im Dark Mode](docs/downloads-dark.png)

| Grey | Light |
|---|---|
| ![Grey Mode](docs/downloads-grey.png) | ![Light Mode](docs/downloads-light.png) |

| Einstellungen | Konten |
|---|---|
| ![Einstellungen](docs/einstellungen-grey.png) | ![Konten](docs/konten-dark.png) |

Die Screenshots zeigen erfundene Beispieldaten.

## Funktionen

- Einzeltracks, Alben und Playlists. Ein fehlerhafter Track hält die übrigen nicht auf.
- Ausgabe als MP3, FLAC, WAV, M4A oder OGG mit Tags und Cover
- Namensvorlagen mit Live-Vorschau, Dateinamen sicher für Linux und SMB
- Bandbreitenlimit, zufällige Pausen, exponentieller Backoff bei 429 und Timeouts
- Keine Doppel-Downloads dank `archive.txt`
- Optionaler Login bei YouTube und SoundCloud
- Themes Dark, Grey und Light

**Spotify:** Von Spotify kommen nur die Metadaten (über spotdl). Der Ton stammt vom besten YouTube-Treffer, weil Spotify-Streams DRM-geschützt sind. Weicht die Länge um mehr als 15 Sekunden ab, steht eine Warnung im Protokoll.

**FLAC und WAV:** YouTube und SoundCloud liefern bereits komprimiertes Audio. Diese Formate verhindern weitere Verluste, verbessern die Quelle aber nicht.

## Installation

Voraussetzung: Docker mit Compose v2.

```bash
cp .env.example .env
nano .env                    # NAS_PATH, PUID, PGID anpassen
docker compose up -d --build
```

Danach `http://<server>:8080` öffnen. Oben zeigt die Statusleiste, ob ffmpeg und das Musik-Ziel bereit sind.

| Variable | Standard | Bedeutung |
|---|---|---|
| `TZ` | `Europe/Zurich` | Zeitzone |
| `PUID` / `PGID` | `1000` | Benutzer und Gruppe, unter denen geschrieben wird |
| `UMASK` | `002` | Rechte neuer Dateien (002 ergibt 664/775) |
| `APP_PORT` | `8080` | Port der Web-UI |
| `APP_BIND` | `0.0.0.0` | Auf welcher Adresse die Ports lauschen |
| `APP_USER` / `APP_PASSWORD` | `admin` / leer | Zugriffsschutz, leer bedeutet offen |
| `NAS_PATH` | `/mnt/nas/music` | Musikordner auf dem Host |
| `NAS_MARKER_FILE` | leer | Datei, die im Musikordner vorhanden sein muss |
| `YTDLP_REFRESH` | `initial` | Neuer Wert holt beim Bauen das neueste yt-dlp |

| Volume | Inhalt |
|---|---|
| `/data/music` | Musik auf dem NAS |
| `/data/config` | `config.json`, `archive.txt`, Anmeldungen |
| `/app/logs` | `klangdock.log` (rotierend) |

## NAS und Berechtigungen

Unter Linux zählen nur die Nummern: Der Container schreibt als `PUID:PGID`, und genau diese UID/GID braucht Schreibrecht auf dem Mount. Den Musikordner selbst verändert Klangdock nie mit `chown`.

**SMB auf dem Host mounten (empfohlen).** Bei CIFS legen die Mount-Optionen den Besitzer fest, `chown` hilft dort nicht. Eintrag in `/etc/fstab`:

```
//192.168.1.20/music  /mnt/nas/music  cifs  credentials=/root/.smbcred,uid=1000,gid=1000,file_mode=0664,dir_mode=0775,iocharset=utf8,vers=3.0,_netdev,nofail  0  0
```

**NFS.** Hier gelten die Rechte auf dem NAS. Die UID/GID aus `PUID`/`PGID` muss dort schreiben dürfen.

Schreibrecht auf dem Host testen:

```bash
sudo setpriv --reuid 1000 --regid 1000 --clear-groups touch /mnt/nas/music/test && echo ok
```

**Alternativ SMB direkt durch Docker:** Variante B in `docker-compose.yml`.

**Schutz vor nicht gemountetem NAS.** Ist die Freigabe beim Start nicht gemountet, landet die Musik sonst unbemerkt auf der Host-Platte. Dagegen hilft eine Markerdatei:

```bash
touch /mnt/nas/music/.nas-ok      # bei gemounteter Freigabe
# in .env: NAS_MARKER_FILE=.nas-ok
```

Wird das NAS erst nach dem Container gemountet, braucht es `docker compose restart`.

## Login bei YouTube und SoundCloud

Ein Konto ist nur für private Playlists, altersbeschränkte Videos oder Bot-Abfragen nötig. **Automatisierte Downloads können zur Sperrung des Kontos führen.** Am besten ein Zweitkonto verwenden und die Pausen eingeschaltet lassen.

Klangdock fragt nie nach Passwörtern, sondern übernimmt die Sitzung. Dafür gibt es drei Wege im Bereich „Konten“:

1. **Login-Browser:** ein echter Firefox in einem zweiten Container. In `.env` aktivieren und ein Passwort setzen (max. 8 Zeichen):
   ```
   COMPOSE_FILE=docker-compose.yml:docker-compose.login.yml
   LOGIN_BROWSER_PASSWORD=...
   ```
   Dann `docker compose up -d`, unter „Konten“ den Browser öffnen, anmelden und „Anmeldung übernehmen“ wählen. Danach bei YouTube den Tab schliessen und den Browser beenden, weil YouTube die Sitzung bei offenem Tab laufend erneuert: `docker compose stop login-browser`
2. **cookies.txt** aus einer Browser-Erweiterung hochladen
3. **SoundCloud-Token:** Wert des Cookies `oauth_token`

Hinter einem HTTPS-Reverse-Proxy die Adresse des Login-Browsers mit `LOGIN_BROWSER_URL` angeben.

## Sicherheit

- Ohne `APP_PASSWORD` kann jeder im Netz Downloads starten. Klangdock nicht direkt ins Internet stellen, sondern über VPN oder einen HTTPS-Reverse-Proxy nutzen.
- `data/config/auth` enthält Sitzungen und ist wie ein Passwort zu behandeln. „Abmelden“ löscht die Datei. Das Profil des Login-Browsers in `data/login-browser` bleibt bestehen und muss separat gelöscht werden.
- Die Web-UI gibt gespeicherte Cookies und das Spotify-Secret nie aus.

## Aktualisieren

Plötzlich viele YouTube-Fehler (403, „Kein Audioformat gefunden“) bedeuten meist, dass yt-dlp veraltet ist:

```bash
YTDLP_REFRESH=$(date +%F) docker compose up -d --build
```

spotdl 4.6 verlangt formal ein yt-dlp vor Version 2027. Das Dockerfile aktualisiert yt-dlp deshalb in einem eigenen Schritt. Die pip-Warnung dazu ist erwartbar.

## Namensvorlagen

`{artist}` `{title}` `{album}` `{album_artist}` `{track:02d}` `{disc}` `{year}` `{genre}` `{playlist}` `{position:03d}` `{source}` `{id}` `{ext}`

`/` erzeugt Ordner. Leere Felder verschwinden samt Trennzeichen: Ohne Album wird aus `{album_artist}/{album}/{track:02d} - {artist} - {title}.{ext}` einfach `Künstler/Künstler - Titel.mp3`.

## Grenzen

- Aufträge laufen nacheinander und sind nach einem Neustart weg. Denselben Link erneut einfügen genügt, fertige Tracks überspringt das Archiv.
- Das Archiv unterscheidet keine Formate. Für ein zweites Format „Erneut laden“ ankreuzen.
- Bei einem Link mit `watch?v=…&list=…` wird nur das Video geladen. Für die ganze Liste den `playlist?list=…`-Link verwenden.
- DRM-geschützte Tracks und Livestreams werden nicht geladen.

## Aufbau

| Datei | Aufgabe |
|---|---|
| `app.py` | FastAPI, Live-Stream, Endpunkte |
| `config.py` | Einstellungen und Pfade |
| `downloader.py` | Warteschlange und Track-Pipeline |
| `sources.py` | yt-dlp, spotdl, Link-Prüfung |
| `tagging.py` | ffmpeg, Tags, Cover |
| `accounts.py` | Anmeldungen |
| `naming.py` | Namensvorlagen |
| `nas_storage.py` | Zielprüfung, sichere Namen, atomares Schreiben |
| `throttle.py` | Limit, Pausen, Backoff |

Tests: `pip install -r requirements-dev.txt && python -m pytest` (benötigt ffmpeg)

## Rechtliches

Nur Inhalte laden, für die du die Rechte oder eine Erlaubnis hast. Die Nutzungsbedingungen der Plattformen schränken Downloads ein, und das Urheberrecht unterscheidet sich je nach Land.
