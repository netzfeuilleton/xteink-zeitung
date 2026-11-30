# Jannis’ Morgenlinks – Morgenzeitung für den Xteink X4 (CrossPoint)

Jeden Morgen um ca. 06:35 Uhr (Sommerzeit 07:35 Uhr) baut GitHub Actions ein EPUB aus

- **turi2**: alle Newsletter der letzten 24 h (Abend von gestern und Morgen von heute)
- **The Verge**: der komplette Feed der letzten 24 h, Volltext
- **FAZ Feuilleton**: alle Artikel der letzten 24 h; freie Artikel im Volltext, F+-Artikel nur als Anriss

und veröffentlicht es zusammen mit einem OPDS-Katalog auf GitHub Pages. Der Katalog behält die letzten 7 Ausgaben.

## Einrichtung (einmalig)

1. **Repository anlegen** auf GitHub, z. B. `xteink-zeitung`. Es muss *public* sein, sonst gibt es mit dem kostenlosen Konto kein GitHub Pages.
   Die Zeitung selbst landet **nicht** im Repository, sondern nur auf der Pages-Seite unter einem geheimen Pfad.
2. Diesen Ordner hochladen:
   ```bash
   git init && git add . && git commit -m "Morgenzeitung"
   git branch -M main
   git remote add origin https://github.com/<DEIN-NAME>/xteink-zeitung.git
   git push -u origin main
   ```
3. **Geheimen Pfad festlegen:** *Settings → Secrets and variables → Actions → New repository secret*
   - Name: `ZEITUNG_PFAD`
   - Wert: eine zufällige Zeichenkette, z. B. die Ausgabe von `openssl rand -hex 12`
4. **Pages aktivieren:** *Settings → Pages → Build and deployment → Source: **GitHub Actions***
5. **Erster Lauf:** *Actions → Morgenzeitung → Run workflow*. Nach etwa einer Minute ist die Zeitung online.

## Am Xteink X4

*Settings → Connectivity → OPDS Servers → Add Server*

- Name: `Morgenzeitung`
- URL: `https://<DEIN-NAME>.github.io/xteink-zeitung/<ZEITUNG_PFAD>/opds.xml`

Im OPDS-Browser erscheint jede Ausgabe mit Cover. Danach jeden Morgen: **OPDS Browser → Morgenzeitung → heutige Ausgabe → herunterladen**.

Den Server kannst du auch bequemer im Browser eintragen: Am Gerät *File Transfer* starten und dann `http://<geräte-ip>/settings` öffnen.

## Am Tolino (oder einem anderen E-Reader mit Browser)

Der Tolino kennt kein OPDS. Dafür gibt es unter dem geheimen Pfad eine einfache Download-Seite:
`https://<DEIN-NAME>.github.io/xteink-zeitung/<ZEITUNG_PFAD>/`

Am Tolino: *Mehr → Beta-Funktionen → Webbrowser*, die Adresse öffnen und als Lesezeichen speichern.
Danach jeden Morgen auf „Ausgabe vom … herunterladen“ tippen, das Buch landet in der Bibliothek.
(Funktioniert z. B. mit vision 6, shine 3, page 2, epos 3 – nicht mit shine 6, shine color, vision color.)

## Zuverlässiger Start über cron-job.org

GitHubs eigener Zeitplan ist nur „best effort“ (Läufe können sich verspäten oder ausfallen).
Den eigentlichen Start übernimmt deshalb cron-job.org; der GitHub-Zeitplan bleibt als Rückfallebene
und baut nichts neu, wenn die Ausgabe schon online ist.

1. **GitHub-Token** (fine-grained) unter <https://github.com/settings/personal-access-tokens/new>:
   nur Repository `xteink-zeitung`, Berechtigung *Actions: Read and write*, sonst nichts.
2. **Cronjob bei cron-job.org**:
   - URL: `https://api.github.com/repos/<DEIN-NAME>/xteink-zeitung/actions/workflows/zeitung.yml/dispatches`
   - Zeitplan: täglich 06:35, Zeitzone Europe/Berlin
   - Methode: `POST`, Body: `{"ref":"main"}`
   - Header: `Accept: application/vnd.github+json`, `Authorization: Bearer <TOKEN>`,
     `X-GitHub-Api-Version: 2022-11-28`
   - Erfolgreiche Antwort: HTTP `204`
3. **Zweiter Cronjob als Ersatz** (gleiche Einstellungen), täglich **07:20**, aber mit Body
   `{"ref":"main","inputs":{"modus":"nur-wenn-fehlt"}}` – baut nur, wenn die Ausgabe noch fehlt.

Jeder Lauf prüft am Ende, ob die heutige EPUB öffentlich abrufbar ist; sonst schlägt er fehl und
GitHub schickt eine E-Mail.

## Anpassen

Oben in `zeitung.py`:

| Einstellung | Bedeutung |
|---|---|
| `ZEITFENSTER_STUNDEN` | wie weit zurück Artikel gesammelt werden |
| `BILDER`, `MAX_BILDER`, `BILD_BREITE` | Bilder an/aus, Anzahl, Breite (als Graustufen-JPEG) |
| `AUSGABEN_BEHALTEN` | wie viele Tage im Katalog bleiben |
| `ZEITUNGSNAME` | Name im Zeitungskopf, auf dem Cover und im Katalog |
| `*_FEED` | Feed-Adressen |

Uhrzeit ändern: `cron` in `.github/workflows/zeitung.yml` (Angabe in UTC).

Lokal testen:
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python zeitung.py --out site
```

## Hinweis

Die Inhalte gehören den jeweiligen Verlagen. Das Projekt ist nur für den eigenen Gebrauch gedacht. Die Seite ist zwar nicht verlinkt und per `robots.txt` für Suchmaschinen gesperrt, aber jeder, der die URL kennt, kann sie abrufen. Gib den geheimen Pfad deshalb nicht weiter.
