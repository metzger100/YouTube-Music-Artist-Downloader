# Musik für Jellyfin automatisch ergänzen

Der Dienst liest die ListenBrainz-Empfehlungen und die Datei `input/artists.txt`.
Explo schreibt weiter die privaten Playlists in Jellyfin. Für Playlists übernimmt der Dienst
einzelne fehlende Aufnahmen. Für überwachte Künstler prüft er neue Alben, Singles und EPs
Titel für Titel. Verwende den Import für Musik, die du herunterladen darfst.

Der Container verwendet `ytmad` als Einstiegspunkt. Die Befehle folgen dem Schema
`ytmad BEREICH AKTION [PFAD]`. Mit
`docker compose run --rm ytmusic-artist-downloader --help` siehst du die Bereiche.

## Auf dem NAS starten

Der Dienst läuft separat vom Arr-Stack. Er erreicht Jellyfin über den veröffentlichten
Port 8096 und braucht selbst keinen eingehenden Port. Kopiere bei einer Neuinstallation
im Git-Projekt `.env.example` nach `.env`. Trage den absoluten Host-Pfad `AUDIO_ROOT`,
die aus dem Container erreichbare `JELLYFIN_URL` und deinen `LISTENBRAINZ_USER` ein.
Die Compose-Datei verwendet die Benutzerkennung `1001:100`.

| Ordner unter `AUDIO_ROOT` | Im Dienst | Aufgabe |
| --- | --- | --- |
| `YouTube-Music-Artist-Downloader/input/artists.txt` | `/data/input/artists.txt` | Künstlerliste |
| `YouTube-Music-Artist-Downloader/state` | `/data/state` | SQLite-Datenbank und Berichte |
| `YouTube-Music-Artist-Downloader/work/sync` | `/data/work/sync` | Temporäre Dateien, Fehlerlogs |
| `Musik` | `/music` | Jellyfin liest diesen Ordner als `/data/audio/Musik` |

1. Den bisherigen Downloader vor der Umstellung beenden. Beide Host-Ordner müssen existieren.
   Prüfe den Lesezugriff auf die Künstlerliste sowie Schreibzugriff auf `state`, `work` und
   den Zielordner für UID 1001, GID 100. Sichere `input` und `state` zusammen.
2. Setze `JELLYFIN_API_KEY` in der lokalen `.env` neben `compose.yaml`.
3. Aus dem Git-Projekt mit `docker compose build` das Image bauen. Wenn dir
   bereits ein Image mit der `ytmad library`-CLI vorliegt, kannst du es mit
   `docker load -i ytmad-linux-amd64.tar` laden. Danach den Plan ausführen.

   ```bash
   docker compose run --rm --pull never ytmusic-artist-downloader library plan
   ```

4. Den Bericht `state/sync-plan.json` prüfen. `present` ist vorhanden, `planned` ist für den Import
   vorgesehen, `review` ist ungeklärt, `live` wird ausgelassen. `baseline` gibt die Zahl der bereits
   bekannten Veröffentlichungen an. `unavailable` bedeutet, dass die Liste gerade fehlt.
   `error` kennzeichnet einen fehlgeschlagenen Abruf oder Import. Der Plan liest die Metadaten,
   schreibt den Bericht und initialisiert die lokale Datenbank. Die erste Bestandsaufnahme
   wird erst beim regulären Lauf gespeichert.
5. Mit dem Dauerbetrieb beginnt der erste Import sofort.

   ```bash
   docker compose up -d --no-build --pull never
   docker compose logs -f --tail=50
   ```

   `docker compose ps` zeigt den Gesundheitsstatus. Nach dem ersten erfolgreichen
   Lauf ist der Dienst gesund. Die Prüfung schlägt fehl, wenn ein Lauf fehlschlägt
   oder zwei Stunden nach seinem geplanten Start noch nicht erfolgreich beendet
   wurde. Fehler beim Start stehen im Container-Log.

   Ein einzelner Importlauf ist mit `docker compose run --rm ytmusic-artist-downloader library sync`
   möglich. Eine Dateisperre schützt vor parallelen Läufen. Das Ergebnis steht in
   `state/sync-report.json`. Ein fehlgeschlagener Einzellauf liefert Exit-Code 1.

## Welche Musik aufgenommen wird

