# NoiseDock

Lokaler Audio-Downloader und -Konverter mit Web-UI für YouTube, YouTube Music, SoundCloud und Spotify. Läuft als Docker-Container unter Linux und legt die Musik einheitlich benannt auf dem NAS ab.

![Übersicht im Dark Mode](docs/uebersicht-dark.png)

| Grey | Light |
|---|---|
| ![Grey Mode](docs/uebersicht-grey.png) | ![Light Mode](docs/uebersicht-light.png) |

| Speicherorte | Update |
|---|---|
| ![Speicherorte](docs/speicherorte.png) | ![Update](docs/update.png) |

Die Screenshots zeigen erfundene Beispieldaten.

## Funktionen

- Übersicht mit einer Kachel pro Download und Geschwindigkeitsverlauf der letzten 60 Sekunden
- Bis zu 6 Downloads gleichzeitig, das Bandbreitenlimit gilt für alle zusammen
- Mehrere feste Speicherorte mit eigenem Format, eigener Namensvorlage und festem Künstler, Auswahl beim Download
- Nach einmaliger Anmeldung: eigene Playlists aus YouTube und SoundCloud auswählen und ganz laden
- Einzeltracks, Alben und Playlists. Ein fehlerhafter Track hält die übrigen nicht auf.
- Ausgabe als MP3, FLAC, WAV, M4A oder OGG mit Tags und Cover
- Namensvorlagen mit Live-Vorschau, Dateinamen sicher für Linux und SMB
- Bandbreitenlimit, zufällige Pausen, exponentieller Backoff bei 429 und Timeouts
- Keine Doppel-Downloads dank `archive.txt`
- Optionaler Login bei YouTube und SoundCloud
- Updates von NoiseDock und yt-dlp in der Web-UI, mit Kanal, Versionswahl und Rollback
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
| `UPDATE_REPO` | `LinPrint/NoiseDock` | GitHub-Repository für App-Updates |
| `UPDATE_TOKEN` | leer | Nur bei privatem Repository: Token mit Leserecht |
| `YTDLP_REFRESH` | `initial` | Neuer Wert holt beim Bauen das neueste yt-dlp |

| Volume | Inhalt |
|---|---|
| `/data/music` | Musik auf dem NAS |
| `/data/targets/<name>` | Optionale weitere Speicherorte |
| `/data/config` | `config.json`, `archive.txt` (je weiterem Speicherort eine eigene Datei), Anmeldungen, installierte Updates |
| `/app/logs` | `noisedock.log` (rotierend) |

## NAS und Berechtigungen

Unter Linux zählen nur die Nummern: Der Container schreibt als `PUID:PGID`, und genau diese UID/GID braucht Schreibrecht auf dem Mount. Den Musikordner selbst verändert NoiseDock nie mit `chown`.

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

## Speicherorte

Unter „Speicherorte“ legst du feste Ablageorte an. Jeder besteht aus einem Laufwerk und optional einem Unterordner. Dazu kannst du Format, Bitrate, Namensvorlage und Künstler fest vorgeben. Leere Vorgaben übernehmen die allgemeinen Einstellungen. Beim Download wählst du den Ort aus, der Standard ist vorgewählt.

Der Musikordner aus `NAS_PATH` ist immer dabei. Weitere Freigaben bindest du in `docker-compose.yml` unter `/data/targets/<name>` ein (Beispiel liegt dort bereit) und startest mit `docker compose up -d` neu.

Jeder Ort hat ein eigenes Archiv. Derselbe Track kann also an zwei Orten liegen, zum Beispiel als FLAC auf dem NAS und als MP3 fürs Auto.

## Login bei YouTube und SoundCloud

Die Anmeldung ist einmalig und bleibt gespeichert, bis der Dienst sie beendet. Danach zeigt „Meine Playlists“ deine Listen. Mit YouTube Premium fragt NoiseDock Tracks über YouTube Music ab, weil es nur dort die Formate mit 256 kbit/s gibt. Bei SoundCloud Go+ lädt NoiseDock die bessere Qualität, sofern der Track nicht DRM-geschützt ist.

Ein Konto ist nur für eigene und private Playlists, altersbeschränkte Videos oder Bot-Abfragen nötig. **Automatisierte Downloads können zur Sperrung des Kontos führen.** Am besten ein Zweitkonto verwenden und die Pausen eingeschaltet lassen.

NoiseDock fragt nie nach Passwörtern, sondern übernimmt die Sitzung. Dafür gibt es drei Wege unter „Anmeldungen“:

