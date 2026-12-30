# Musik für Jellyfin automatisch ergänzen

Der Dienst liest die ListenBrainz-Empfehlungen und die Datei `input/artists.txt`.
Explo schreibt weiter die privaten Playlists in Jellyfin. Für Playlists übernimmt der Dienst
einzelne fehlende Aufnahmen. Für überwachte Künstler prüft er neue Alben, Singles und EPs
Titel für Titel. Verwende den Import für Musik, die du herunterladen darfst.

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
2. Im Verzeichnis der Compose-Datei den Jellyfin-Schlüssel hinterlegen. In einer Bash auf dem NAS
   liest diese Eingabe den Schlüssel verdeckt ein. Die Datei ist für UID 1001 lesbar.

   ```bash
   mkdir -p secrets
   read -rs -p 'Jellyfin-API-Schlüssel eingeben ' jellyfin_secret
   printf '%s' "$jellyfin_secret" | sudo install -m 0400 -o 1001 -g 100 /dev/stdin secrets/jellyfin_key
   unset jellyfin_secret
   ```

3. Aus dem Git-Projekt mit `docker compose build` das Image bauen. Falls dir
   ein fertiges Linux/amd64-Archiv vorliegt, kannst du es stattdessen mit
   `docker load -i ytmad-linux-amd64.tar` laden. Danach den Plan ausführen.

   ```bash
   docker compose run --rm --pull never ytmusic-artist-downloader plan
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

   Ein einzelner Importlauf ist mit `docker compose run --rm ytmusic-artist-downloader sync`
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
  verwende `plan --backfill` und anschließend `sync --backfill` vor dem Dauerbetrieb.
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
JELLYFIN_SECRET_FILE=./secrets/jellyfin_key
LISTENBRAINZ_USER=dein_benutzername
PLAYLISTS=daily-jams,weekly-exploration,weekly-jams,on-repeat
SYNC_TIMES=06:30,08:30,10:30
```

Die Werte sind Beispiele. `JELLYFIN_LIBRARY` muss dem Namen der Musikbibliothek entsprechen.
`JELLYFIN_MUSIC_PATH` ist der Pfad aus Sicht des Jellyfin-Containers. Der lokale
Zielordner des Dienstes ist `AUDIO_ROOT/Musik`. Beide Pfade müssen dieselben Dateien zeigen.

Für reine Künstlerüberwachung setze `PLAYLISTS=`. Eine leere oder fehlende Künstlerdatei
aktiviert den reinen Playlistbetrieb. Nach Änderungen an der Compose-Konfiguration den
Dienst mit `docker compose up -d --no-build --pull never` aktualisieren.

## Bestehende Alben prüfen

Der integrierte [LiveAlbumTagger](https://github.com/metzger100/LiveAlbumTagger/tree/cf8da112574ad05fbac1468d8ef436e4f9489e8f)
prüft vorhandene M4A-Dateien auf Wunsch separat. Für große Bibliotheken zuerst einen
einzelnen Künstler auswählen. Ein Scan arbeitet die Alben nacheinander ab.

```bash
docker compose run --rm --entrypoint livealbumtagger ytmusic-artist-downloader -p '/music/AC⧸DC'
```

Mit dem zusätzlichen Argument `--apply` ergänzt er fehlende Genres und setzt bei Live-Alben
`live` im Tag `MusicBrainz Album Type`. Der Albumname bleibt dabei erhalten. Bereits vorhandene Live-Alben können anschließend manuell geprüft werden.

## Image aktualisieren

Im Projekt führt `make ci` die Tests im Container aus, baut `ytmad:local` und prüft
Compose sowie die ausführbaren Programme. `docker compose build --pull --no-cache`
aktualisiert die Build-Abhängigkeiten einschließlich yt-dlp. Danach den Dienst neu erstellen.

GitHub Actions prüft Pull Requests, Änderungen auf `main` und manuelle Starts.
Ein gepushter Versions-Tag wie `v1.1.0` veröffentlicht das geprüfte Image unter
`ghcr.io/metzger100/youtube-music-artist-downloader:v1.1.0`. Nach einer Veröffentlichung
kannst du diesen Namen in `YTMAD_IMAGE` setzen und mit `docker compose pull` beziehen.