- **Playlists**. Aus den [für den Benutzer generierten Playlists](https://listenbrainz.readthedocs.io/en/latest/users/api/playlist.html)
  zählt jeweils die neueste Ausgabe von Daily Jams, Weekly Exploration und Weekly Jams.
  On Repeat verwendet analog zu [Explo v1.2.0](https://github.com/LumePart/Explo/blob/v1.2.0/src/discovery/listenbrainz.go)
  die 30 häufigsten Aufnahmen der Monatsstatistik.
- **Künstler**. Pro Zeile steht ein Name oder ein Name mit Kanal-ID, zum Beispiel
  `AC/DC, UCVm4YdI3hobkwsHTTOMVJKg`. Der erste erfolgreiche Lauf merkt sich die Release-IDs
  je Kanal. Danach löst jede neu im Katalog erschienene ID einen Abgleich aus, auch eine
  Wiederveröffentlichung. Für einen gewollten Katalogimport bei erstmaliger Aufnahme
  verwende `library plan --backfill` und anschließend `library sync --backfill` vor dem Dauerbetrieb.
  Unvollständige Backfills werden bei späteren Läufen fortgesetzt, solange der
  jeweilige Eintrag in der Künstlerliste steht.
  Die bisherige CLI verarbeitet weiterhin direkte Release-Links.
- **Metadaten**. ListenBrainz liefert die Suchhinweise. Die Schreibweise von Titel,
  Artist, Albumartist und Album stammt für beide Importwege aus dem YouTube-Music-Album.
  Bei mehreren Künstlern übernimmt der Dienst alle Angaben in Katalogreihenfolge.
  Für die Ordnerstruktur verwendet er den ersten Albumartist. MusicBrainz ergänzt Genres
  und bestätigte IDs und unterstützt den Live-Filter.
- **Dubletten**. Der Dienst fragt nur die betroffenen Künstler in der Jellyfin-Bibliothek
  `Musik` ab. Er vergleicht Recording-MBIDs, ersatzweise Künstler und Titel sowie vorhandene
  Laufzeiten mit bis zu fünf Sekunden Abweichung. Lokale Importdaten überbrücken den Zeitraum
  bis zur Indexierung. Vorhandene Dateien bleiben geschützt.
- **Auswahl und Qualität**. Die Titelsuche akzeptiert einen eindeutigen Songtreffer mit passender
  Version. Die [MusicBrainz-Release-Gruppe](https://musicbrainz.org/doc/MusicBrainz_API)
  muss als Album, Compilation, Single oder EP erkennbar sein. Live-Gruppen werden vor dem Import
  ausgeschlossen. Uneindeutige Funde bleiben zur Prüfung offen. Der bestehende yt-dlp-Aufruf
  wählt die beste verfügbare Tonspur und erzeugt M4A mit eingebetteten Metadaten und Cover.
  Bei einer Umwandlung gilt die höchste Qualitätsstufe des Encoders. Die Quellqualität variiert.
  Bis zu drei Genres kommen aus den MusicBrainz-Daten.
- **Bereitstellung**. Der Dienst prüft die M4A-Datei mit Mutagen und veröffentlicht sie
  über einen Hardlink im Zielordner. Der Zieldatenträger muss Hardlinks unterstützen.
  Bei einem Namenskonflikt bleibt die neue Datei im Arbeitsordner. Erfolgreiche Importe
  meldet der Dienst mit ihren Jellyfin-Pfaden über
  [Library/Media/Updated](https://github.com/jellyfin/jellyfin/blob/master/Jellyfin.Api/Controllers/LibraryController.cs).
  Ausstehende Meldungen überleben einen Neustart. Titel erscheinen beim nächsten Explo-Lauf
  nach der Indexierung in den Playlists.

## Zeitplan und Konfiguration

Der Start löst einen sofortigen Lauf aus. Der Dienst prüft die Playlists täglich um 06:30,
08:30 und 10:30 Uhr in Berlin. So liegt jeweils ein Lauf vor den Explo-Terminen um
08:15, 09:30 und 11:30 Uhr. Die Künstlerprüfung erfolgt beim ersten Lauf des Tages.
Explo behält `--download-mode skip` und `--replace-playlist=true`. Arr und Gluetun
brauchen dafür keine Konfigurationsänderung.

Die folgenden Werte können in einer `.env` neben `compose.yaml` stehen.

```dotenv
AUDIO_ROOT=/srv/audio
JELLYFIN_URL=http://jellyfin.example.org:8096
JELLYFIN_LIBRARY=Musik
JELLYFIN_MUSIC_PATH=/data/audio/Musik
JELLYFIN_API_KEY=
LISTENBRAINZ_USER=dein_benutzername
PLAYLISTS=daily-jams,weekly-exploration,weekly-jams,on-repeat
SYNC_TIMES=06:30,08:30,10:30
FIX_COVERS=0
WATCH_JELLYFIN_ARTISTS=0
JELLYFIN_WATCH_BATCH_SIZE=100
```

Die Werte sind Beispiele. `JELLYFIN_LIBRARY` muss dem Namen der Musikbibliothek entsprechen.
`JELLYFIN_MUSIC_PATH` ist der Pfad aus Sicht des Jellyfin-Containers. Der lokale
Zielordner des Dienstes ist `AUDIO_ROOT/Musik`. Beide Pfade müssen dieselben Dateien zeigen.

Für reine Künstlerüberwachung setze `PLAYLISTS=`. Nach Änderungen an der
Compose-Konfiguration den Dienst mit `docker compose up -d --no-build --pull never`
aktualisieren.

## Albuminterpreten aus Jellyfin überwachen

Setze `WATCH_JELLYFIN_ARTISTS=1` in der `.env`. Der Dienst liest die
Albuminterpreten der konfigurierten Musikbibliothek. Er übernimmt einen
Künstler, sobald Name und mindestens ein Release-Titel zu YouTube Music
passen. Sammelzuordnungen wie `Various Artists` werden ausgelassen.

`library plan` zeigt die Zahl der Kandidaten und eine Stichprobe im
Planungsbericht. Beim ersten regulären Abgleich merkt sich der Dienst die
vorhandenen Releases im YouTube-Music-Katalog. Anschließend prüft er neue
Veröffentlichungen. Standardmäßig verarbeitet er pro Lauf bis zu 100
Albuminterpreten. Je größer die Bibliothek, desto länger dauert die erste
Runde. Den Fortschritt siehst du unter `album_artist_watch` in
`state/sync-report.json`.

Eine `input/artists.txt` kannst du für gezielte Einträge oder eindeutige
Kanal-IDs nutzen. Sie hat Vorrang vor der automatischen Zuordnung. Unter
`album_artist_watch.unresolved` stehen die offenen Zuordnungen. Wenn du
einzelne Namen aus der Automatik auslassen willst, trage sie zeilenweise in
`input/ignored-artists.txt` ein.

## Tags in der bestehenden Bibliothek ergänzen

Mit `albums scan` siehst du die geplanten Ergänzungen. `albums tag` schreibt sie.
Für große Bibliotheken kannst du zunächst einen einzelnen Künstlerordner auswählen.

```bash
docker compose run --rm ytmusic-artist-downloader albums scan '/music/AC⧸DC' --fields genre,musicbrainz,bpm,live
docker compose run --rm ytmusic-artist-downloader albums tag '/music/AC⧸DC' --fields genre,musicbrainz,bpm,live
```

Ohne `--fields` prüft der Dienst Genre und Live-Kennzeichnung. `musicbrainz`
ergänzt fehlende IDs für Release-Gruppen und eindeutig zugeordnete Aufnahmen.
`bpm` schätzt das Tempo aus der lokalen Audiodatei. Mit `--fields bpm` läuft
die Analyse ohne MusicBrainz-Abfragen. Bestehende Werte und die YouTube-Music-Tags
für Titel, Künstler, Albumkünstler und Album bleiben erhalten.

## Cover quadratisch zuschneiden

Auf dem NAS kannst du die eingebetteten Cover zunächst prüfen und anschließend bearbeiten.

```bash
docker compose run --rm ytmusic-artist-downloader albums fix-covers /music --dry-run
docker compose run --rm ytmusic-artist-downloader albums fix-covers /music
```

Der Befehl bearbeitet M4A-, M4B- und MP4-Dateien im gewählten Ordner und seinen
Unterordnern. Rechteckige Cover werden mittig zugeschnitten und als JPEG
gespeichert. Bereits quadratische Bilder bleiben erhalten. Mit `FIX_COVERS=1`
in `.env` nutzt der Dienst den Zuschnitt auch automatisch bei neuen Importen.

## Image aktualisieren

Im Projekt führt `make ci` die Tests im Container aus, baut `ytmad:local` und prüft
Compose sowie die ausführbaren Programme. `docker compose build --pull --no-cache`
aktualisiert die Build-Abhängigkeiten einschließlich yt-dlp. Danach den Dienst neu erstellen.

GitHub Actions prüft Pull Requests, Änderungen auf `main` und manuelle Starts.
Ein gepushter Versions-Tag wie `v1.1.0` veröffentlicht das geprüfte Image unter
`ghcr.io/metzger100/youtube-music-artist-downloader:v1.1.0`. Nach einer Veröffentlichung
kannst du diesen Namen in `YTMAD_IMAGE` setzen und mit `docker compose pull` beziehen.
