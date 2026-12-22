#!/usr/bin/env python3
"""Morgenzeitung für den Xteink X4 (CrossPoint).

Baut aus turi2, The Verge und dem FAZ-Feuilleton ein EPUB und einen
OPDS-Katalog, den der OPDS-Browser von CrossPoint lesen kann.

Aufruf:  python zeitung.py --out site [--base-url https://…/geheimer-pfad/]
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import io
import json
import os
import re
import sys
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import feedparser
import requests
import trafilatura
from ebooklib import epub
from lxml import etree
from lxml import html as lhtml
from PIL import Image, ImageFilter, ImageOps

# --------------------------------------------------------------------------
# Einstellungen
# --------------------------------------------------------------------------
ZEITUNGSNAME = "Jannis’ Morgenlinks"
TZ = ZoneInfo("Europe/Berlin")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"

TURI2_FEED = "https://www.turi2.de/feed/"
VERGE_FEED = "https://www.theverge.com/rss/partner/subscriber-only-full-feed/rss.xml"
FAZ_FEED = "https://www.faz.net/rss/aktuell/feuilleton/"

LINKS_NAME = "Deine Links"    # selbst gespeicherte Artikel; Feed-Adresse kommt aus der Umgebung (LINKS_FEED)
LINKS_TAGE = 3                # so lange nach dem Speichern darf ein Link noch erscheinen (< AUSGABEN_BEHALTEN)
MAX_LINKS = 20                # Obergrenze pro Ausgabe

ZEITFENSTER_STUNDEN = 26      # Artikel der letzten ~24 h (+ Puffer)
BILDER = True                 # Bilder einbetten (Graustufen-JPEG)
BILD_BREITE = 480             # Displaybreite des X4
MAX_BILDER = 150             # Obergrenze pro Ausgabe, hält das EPUB klein
AUSGABEN_BEHALTEN = 7         # so viele Tage bleiben im Katalog
TURI2_WARTEN_MINUTEN = 30     # werktags so lange auf „turi2 am Morgen“ von heute warten
TURI2_PRUEF_ABSTAND = 120     # Sekunden zwischen zwei Abrufen beim Warten

WOCHENTAGE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
MONATE = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August",
          "September", "Oktober", "November", "Dezember"]

ERLAUBTE_TAGS = {"p", "h2", "h3", "h4", "ul", "ol", "li", "blockquote", "em", "strong",
                 "b", "i", "a", "br", "img", "figure", "figcaption", "hr", "sup", "sub"}
WEG_MIT_INHALT = {"script", "style", "iframe", "noscript", "form", "button", "svg",
                  "video", "audio", "object", "embed", "input", "select", "head", "title", "meta"}
# Container (z. B. Newsletter-Tabellen) werden entpackt: ohne Block-Kinder → <p>, sonst nur Tag weg
CONTAINER = {"div", "td", "th", "section", "article", "center", "span_block"}
BLOCK = {"p", "h2", "h3", "h4", "ul", "ol", "blockquote", "figure", "hr", "div", "td", "th",
         "table", "tr", "tbody", "thead", "section", "article", "center", "img"}

# Die FAZ weist Skripte ab, die sich als Browser ausgeben, offen benannte Feed-Programme aber nicht.
UA_OFFEN = "xteink-zeitung/1.0 (privater RSS-Reader)"


class Sitzung(requests.Session):
    def request(self, method, url, **kw):
        if f".{urlsplit(url).hostname or ''}".endswith(".faz.net"):
            kw["headers"] = {**(kw.get("headers") or {}), "User-Agent": UA_OFFEN}
        return super().request(method, url, **kw)


session = Sitzung()
session.headers["User-Agent"] = UA


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# Datenmodell
# --------------------------------------------------------------------------
@dataclass
class Artikel:
    titel: str
    html: str
    autor: str = ""
    link: str = ""
    zeit: dt.datetime | None = None
    hinweis: str = ""
    teaser: str = ""          # Klartext für die Titelseite
    bild: str = ""            # EPUB-Pfad des Aufmacherbilds


@dataclass
class Ressort:
    name: str
    artikel: list[Artikel] = field(default_factory=list)
    highlight: Artikel | None = None   # Empfehlung für die Titelseite


def klartext(h: str, maxlen: int = 0) -> str:
    t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", h or ""))).strip()
    if maxlen and len(t) > maxlen:
        t = t[:maxlen].rsplit(" ", 1)[0].rstrip(",;:–-") + " …"
    return t


BILDNACHWEIS = re.compile(r"\|\s*(Photo|Image|Screenshot|Illustration|Foto|Bild)\b|^(Photo|Image|Foto|Bild)( by)?:", re.I)


def teaser_aus_html(h: str, maxlen: int = 260) -> str:
    """Erste echte Absätze als Klartext – ohne Bildunterschriften und Nachweise."""
    teile = []
    for absatz in re.findall(r"<p>(.*?)</p>", h or "", re.S):
        t = klartext(absatz)
        if len(t) < 40 or BILDNACHWEIS.search(t):
            continue
        teile.append(t)
        if sum(map(len, teile)) >= maxlen:
            break
    return klartext(" ".join(teile), maxlen)


def erstes_bild(h: str) -> str:
    m = re.search(r'<img[^>]+src="([^"]+)"', h or "")
    return m.group(1) if m else ""


# --------------------------------------------------------------------------
# HTML aufräumen
# --------------------------------------------------------------------------
class Bilder:
    """Lädt Bilder, wandelt sie in kleine Graustufen-JPEGs und merkt sie fürs EPUB."""

    def __init__(self):
        self.items: list[epub.EpubItem] = []
        self.cache: dict[str, str] = {}
        self.pil: dict[str, Image.Image] = {}   # für das Titelbild (Cover)
        self.groesse: dict[str, tuple[int, int]] = {}
        self.leise = False                      # True: keine Adressen ins (öffentliche) Log schreiben

    def hole(self, url: str, pflicht: bool = False) -> str | None:
        """pflicht=True: Aufmacherbild eines Artikels, zählt nicht gegen MAX_BILDER."""
        if not BILDER or not url or url.startswith("data:"):
            return None
        if url in self.cache:
            return self.cache[url]
        if len(self.items) >= MAX_BILDER and not pflicht:
            return None
        try:
            r = session.get(url, timeout=20)
            r.raise_for_status()
            img = graustufen(Image.open(io.BytesIO(r.content)))
            if img.width < 120 or img.height < 80:   # Icons, Tracking-Pixel
                return None
            if img.width > BILD_BREITE:
                img = img.resize((BILD_BREITE, round(img.height * BILD_BREITE / img.width)), Image.LANCZOS)
            img = schaerfen(img)
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=60, optimize=True, progressive=False)
        except Exception as e:  # noqa: BLE001
            if not self.leise:
                log("  Bild übersprungen:", url[:80], e)
            return None
        name = "img/" + hashlib.sha1(url.encode()).hexdigest()[:16] + ".jpg"
        self.items.append(epub.EpubItem(uid=name.replace("/", "_"), file_name=name,
                                        media_type="image/jpeg", content=buf.getvalue()))
        self.cache[url] = name
        self.pil[name] = img
        self.groesse[name] = img.size
        return name


def graustufen(img: Image.Image) -> Image.Image:
    """Farbbild → Graustufen fürs E-Ink-Display: Drehung aus den EXIF-Daten, Transparenz auf Weiß
    (sonst wird sie schwarz), Kontrast auf den vollen Tonwertumfang, Mitteltöne etwas heller –
    E-Ink stellt dunkle Töne kaum unterscheidbar dar."""
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        img = img.convert("RGBA")
        weiss = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(weiss, img)
    img = ImageOps.autocontrast(img.convert("L"), cutoff=(1, 0.5))
    return img.point([round(255 * (v / 255) ** 0.8) for v in range(256)])


def schaerfen(img: Image.Image) -> Image.Image:
    return img.filter(ImageFilter.UnsharpMask(radius=1.2, percent=70, threshold=2))


def bereinige(roh: str, basis: str, bilder: Bilder) -> str:
    """Reduziert beliebiges Feed-HTML auf einfaches, sauberes XHTML."""
    if not roh or not roh.strip():
        return ""
    doc = lhtml.fragment_fromstring(roh, create_parent="div")

    for el in list(doc.iter()):
        if not isinstance(el.tag, str):          # Kommentare etc.
            el.drop_tree()
            continue
    for el in list(doc.iter()):
        if not isinstance(el.tag, str) or el is doc:
            continue
        tag = el.tag.lower()
        if tag in WEG_MIT_INHALT:
            el.drop_tree()
        elif tag == "h1":
            el.tag = "h2"
        elif tag in ("h5", "h6"):
            el.tag = "h4"

    # Container von innen nach außen auflösen
    for el in reversed(list(doc.iter())):
        if el is doc or not isinstance(el.tag, str):
            continue
        if el.tag.lower() in CONTAINER:
            hat_block = any(isinstance(k.tag, str) and k.tag.lower() in BLOCK for k in el)
            if hat_block or not (el.text_content() or "").strip():
                if el.tail and el.tail.strip():
                    el.tail = " " + el.tail
                el.drop_tag()
            else:
                el.tag = "p"

    erstes = True
    for el in list(doc.iter()):
        if el is doc or not isinstance(el.tag, str):
            continue
        tag = el.tag.lower()
        if tag == "img":
            src = el.get("src") or el.get("data-src") or ""
            if not src and el.get("srcset"):
                src = el.get("srcset").split(",")[0].split()[0]
            pfad = bilder.hole(urljoin(basis, src), pflicht=erstes) if src else None
            alt = el.get("alt", "")
            el.attrib.clear()
            if pfad:
                erstes = False
                el.set("src", pfad)
                el.set("alt", alt)
                w, h = bilder.groesse.get(pfad, (0, 0))
                if w and h:
                    el.set("width", str(w))
                    el.set("height", str(h))
            else:
                el.drop_tree()
            continue
        if tag == "a":
            href = el.get("href", "")
            el.attrib.clear()
            if href.startswith("http"):
                el.set("href", href)
            continue
        if tag not in ERLAUBTE_TAGS:
            el.drop_tag()        # Tag weg, Inhalt bleibt
            continue
        el.attrib.clear()

    # leere Absätze/Figuren entfernen, verschachtelte <p> glätten
    for el in list(doc.iter("p", "figure", "li", "blockquote")):
        if not (el.text_content() or "").strip() and el.find(".//img") is None:
            el.drop_tree()
    for el in list(doc.iter("p")):
        if el.getparent() is not None and el.getparent().tag == "p":
            el.drop_tag()

    # loser Text direkt im Wurzelelement → in <p> packen
    if doc.text and doc.text.strip():
        p = etree.Element("p")
        p.text = doc.text
        doc.text = None
        doc.insert(0, p)
    for k in list(doc):
        if k.tail and k.tail.strip():
            p = etree.Element("p")
            p.text = k.tail
            k.tail = None
            k.addnext(p)

    return "".join(etree.tostring(k, encoding="unicode", method="xml") for k in doc)


def zeit_aus(entry) -> dt.datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            return dt.datetime(*t[:6], tzinfo=dt.timezone.utc)
    return None


def ist_frisch(t: dt.datetime | None, jetzt: dt.datetime) -> bool:
    return t is None or (jetzt - t) <= dt.timedelta(hours=ZEITFENSTER_STUNDEN)


# Titel aller Artikel aus früheren Ausgaben – was dort stand, erscheint nicht noch einmal
SCHON_GEDRUCKT: set[str] = set()
LINKS_GEDRUCKT: set[str] = set()      # nur die Rubrik „Deine Links“


def titel_norm(t: str) -> str:
    return " ".join(html.unescape(t).split())


def merke_gedruckte_artikel(out: Path, heute: dt.date) -> None:
    """Liest die Titel aus den Inhaltsverzeichnissen früherer Ausgaben. Die heutige zählt nicht mit,
    sonst wäre sie bei einem Neubau am selben Tag leer."""
    for p in out.glob("zeitung-*.epub"):
        if p.stem.removeprefix("zeitung-") >= heute.isoformat():
            continue
        try:
            with zipfile.ZipFile(p) as z:
                inhalt = z.read("EPUB/inhalt.xhtml").decode("utf-8")
        except (OSError, KeyError, zipfile.BadZipFile) as e:
            log(f"  {p.name} nicht lesbar, kein Abgleich damit:", e)
            continue
        SCHON_GEDRUCKT.update(titel_norm(t) for t in
                              re.findall(r"""<a href=["']r\d+a\d+\.xhtml["']>([^<]+)</a>""", inhalt))
        links = re.search(rf"""<a href=["'](r\d+)\.xhtml["']>{LINKS_NAME.upper()}</a>""", inhalt)
        if links:
            LINKS_GEDRUCKT.update(titel_norm(t) for t in re.findall(
                rf"""<a href=["']{links.group(1)}a\d+\.xhtml["']>([^<]+)</a>""", inhalt))


def ist_neu(e, jetzt: dt.datetime) -> bool:
    """Aus dem Zeitfenster und noch in keiner früheren Ausgabe."""
    return ist_frisch(zeit_aus(e), jetzt) and titel_norm(e.title) not in SCHON_GEDRUCKT


# --------------------------------------------------------------------------
# Quellen
# --------------------------------------------------------------------------
def lade_feed(url: str, cache_umgehen: bool = False):
    """Lädt einen Feed. cache_umgehen=True hängt einen Zeitstempel an: turi2 liegt hinter Cloudflare,
    das den Feed bis zu 4 h zwischenspeichert – sonst fehlte morgens „turi2 am Morgen“.
    (Nicht für alle Feeds: The Verge antwortet auf Parameter mit 404.)"""
    if cache_umgehen:
        frisch = f"{url}{'&' if '?' in url else '?'}nocache={int(dt.datetime.now().timestamp())}"
        try:
            r = session.get(frisch, timeout=30, headers={"Cache-Control": "no-cache"})
            r.raise_for_status()
            return feedparser.parse(r.content)
        except requests.RequestException as e:
            log("  frischer Abruf fehlgeschlagen, nehme normale Adresse:", e)
    r = session.get(url, timeout=30)
    r.raise_for_status()
    return feedparser.parse(r.content)


def pruefe_feed(feed) -> None:
    """Manche Seiten antworten mit Status 200 und einer Bot-Prüfseite. Ohne diese Kontrolle sähe das
    aus wie ein Tag ohne Artikel; so meldet main() die fehlende Quelle als Warnung."""
    if not feed.version:
        raise ValueError("Antwort ist kein RSS-Feed (Bot-Schutz?)")


def ohne_turi2_werbung(h: str) -> str:
    """Entfernt „– Anzeige –“-Blöcke (Marker, Bild, Werbetext) und den Abo-/Werbe-Footer."""
    doc = lhtml.fragment_fromstring(f"<div>{h}</div>")
    kinder = list(doc)
    i = 0
    while i < len(kinder):
        k = kinder[i]
        text = (k.text_content() or "").strip()
        if text.startswith("Du willst in unserem Newsletter werben"):
            for rest in kinder[i:]:
                doc.remove(rest)
            break
        if re.fullmatch(r"–\s*Anzeige\s*–", text):
            doc.remove(k)
            i += 1
            # alles bis einschließlich des ersten Elements mit Text (der Werbetext) entfernen,
            # aber nie eine Rubrik-Überschrift wie „– NEWS –“
            while i < len(kinder):
                k = kinder[i]
                t = (k.text_content() or "").strip()
                if k.tag in ("h2", "h3") or re.fullmatch(r"–\s*[A-ZÄÖÜ ]+\s*–", t):
                    break
                doc.remove(k)
                i += 1
                if t:
                    break
            continue
        i += 1
    return "".join(etree.tostring(k, encoding="unicode", method="xml") for k in doc)


def turi2_newsletter(feed) -> list:
    return [e for e in feed.entries
            if any(t.get("term", "").lower() == "newsletter" for t in e.get("tags", []))
            and e.title.lower().startswith("turi2 am")]   # keine „Anzeige: …“-Beiträge


def turi2_newsletter_abwarten(jetzt: dt.datetime) -> list:
    """Werktags auf „turi2 am Morgen“ von heute warten (max. TURI2_WARTEN_MINUTEN), dann nehmen, was da ist."""
    heute = jetzt.astimezone(TZ).date()
    werktag = heute.weekday() < 5

    def morgen_von_heute(liste):
        return any("am morgen" in e.title.lower() and zeit_aus(e)
                   and zeit_aus(e).astimezone(TZ).date() == heute for e in liste)

    ende = time.monotonic() + TURI2_WARTEN_MINUTEN * 60
    while True:
        newsletter = turi2_newsletter(lade_feed(TURI2_FEED, cache_umgehen=True))
        if not werktag or morgen_von_heute(newsletter):
            return newsletter
        if time.monotonic() >= ende:
            log(f"turi2: „am Morgen“ von heute nach {TURI2_WARTEN_MINUTEN} min noch nicht da – erscheint ohne.")
            print("::warning::turi2 am Morgen von heute war nach der Wartezeit noch nicht im Feed.", flush=True)
            return newsletter
        log(f"turi2: „am Morgen“ von heute noch nicht im Feed – neuer Versuch in {TURI2_PRUEF_ABSTAND} s")
        time.sleep(TURI2_PRUEF_ABSTAND)


def turi2(bilder: Bilder, jetzt: dt.datetime) -> Ressort:
    """turi2-Newsletter seit der letzten Ausgabe (am Abend + am Morgen)."""
    res = Ressort("turi2")
    newsletter = turi2_newsletter_abwarten(jetzt)
    if not newsletter:
        log("turi2: kein Newsletter im Feed gefunden")
        return res
    auswahl = [e for e in newsletter if ist_neu(e, jetzt)]
    if not auswahl:                      # z. B. sonntags
        log("turi2: kein neuer Newsletter seit der letzten Ausgabe")
        return res
    for e in auswahl:
        inhalt = e.content[0].value if e.get("content") else e.get("summary", "")
        res.artikel.append(Artikel(titel=html.unescape(e.title),
                                   html=ohne_turi2_werbung(bereinige(inhalt, e.link, bilder)),
                                   autor=e.get("author", ""), link=e.link, zeit=zeit_aus(e)))
        log(f"turi2: {e.title}")
    res.highlight = turi2_highlight(res.artikel[0])
    return res


def turi2_highlight(a: Artikel) -> Artikel:
    """Titelseiten-Meldung: Top-Thema des neuesten Newsletters mit seinem Bild, dazu die +++-Übersicht."""
    doc = lhtml.fragment_fromstring(f"<div>{a.html}</div>")
    kinder = list(doc)
    ueberblick = next((klartext(etree.tostring(k, encoding="unicode")) for k in kinder
                       if "+++" in (k.text_content() or "")), "")
    titel, bild, text_teaser = a.titel, "", ""
    for i, k in enumerate(kinder):
        text = (k.text_content() or "").strip()
        if (k.tag in ("h2", "h3") and not text.startswith("–")) or (k.tag == "p" and len(text) > 300):
            if k.tag == "p":
                # „Kein Match: … Joyn. Medienkonzern …“ → erster Satz = Titel, Rest = Teaser
                teile = re.split(r"(?<=[.!?])\s", text, maxsplit=1)
                titel = teile[0]
                text_teaser = teile[1] if len(teile) > 1 else ""
            else:
                titel = text
                folgend = next((kk for kk in kinder[i + 1:] if kk.tag == "p" and len((kk.text_content() or "").strip()) > 80), None)
                text_teaser = (folgend.text_content() or "").strip() if folgend is not None else ""
            for vorher in reversed(kinder[max(0, i - 2):i]):
                src = erstes_bild(etree.tostring(vorher, encoding="unicode"))
                if src:
                    bild = src
                    break
            break
    return Artikel(titel=klartext(titel, 140), html="", link=a.link, zeit=a.zeit,
                   teaser=klartext(text_teaser or ueberblick.replace("+++", " · ").strip(" ·"), 260), bild=bild)


DEAL_TITEL = re.compile(
    r"\bdeals\b|\bdiscount|\bon sale\b|% off|percent off|\$\d[\d,.]* off|"
    r"lowest price|\bbargain|\bcheaper than ever|\bfor less than \$|\bdown to \$|\bjust \$\d",
    re.I)
# Verge-Schlagwörter stammen aus dem URL-Slug; „deal“ allein wäre zu riskant (Firmen-Deals)
DEAL_TAGS = {"deals", "sale"}


def ist_deal(e) -> bool:
    """Kauftipp-/Rabatt-Artikel von The Verge erkennen (meist US-only)."""
    tags = {t.get("term", "").lower() for t in e.get("tags", [])}
    return bool(DEAL_TITEL.search(e.title)) or bool(tags & DEAL_TAGS)


def verge(bilder: Bilder, jetzt: dt.datetime) -> Ressort:
    res = Ressort("The Verge")
    feed = lade_feed(VERGE_FEED)
    pruefe_feed(feed)
    aussortiert = 0
    for e in feed.entries:
        t = zeit_aus(e)
        if not ist_neu(e, jetzt):
            continue
        if ist_deal(e):
            aussortiert += 1
            continue
        inhalt = e.content[0].value if e.get("content") else e.get("summary", "")
        res.artikel.append(Artikel(titel=html.unescape(e.title), html=bereinige(inhalt, e.link, bilder),
                                   autor=e.get("author", ""), link=e.link, zeit=t))
    log(f"The Verge: {len(res.artikel)} Artikel ({aussortiert} Deal-Artikel aussortiert)")
    return res


def faz_feuilleton(bilder: Bilder, jetzt: dt.datetime) -> Ressort:
    res = Ressort("FAZ Feuilleton")
    feed = lade_feed(FAZ_FEED)
    pruefe_feed(feed)
    for e in feed.entries:
        t = zeit_aus(e)
        if not ist_neu(e, jetzt):
            continue
        anriss = e.content[0].value if e.get("content") else e.get("summary", "")
        hinweis, inhalt = "", ""
        try:
            seite = session.get(e.link, timeout=30).text
            frei = re.search(r'"isAccessibleForFree"\s*:\s*"?(true|false)', seite)
            if frei and frei.group(1) == "false":
                hinweis = "F+ – Bezahlartikel, hier nur der Anriss."
            else:
                inhalt = trafilatura.extract(seite, output_format="html", include_images=False,
                                             include_links=False, include_tables=False) or ""
                inhalt = re.sub(r"</?(html|body)[^>]*>", "", inhalt)
                # trafilatura liefert die Überschrift noch einmal mit – die steht schon im Artikelkopf
                inhalt = re.sub(r"^\s*<h[1-3][^>]*>.*?</h[1-3]>", "", inhalt, count=1, flags=re.S)
        except Exception as ex:  # noqa: BLE001
            log("  FAZ-Artikel nicht geladen:", e.link, ex)
        if not inhalt:
            inhalt = anriss
        else:
            # Titelbild aus dem Feed voranstellen
            m = re.search(r'<img[^>]+src="([^"]+)"', anriss)
            if m:
                inhalt = f'<img src="{m.group(1)}"/>' + inhalt
        res.artikel.append(Artikel(titel=html.unescape(e.title), html=bereinige(inhalt, e.link, bilder),
                                   autor=e.get("author", ""), link=e.link, zeit=t, hinweis=hinweis,
                                   teaser=klartext(e.get("summary", ""), 300)))
    log(f"FAZ Feuilleton: {len(res.artikel)} Artikel")
    return res


def deine_links(bilder: Bilder, jetzt: dt.datetime) -> Ressort:
    """Selbst gespeicherte Artikel (Instapaper-RSS). Die Actions-Logs sind öffentlich: Hier werden
    deshalb weder Feed-Adresse noch Titel, Links oder Fehlertexte (enthalten Adressen) ausgegeben."""
    res = Ressort(LINKS_NAME)
    adresse = os.environ.get("LINKS_FEED", "").strip()
    if not adresse:
        return res
    try:
        feed = lade_feed(adresse)
    except Exception as ex:  # noqa: BLE001
        print(f"::warning::{LINKS_NAME}: Feed nicht abrufbar ({type(ex).__name__}).", flush=True)
        return res
    if not feed.version:         # z. B. die Instapaper-Webseite statt eines Feeds
        print(f"::warning::{LINKS_NAME}: Unter der Adresse in LINKS_FEED liegt kein RSS-Feed.", flush=True)
        return res

    neu = []
    for e in feed.entries:
        t = zeit_aus(e)
        titel = e.get("title") or e.get("link", "")
        if e.get("link") and titel_norm(titel) not in LINKS_GEDRUCKT \
                and (t is None or jetzt - t <= dt.timedelta(days=LINKS_TAGE)):
            neu.append((e, titel, t))

    bilder.leise = True
    try:
        for e, titel, t in neu[:MAX_LINKS]:
            res.artikel.append(link_artikel(e, html.unescape(titel), t, bilder))
    finally:
        bilder.leise = False
    ohne = sum(1 for a in res.artikel if a.hinweis)
    log(f"{LINKS_NAME}: {len(res.artikel)} von {len(feed.entries)} Einträgen neu ({ohne} ohne Volltext)")
    return res


def link_artikel(e, titel: str, t: dt.datetime | None, bilder: Bilder) -> Artikel:
    """Volltext der verlinkten Seite; bei Bezahlartikeln oder Fehlern nur der Anriss."""
    inhalt, hinweis, autor = "", "Volltext nicht abrufbar, hier nur der Anriss.", ""
    anriss = html.escape(klartext(e.get("summary", "")))
    try:
        r = session.get(e.link, timeout=30)
        r.raise_for_status()
        if "html" in r.headers.get("Content-Type", ""):
            meta = trafilatura.extract_metadata(r.content)
            if meta:
                autor = " · ".join(x for x in (meta.author, meta.sitename) if x)
                anriss = anriss or html.escape(meta.description or "")
            if re.search(rb'"isAccessibleForFree"\s*:\s*"?false', r.content, re.I):
                hinweis = "Bezahlartikel, hier nur der Anriss."
            else:
                text = trafilatura.extract(r.content, output_format="html", include_images=False,
                                           include_links=False, include_tables=False) or ""
                text = re.sub(r"</?(html|body)[^>]*>", "", text)
                text = re.sub(r"^\s*<h[1-3][^>]*>.*?</h[1-3]>", "", text, count=1, flags=re.S)
                if len(klartext(text)) > 200:
                    inhalt, hinweis = text, ""
            if meta and meta.image:
                inhalt = f'<img src="{html.escape(meta.image)}"/>' + (inhalt or f"<p>{anriss}</p>")
    except Exception:  # noqa: BLE001 – Fehlertext enthält die Adresse, daher nicht loggen
        pass
    inhalt = inhalt or f"<p>{anriss}</p>"
    inhalt += f'<p><a href="{html.escape(e.link)}">Zum Original</a></p>'
    return Artikel(titel=titel, html=bereinige(inhalt, e.link, bilder), autor=autor, link=e.link,
                   zeit=t, hinweis=hinweis)


# --------------------------------------------------------------------------
# EPUB
# --------------------------------------------------------------------------
# CrossPoint kann: Rahmen (solid/double/dotted/dashed), helle Hintergründe, Schriftgrößen,
# fett/kursiv, Ausrichtung, Abstände, Bildbreite in %, Seitenumbrüche.
CSS = """
body { font-family: serif; line-height: 1.4; margin: 0 0.3em; }
h1 { font-size: 1.6em; text-align: center; margin: 0.4em 0 0.2em; }
h2 { font-size: 1.25em; margin: 0.3em 0 0.2em; }
h3, h4 { font-size: 1.05em; margin: 0.8em 0 0.2em; }
p { margin: 0 0 0.6em; text-align: left; }
img { display: block; max-width: 100%; height: auto; margin: 0.5em auto; }
blockquote { margin: 0.5em 1em; font-style: italic; }
a { text-decoration: none; color: #000; }

/* Titelseite */
.kopfzeile { font-size: 0.7em; text-align: center; border-top: 3px double #000;
             border-bottom: 1px solid #000; padding: 0.2em 0; margin: 0; }
.zeitungsname { font-size: 2.2em; font-weight: bold; text-align: center; line-height: 1.1;
                margin: 0.25em 0 0.05em; }
.unterzeile { font-size: 0.75em; font-style: italic; text-align: center; border-bottom: 3px double #000;
              padding-bottom: 0.3em; margin: 0 0 0.6em; }
.rubrik { font-size: 0.7em; font-weight: bold; margin: 0.2em 0 0.1em; }
.aufmacher h2 { font-size: 1.4em; line-height: 1.2; margin: 0.15em 0 0.3em; }
.aufmacher img, .meldung img { width: 100%; height: auto; margin: 0.3em 0; }
.teaser { font-size: 0.95em; margin-bottom: 0.3em; }
.mehr { font-size: 0.75em; font-style: italic; text-align: right; margin: 0; }
.meldung { border-top: 1px solid #000; padding-top: 0.4em; margin-top: 0.7em; }
.meldung h3 { font-size: 1.1em; line-height: 1.2; margin: 0.1em 0 0.25em; }
.fuss { font-size: 0.7em; text-align: center; border-top: 3px double #000; padding-top: 0.3em;
        margin-top: 1em; }

/* Inhaltsverzeichnis */
.inhalt-titel { font-size: 1.3em; font-weight: bold; text-align: center; border-bottom: 3px double #000;
                padding-bottom: 0.2em; margin: 0.3em 0 0.6em; }
.toc-ressort { font-size: 0.8em; font-weight: bold; border-bottom: 1px solid #000; margin: 0.9em 0 0.3em; }
.toc { font-size: 0.9em; margin: 0 0 0.35em; }

/* Ressort-Trenner und Artikel */
.ressort { font-size: 1.8em; font-weight: bold; text-align: center; border-top: 3px double #000;
           border-bottom: 3px double #000; padding: 0.3em 0; margin: 4em 0 0.4em; }
.ressort-info { font-size: 0.85em; font-style: italic; text-align: center; }
.meta { font-size: 0.8em; font-style: italic; border-bottom: 1px solid #000; padding-bottom: 0.3em;
        margin-bottom: 0.8em; }
.hinweis { font-size: 0.85em; font-weight: bold; border: 1px solid #000; padding: 0.3em; }
"""


def datum_lang(d: dt.date) -> str:
    return f"{WOCHENTAGE[d.weekday()]}, {d.day}. {MONATE[d.month - 1]} {d.year}"


def seite(titel: str, body: str, datei: str, css: epub.EpubItem) -> epub.EpubHtml:
    s = epub.EpubHtml(title=titel, file_name=datei, lang="de")
    s.content = f"<html><head><title>{html.escape(titel)}</title></head><body>{body}</body></html>"
    s.add_item(css)
    return s


def zuschnitt(bilder: Bilder, pfad: str, breite: int, hoehe: int) -> str:
    """Mittiger Querformat-Ausschnitt eines schon geladenen Bilds (für Titelseite und Cover)."""
    name = pfad.replace(".jpg", f"-{breite}x{hoehe}.jpg")
    if name in bilder.pil:
        return name
    img = bilder.pil.get(pfad)
    if img is None:
        return ""
    ziel = breite / hoehe
    if img.width / img.height > ziel:      # zu breit → seitlich beschneiden
        w = round(img.height * ziel)
        box = ((img.width - w) // 2, 0, (img.width + w) // 2, img.height)
    else:                                   # zu hoch → oben/unten (eher oben behalten)
        h = round(img.width / ziel)
        oben = (img.height - h) // 3
        box = (0, oben, img.width, oben + h)
    neu = schaerfen(img.crop(box).resize((breite, hoehe), Image.LANCZOS))
    buf = io.BytesIO()
    neu.save(buf, "JPEG", quality=70)
    bilder.items.append(epub.EpubItem(uid=name.replace("/", "_"), file_name=name,
                                      media_type="image/jpeg", content=buf.getvalue()))
    bilder.pil[name] = neu
    bilder.groesse[name] = neu.size
    return name


def waehle_highlights(ressorts: list[Ressort]) -> None:
    for r in ressorts:
        if r.highlight or not r.artikel:
            continue
        mit_bild = [a for a in r.artikel if a.bild] or r.artikel
        if r.name.startswith("FAZ"):
            r.highlight = mit_bild[0]                                # Aufmacher = erster Artikel im Feed
        else:
            r.highlight = max(mit_bild, key=lambda a: len(a.html))   # der ausführlichste Text


# ---------- Cover (480×800, erscheint in der Bibliothek und im OPDS-Browser) ----------
SCHRIFTEN = {   # eine Familie durchgehend: Georgia (Mac), sonst Liberation Serif, sonst DejaVu
    "fett": ["Georgia Bold.ttf", "LiberationSerif-Bold.ttf", "DejaVuSerif-Bold.ttf"],
    "normal": ["Georgia.ttf", "LiberationSerif-Regular.ttf", "DejaVuSerif.ttf"],
    "kursiv": ["Georgia Italic.ttf", "LiberationSerif-Italic.ttf", "DejaVuSerif-Italic.ttf"],
}
SCHRIFT_ORDNER = ["/usr/share/fonts", "/System/Library/Fonts", "/Library/Fonts"]
_schrift_cache: dict = {}
_schrift_gemeldet: set = set()


PRUEFZEICHEN = "äöüÄÖÜß’„“–€"


def hat_alle_zeichen(font) -> bool:
    """Fehlende Zeichen zeichnet eine Schrift als dasselbe Ersatzkästchen – das erkennen wir hier."""
    def maske(z):
        m = font.getmask(z)
        return m.size, bytes(m)
    leer = maske("\U000F0000")       # Zeichen aus der Private Use Area → garantiert Ersatzkästchen
    return all(maske(z) != leer for z in PRUEFZEICHEN)


def schrift(art: str, groesse: int):
    from PIL import ImageFont
    key = (art, groesse)
    if key in _schrift_cache:
        return _schrift_cache[key]
    font = None
    for muster in SCHRIFTEN[art]:
        for ordner in SCHRIFT_ORDNER:
            if font or not Path(ordner).exists():
                continue
            for f in sorted(Path(ordner).rglob(muster)):
                try:
                    kandidat = ImageFont.truetype(str(f), groesse)
                except OSError:
                    continue
                if hat_alle_zeichen(kandidat):
                    font = kandidat
                    if art not in _schrift_gemeldet:
                        _schrift_gemeldet.add(art)
                        log(f"Schrift ({art}): {f.name}")
                    break
                if f.name not in _schrift_gemeldet:
                    _schrift_gemeldet.add(f.name)
                    log(f"Schrift {f.name} übersprungen (Umlaute fehlen)")
        if font:
            break
    _schrift_cache[key] = font or ImageFont.load_default(groesse)
    return _schrift_cache[key]


def umbrechen(draw, text: str, font, breite: int, max_zeilen: int) -> list[str]:
    zeilen, zeile = [], ""
    for wort in text.split():
        probe = f"{zeile} {wort}".strip()
        if draw.textlength(probe, font=font) <= breite or not zeile:
            zeile = probe
        else:
            zeilen.append(zeile)
            zeile = wort
    zeilen.append(zeile)
    if len(zeilen) > max_zeilen:
        zeilen = zeilen[:max_zeilen]
        zeilen[-1] = zeilen[-1].rstrip(",;:") + " …"
    return [z for z in zeilen if z]


def baue_cover(ressorts: list[Ressort], bilder: Bilder, heute: dt.date) -> bytes:
    from PIL import ImageDraw
    W, H, R = 480, 800, 22
    img = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(img)

    def linie(y, doppelt=False):
        d.line([(R, y), (W - R, y)], fill=0, width=2 if doppelt else 1)
        if doppelt:
            d.line([(R, y + 4), (W - R, y + 4)], fill=0, width=1)

    def mitte(y, text, font):
        d.text(((W - d.textlength(text, font=font)) / 2, y), text, font=font, fill=0)

    linie(18, doppelt=True)
    mitte(29, f"{datum_lang(heute)}  ·  Nr. {heute.timetuple().tm_yday}", schrift("normal", 16))
    linie(54)
    groesse = 64
    while groesse > 30 and d.textlength(ZEITUNGSNAME, font=schrift("fett", groesse)) > W - 2 * R:
        groesse -= 2
    mitte(62, ZEITUNGSNAME, schrift("fett", groesse))
    y = 62 + round(groesse * 1.15)
    mitte(y, " · ".join(r.name for r in ressorts if r.artikel), schrift("kursiv", 18))
    y += 30
    linie(y, doppelt=True)
    y += 18

    top = next((r for r in ressorts if r.name.startswith("FAZ") and r.highlight), None) \
        or next((r for r in ressorts if r.highlight), None)
    rest = [r for r in ressorts if r.highlight and r is not top]
    unten = H - 36 - 76 * len(rest)          # Platz für die Meldungen unten ist fest reserviert
    if top:
        a = top.highlight
        bildhoehe = 225 if len(rest) < 3 else 170
        pfad = zuschnitt(bilder, a.bild, W - 2 * R, bildhoehe) if a.bild else ""
        if pfad:
            img.paste(bilder.pil[pfad], (R, y))
            y += bildhoehe + 12
        d.text((R, y), top.name.upper() + " · AUFMACHER", font=schrift("fett", 14), fill=0)
        y += 22
        f = schrift("fett", 28)
        for z in umbrechen(d, a.titel, f, W - 2 * R, 3):
            d.text((R, y), z, font=f, fill=0)
            y += 33
        y += 4
        f = schrift("normal", 19)
        zeilen = umbrechen(d, a.teaser, f, W - 2 * R, 3)
        passt = max(0, (unten - 12 - y) // 24)
        if len(zeilen) > passt:               # Anriss kürzen, statt in die Meldungen zu laufen
            zeilen = umbrechen(d, a.teaser, f, W - 2 * R, passt) if passt else []
        for z in zeilen:
            d.text((R, y), z, font=f, fill=0)
            y += 24

    y = max(y + 14, unten)
    for r in rest:
        linie(y)
        d.text((R, y + 8), r.name.upper(), font=schrift("fett", 13), fill=0)
        f = schrift("normal", 18)
        for i, z in enumerate(umbrechen(d, r.highlight.titel, f, W - 2 * R, 2)):
            d.text((R, y + 28 + i * 22), z, font=f, fill=0)
        y += 76
    linie(H - 24, doppelt=True)

    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=82)
    return buf.getvalue()


# ---------- Titelseite ----------
def titelseite(ressorts: list[Ressort], dateien: dict[int, str], bilder: Bilder, heute: dt.date) -> str:
    def ziel_fuer(r: Ressort) -> str:
        h = r.highlight
        if id(h) in dateien:
            return dateien[id(h)]
        treffer = next((a for a in r.artikel if a.link == h.link), r.artikel[0])
        return dateien[id(treffer)]

    quellen = " · ".join(r.name for r in ressorts)
    teile = [
        f"<p class='kopfzeile'>{datum_lang(heute)} · Nr. {heute.timetuple().tm_yday}</p>",
        f"<p class='zeitungsname'>{html.escape(ZEITUNGSNAME)}</p>",
        f"<p class='unterzeile'>{html.escape(quellen)}</p>",
    ]
    # FAZ-Aufmacher zuerst, dann die übrigen Ressorts als Meldungen
    reihenfolge = sorted([r for r in ressorts if r.highlight], key=lambda r: not r.name.startswith("FAZ"))
    for i, r in enumerate(reihenfolge):
        a = r.highlight
        href = ziel_fuer(r)
        bild = ""
        if a.bild:
            pfad = zuschnitt(bilder, a.bild, BILD_BREITE, 270 if i == 0 else 190)
            if pfad:
                w, h = bilder.groesse[pfad]
                bild = f"<a href='{href}'><img src='{pfad}' alt='' width='{w}' height='{h}'/></a>"
        aufmacher = i == 0 and r.name.startswith("FAZ")
        rubrik = html.escape(r.name.upper() + (" · AUFMACHER" if aufmacher else ""))
        teaser = f"<p class='teaser'>{html.escape(a.teaser)}</p>" if a.teaser else ""
        mehr = f"<p class='mehr'><a href='{href}'>weiterlesen{' (F+)' if a.hinweis.startswith('F+') else ''} →</a></p>"
        if i == 0:
            teile.append(f"<div class='aufmacher'>{bild}<p class='rubrik'>{rubrik}</p>"
                         f"<h2><a href='{href}'>{html.escape(a.titel)}</a></h2>{teaser}{mehr}</div>")
        else:
            teile.append(f"<div class='meldung'><p class='rubrik'>{rubrik}</p>{bild}"
                         f"<h3><a href='{href}'>{html.escape(a.titel)}</a></h3>{teaser}{mehr}</div>")
    anzahl = sum(len(r.artikel) for r in ressorts)
    teile.append(f"<p class='fuss'><a href='inhalt.xhtml'>{anzahl} Artikel in dieser Ausgabe · zum Inhalt →</a></p>")
    return "".join(teile)


def baue_epub(ressorts: list[Ressort], bilder: Bilder, heute: dt.date, ziel: Path) -> bytes:
    buch = epub.EpubBook()
    buch.set_identifier(f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, 'xteink-zeitung-' + heute.isoformat())}")
    buch.set_title(f"{ZEITUNGSNAME} – {heute.strftime('%d.%m.%Y')}")
    buch.set_language("de")
    buch.add_author(ZEITUNGSNAME)
    buch.add_metadata("DC", "date", heute.isoformat())

    css = epub.EpubItem(uid="css", file_name="style.css", media_type="text/css", content=CSS)
    buch.add_item(css)

    ressorts = [r for r in ressorts if r.artikel]
    for r in ressorts:
        for a in r.artikel:
            a.bild = a.bild or erstes_bild(a.html)
            a.teaser = a.teaser or teaser_aus_html(a.html)
    waehle_highlights(ressorts)
    dateien = {id(a): f"r{ri}a{ai}.xhtml" for ri, r in enumerate(ressorts) for ai, a in enumerate(r.artikel)}

    cover = b""
    try:
        cover = baue_cover(ressorts, bilder, heute)
        buch.set_cover("cover.jpg", cover, create_page=False)
    except Exception as e:  # noqa: BLE001 – ohne Cover geht es auch
        log("Cover nicht erzeugt:", e)

    titel = seite("Titelseite", titelseite(ressorts, dateien, bilder, heute), "titel.xhtml", css)

    zeilen = ["<p class='inhalt-titel'>In dieser Ausgabe</p>"]
    for ri, r in enumerate(ressorts):
        zeilen.append(f"<p class='toc-ressort'><a href='r{ri}.xhtml'>{html.escape(r.name.upper())}</a></p>")
        for ai, a in enumerate(r.artikel):
            zeilen.append(f"<p class='toc'><a href='r{ri}a{ai}.xhtml'>{html.escape(a.titel)}</a>"
                          f"{' <em>(F+)</em>' if a.hinweis.startswith('F+') else ''}</p>")
    inhalt = seite("Inhalt", "".join(zeilen), "inhalt.xhtml", css)

    kapitel = [titel, inhalt]
    toc = [titel, inhalt]
    for s in kapitel:
        buch.add_item(s)

    for ri, r in enumerate(ressorts):
        trenner = seite(r.name, f"<p class='ressort'>{html.escape(r.name)}</p>"
                        f"<p class='ressort-info'>{datum_lang(heute)} · {len(r.artikel)} Artikel</p>",
                        f"r{ri}.xhtml", css)
        buch.add_item(trenner)
        kapitel.append(trenner)
        unter = []
        for ai, a in enumerate(r.artikel):
            meta = " · ".join(x for x in [
                a.autor,
                a.zeit.astimezone(TZ).strftime("%d.%m., %H:%M Uhr") if a.zeit else "",
            ] if x)
            body = f"<p class='rubrik'>{html.escape(r.name.upper())}</p><h2>{html.escape(a.titel)}</h2>"
            if meta:
                body += f"<p class='meta'>{html.escape(meta)}</p>"
            if a.hinweis:
                body += f"<p class='hinweis'>{html.escape(a.hinweis)}</p>"
            body += a.html or "<p>(kein Inhalt)</p>"
            s = seite(a.titel, body, f"r{ri}a{ai}.xhtml", css)
            buch.add_item(s)
            kapitel.append(s)
            unter.append(s)
        toc.append((epub.Section(r.name, href=f"r{ri}.xhtml"), [trenner] + unter))

    for b in bilder.items:
        buch.add_item(b)

    buch.toc = toc
    buch.add_item(epub.EpubNcx())
    buch.add_item(epub.EpubNav())
    buch.spine = kapitel
    ziel.parent.mkdir(parents=True, exist_ok=True)
    epub.write_epub(str(ziel), buch)
    return cover


# --------------------------------------------------------------------------
# OPDS-Katalog
# --------------------------------------------------------------------------
def schreibe_opds(out: Path, base_url: str) -> None:
    ausgaben = sorted(out.glob("zeitung-*.epub"), reverse=True)
    for alt in ausgaben[AUSGABEN_BEHALTEN:]:
        alt.unlink()
        alt.with_suffix(".jpg").unlink(missing_ok=True)
    ausgaben = ausgaben[:AUSGABEN_BEHALTEN]

    jetzt = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    eintraege = []
    for p in ausgaben:
        d = dt.date.fromisoformat(p.stem.removeprefix("zeitung-"))
        href = urljoin(base_url, p.name) if base_url else p.name
        cover = p.with_suffix(".jpg")
        cover_link = ""
        if cover.exists():
            c = urljoin(base_url, cover.name) if base_url else cover.name
            cover_link = (f'\n    <link rel="http://opds-spec.org/image" type="image/jpeg" href="{html.escape(c)}"/>'
                          f'\n    <link rel="http://opds-spec.org/image/thumbnail" type="image/jpeg" href="{html.escape(c)}"/>')
        eintraege.append(f"""  <entry>
    <title>{html.escape(ZEITUNGSNAME)} – {html.escape(datum_lang(d))}</title>
    <id>urn:xteink-zeitung:{d.isoformat()}</id>
    <updated>{d.isoformat()}T05:00:00Z</updated>
    <author><name>{html.escape(ZEITUNGSNAME)}</name></author>
    <dc:language>de</dc:language>
    <summary>turi2 · The Verge · FAZ Feuilleton</summary>
    <link rel="http://opds-spec.org/acquisition/open-access" type="application/epub+zip" href="{html.escape(href)}"/>{cover_link}
  </entry>""")
    self_href = urljoin(base_url, "opds.xml") if base_url else "opds.xml"
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/terms/" xmlns:opds="http://opds-spec.org/2010/catalog">
  <id>urn:xteink-zeitung:katalog</id>
  <title>{html.escape(ZEITUNGSNAME)}</title>
  <updated>{jetzt}</updated>
  <link rel="self" type="application/atom+xml;profile=opds-catalog;kind=acquisition" href="{html.escape(self_href)}"/>
  <link rel="start" type="application/atom+xml;profile=opds-catalog;kind=acquisition" href="{html.escape(self_href)}"/>
{chr(10).join(eintraege)}
</feed>
"""
    (out / "opds.xml").write_text(xml, encoding="utf-8")
    (out / "robots.txt").write_text("User-agent: *\nDisallow: /\n", encoding="utf-8")
    schreibe_download_seite(out)


def schreibe_download_seite(out: Path) -> None:
    """Schlichte HTML-Seite für E-Reader-Browser ohne OPDS (z. B. Tolino): Links direkt aufs EPUB."""
    ausgaben = sorted(out.glob("zeitung-*.epub"), reverse=True)
    if not ausgaben:
        return
    neueste = ausgaben[0]
    d0 = dt.date.fromisoformat(neueste.stem.removeprefix("zeitung-"))
    cover = neueste.with_suffix(".jpg")
    bild = (f'<p><a href="{neueste.name}"><img src="{cover.name}" alt="Titelseite" width="240"></a></p>'
            if cover.exists() else "")
    aeltere = "".join(
        f'<li><a href="{p.name}">{html.escape(datum_lang(dt.date.fromisoformat(p.stem.removeprefix("zeitung-"))))}</a></li>'
        for p in ausgaben[1:])
    seite = f"""<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>{html.escape(ZEITUNGSNAME)}</title>
<style>
body {{ font-family: Georgia, serif; margin: 1em; color: #000; background: #fff; }}
h1 {{ font-size: 1.8em; text-align: center; border-top: 3px double #000; border-bottom: 3px double #000;
      padding: 0.3em 0; margin: 0 0 0.8em; }}
.heute {{ display: block; font-size: 1.4em; font-weight: bold; text-align: center; border: 2px solid #000;
          padding: 0.7em; margin: 0.5em 0 1em; color: #000; text-decoration: none; }}
p {{ text-align: center; }}
h2 {{ font-size: 1.1em; border-bottom: 1px solid #000; margin-top: 1.5em; }}
li {{ font-size: 1.15em; margin: 0.6em 0; }}
a {{ color: #000; }}
</style></head><body>
<h1>{html.escape(ZEITUNGSNAME)}</h1>
<a class="heute" href="{neueste.name}">Ausgabe vom {html.escape(datum_lang(d0))} herunterladen</a>
{bild}
{"<h2>Frühere Ausgaben</h2><ul>" + aeltere + "</ul>" if aeltere else ""}
</body></html>
"""
    (out / "index.html").write_text(seite, encoding="utf-8")


def hole_alte_ausgaben(out: Path, base_url: str) -> None:
    """GitHub Pages behält nichts zwischen Läufen – ältere Ausgaben von der Live-Seite zurückholen."""
    if not base_url:
        return
    try:
        r = session.get(urljoin(base_url, "opds.xml"), timeout=20)
        if r.status_code != 200:
            return
        for name in re.findall(r'href="[^"]*?(zeitung-\d{4}-\d{2}-\d{2}\.(?:epub|jpg))"', r.text):
            ziel = out / name
            if ziel.exists():
                continue
            d = session.get(urljoin(base_url, name), timeout=60)
            if d.status_code == 200:
                ziel.write_bytes(d.content)
                log("  alte Ausgabe übernommen:", name)
    except Exception as e:  # noqa: BLE001
        log("Alte Ausgaben nicht geladen:", e)


# --------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="site", help="Ausgabeordner")
    ap.add_argument("--base-url", default="", help="Öffentliche URL des Ausgabeordners (mit / am Ende)")
    ap.add_argument("--nur-wenn-fehlt", action="store_true",
                    help="Nichts neu bauen, wenn die heutige Ausgabe schon online ist (für Ersatz-Läufe)")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    base = args.base_url if not args.base_url or args.base_url.endswith("/") else args.base_url + "/"

    jetzt = dt.datetime.now(dt.timezone.utc)
    heute = jetzt.astimezone(TZ).date()
    ziel = out / f"zeitung-{heute.isoformat()}.epub"

    hole_alte_ausgaben(out, base)
    if args.nur_wenn_fehlt and ziel.exists():
        log(f"Ausgabe {ziel.name} ist schon online – nichts zu tun.")
        schreibe_opds(out, base)
        return

    merke_gedruckte_artikel(out, heute)
    bilder = Bilder()

    ressorts = []
    for quelle in (deine_links, turi2, faz_feuilleton, verge):   # Reihenfolge im EPUB
        try:
            ressorts.append(quelle(bilder, jetzt))
        except Exception as e:  # noqa: BLE001 – eine kaputte Quelle soll nicht alles stoppen
            log(f"Quelle {quelle.__name__} fehlgeschlagen:", e)
            print(f"::warning::Quelle {quelle.__name__} fehlt in der heutigen Ausgabe: {e}", flush=True)

    if not any(r.artikel for r in ressorts):
        sys.exit("Keine Artikel gefunden – breche ab.")

    cover = baue_epub(ressorts, bilder, heute, ziel)
    if cover:
        ziel.with_suffix(".jpg").write_bytes(cover)
    schreibe_opds(out, base)
    log(f"Fertig: {ziel} ({ziel.stat().st_size // 1024} KB, {len(bilder.items)} Bilder)")
    print(json.dumps({"epub": str(ziel)}))


if __name__ == "__main__":
    main()