1. **Login-Browser:** ein echter Firefox in einem zweiten Container. In `.env` aktivieren und ein Passwort setzen (max. 8 Zeichen):
   ```
   COMPOSE_FILE=docker-compose.yml:docker-compose.login.yml
   LOGIN_BROWSER_PASSWORD=...
   ```
   Dann `docker compose up -d`, unter „Anmeldungen“ den Browser öffnen, anmelden und „Anmeldung übernehmen“ wählen. Danach bei YouTube den Tab schliessen und den Browser beenden, weil YouTube die Sitzung bei offenem Tab laufend erneuert: `docker compose stop login-browser`
2. **cookies.txt** aus einer Browser-Erweiterung hochladen
3. **SoundCloud-Token:** Wert des Cookies `oauth_token`

Hinter einem HTTPS-Reverse-Proxy die Adresse des Login-Browsers mit `LOGIN_BROWSER_URL` angeben.

## Sicherheit

- Ohne `APP_PASSWORD` kann jeder im Netz Downloads starten. NoiseDock nicht direkt ins Internet stellen, sondern über VPN oder einen HTTPS-Reverse-Proxy nutzen.
- `data/config/auth` enthält Sitzungen und ist wie ein Passwort zu behandeln. „Abmelden“ löscht die Datei. Das Profil des Login-Browsers in `data/login-browser` bleibt bestehen und muss separat gelöscht werden.
- Die Web-UI gibt gespeicherte Cookies und das Spotify-Secret nie aus.

## Aktualisieren

**In der Web-UI unter „Update“.** NoiseDock und yt-dlp werden getrennt aktualisiert. Plötzlich viele YouTube-Fehler (403, „Kein Audioformat gefunden“) bedeuten meist, dass yt-dlp veraltet ist.

So läuft ein Update ab:

1. Paket laden: NoiseDock aus den GitHub-Releases, yt-dlp von PyPI
2. Prüfsumme vergleichen und Selbsttest in einem eigenen Prozess
3. `config.json` nach `data/config/updates/config-vor-update.json` sichern
4. Umschalten und Neustart (nur wenn kein Auftrag läuft)
5. Startet die neue Version dreimal nicht sauber, gilt automatisch wieder die vorherige

Updates liegen im Config-Volume. Der Container braucht dafür **keinen** Zugriff auf den Docker-Socket, der praktisch Root-Rechte auf dem Host bedeuten würde. Die Prüfsumme schützt vor beschädigten Downloads, nicht vor einem übernommenen GitHub-Konto.

**Auf dem Host.** Betriebssystem, Python, ffmpeg und spotdl stecken im Image. Dafür neu bauen:

```bash
git pull
YTDLP_REFRESH=$(date +%F) docker compose up -d --build
```

Ein neu gebautes Image hat Vorrang vor früher installierten Updates.

spotdl 4.6 verlangt formal ein yt-dlp vor Version 2027. Deshalb werden beide getrennt aktualisiert. Die pip-Warnung beim Bauen ist erwartbar.

### Neue Version veröffentlichen

`VERSION` in `version.py` erhöhen, committen und einen passenden Tag pushen:

```bash
git tag v1.2.0 && git push origin main v1.2.0
```

GitHub Actions testet, baut das Paket samt Prüfsumme und erstellt das Release. `v1.2.0-rc1` wird eine Vorabversion für den Test-Kanal. Ändern sich `requirements.txt` oder `Dockerfile`, auch `RUNTIME` erhöhen: Die Web-UI weist dann darauf hin, dass ein neues Image nötig ist.

## Namensvorlagen

`{artist}` `{title}` `{album}` `{album_artist}` `{track:02d}` `{disc}` `{year}` `{genre}` `{playlist}` `{position:03d}` `{source}` `{id}` `{ext}`

`/` erzeugt Ordner. Leere Felder verschwinden samt Trennzeichen: Ohne Album wird aus `{album_artist}/{album}/{track:02d} - {artist} - {title}.{ext}` einfach `Künstler/Künstler - Titel.mp3`.

## Grenzen

- Innerhalb einer Playlist laufen die Tracks nacheinander, gleichzeitig laufen mehrere Aufträge. Eine lange Playlist geht also nicht schneller.
- Aufträge sind nach einem Neustart weg. Denselben Link erneut einfügen genügt, fertige Tracks überspringt das Archiv.
- Das Archiv eines Speicherorts unterscheidet keine Formate. Für ein zweites Format „Erneut laden“ ankreuzen.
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
| `updater.py` | Updates laden, prüfen, umschalten |
| `launcher.py` | Startet die App, rollt fehlerhafte Updates zurück |
| `version.py` | Versionsnummer |

Tests: `pip install -r requirements-dev.txt && python -m pytest` (benötigt ffmpeg)

## Rechtliches

Nur Inhalte laden, für die du die Rechte oder eine Erlaubnis hast. Die Nutzungsbedingungen der Plattformen schränken Downloads ein, und das Urheberrecht unterscheidet sich je nach Land.
