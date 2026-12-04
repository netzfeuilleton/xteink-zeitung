# Jannis’ Morgenlinks – Morgenzeitung für den Xteink X4 (CrossPoint)

Jeden Morgen um 06:35 Uhr (angestoßen von cron-job.org) baut GitHub Actions ein EPUB aus

- **Deine Links** (optional): in Instapaper gespeicherte Artikel, ganz vorne in der Ausgabe
- **turi2**: alle Newsletter seit der letzten Ausgabe (Abend von gestern und Morgen von heute)
- **FAZ Feuilleton**: alle Artikel der letzten 24 h; freie Artikel im Volltext, F+-Artikel nur als Anriss
- **The Verge**: der komplette Feed der letzten 24 h, Volltext (ohne Deal-Artikel)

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

## Start über cron-job.org

Die Zeitung wird ausschließlich von außen angestoßen – GitHub hat keinen eigenen Zeitplan
(der war unzuverlässig: Läufe kamen Stunden zu spät oder gar nicht). Ein Anstoß löst die ganze
Kette aus: **bauen → veröffentlichen → Erfolgskontrolle**.

- Werktags wartet der Lauf bis zu 30 Minuten auf „turi2 am Morgen“ von heute.
- Schlägt ein Schritt fehl, stößt der Lauf am Ende **genau eine Wiederholung** an, die nur baut,
  wenn die Ausgabe noch nicht online ist. GitHub schickt bei Fehlschlägen eine E-Mail.

Einrichtung:

1. **GitHub-Token** (fine-grained) unter <https://github.com/settings/personal-access-tokens/new>:
   nur Repository `xteink-zeitung`, Berechtigung *Actions: Read and write*, sonst nichts.
2. **Cronjob bei cron-job.org**:
   - URL: `https://api.github.com/repos/<DEIN-NAME>/xteink-zeitung/actions/workflows/zeitung.yml/dispatches`
   - Zeitplan: täglich 06:35, Zeitzone Europe/Berlin
   - Methode: `POST`, Body: `{"ref":"main"}`
   - Header: `Accept: application/vnd.github+json`, `Authorization: Bearer <TOKEN>`,
     `X-GitHub-Api-Version: 2022-11-28`
   - Erfolgreiche Antwort: HTTP `204`

## Deine Links (Instapaper)

1. In Instapaper im Browser die Leseliste oder einen Ordner öffnen → Menü *Download* → **RSS** → Adresse kopieren.
2. Als Secret hinterlegen (die Adresse enthält einen persönlichen Schlüssel): `gh secret set LINKS_FEED`

Jeder Link erscheint einmal, spätestens drei Tage nach dem Speichern. Bezahlartikel erscheinen nur als Anriss.
Ohne das Secret entfällt die Rubrik.

## Anpassen

Oben in `zeitung.py`:

| Einstellung | Bedeutung |
|---|---|
| `ZEITFENSTER_STUNDEN` | wie weit zurück Artikel gesammelt werden |
| `BILDER`, `MAX_BILDER`, `BILD_BREITE` | Bilder an/aus, Anzahl, Breite (als Graustufen-JPEG) |
| `AUSGABEN_BEHALTEN` | wie viele Tage im Katalog bleiben |
| `ZEITUNGSNAME` | Name im Zeitungskopf, auf dem Cover und im Katalog |
| `*_FEED` | Feed-Adressen |

Uhrzeit ändern: im Cronjob bei cron-job.org.

Lokal testen:
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python zeitung.py --out site
```

## Hinweis

Die Inhalte gehören den jeweiligen Verlagen. Das Projekt ist nur für den eigenen Gebrauch gedacht. Die Seite ist zwar nicht verlinkt und per `robots.txt` für Suchmaschinen gesperrt, aber jeder, der die URL kennt, kann sie abrufen. Gib den geheimen Pfad deshalb nicht weiter.
