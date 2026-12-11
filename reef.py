"""Reef: meldet Direktflüge ab BER ans Rote Meer, hin und zurück unter 100 € pro Person.

Ein Lauf liest den Tarifkalender von easyJet (je Ziel hin und zurück) und zwei Deal-Feeds,
vergleicht mit dem Stand in state.json und schickt nur Neues oder spürbar Billigeres als
Push über ntfy. Danach schreibt er deals.md und state.json neu.

Erwartet die Umgebungsvariablen NTFY_KANAL (Treffer) und NTFY_FEHLER (Ausfälle).
Scheitert ein Abruf, zählt der Lauf als gescheitert, beim dritten in Folge geht eine Push
an NTFY_FEHLER. `python reef.py --probelauf` ruft echt ab, schickt aber nichts und
schreibt keine Dateien, sondern zeigt Meldungen und deals.md auf dem Bildschirm.
"""

import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# --- Einstellungen ---
BASIS = Path(__file__).parent
STATE = BASIS / "state.json"
DEALS = BASIS / "deals.md"

ZIELE = {"SSH": "Sharm", "HRG": "Hurghada", "RMF": "Marsa Alam"}
SCHWELLE = 100.0          # Euro pro Person, hin und zurück zusammen
AUFENTHALT = (7, 21)      # Tage zwischen Hin- und Rückflug, beide Grenzen eingeschlossen
VORLAUF = 183             # Abflug spätestens so viele Tage ab heute, etwa 6 Monate
SPUERBAR = 5.0            # so viel Euro billiger als zuletzt gemeldet, damit erneut gemeldet wird
FEHLER_ALARM = 3          # gescheiterte Läufe in Folge bis zur Push an NTFY_FEHLER
FEED_TAGE = 7             # so lange stehen Feed-Treffer in deals.md
PERSONEN = 2              # Erwachsene im easyJet-Link, auf der Seite änderbar

EASYJET = ("https://www.easyjet.com/api/routepricing/v3/searchfares/GetLowestDailyFares"
           "?departureAirport={von}&arrivalAirport={nach}&currency=EUR")
FEEDS = {
    "Travel-Dealz": "https://travel-dealz.de/feed",
    "Mydealz": "https://www.mydealz.de/rss/gruppe/fluege",
}
NTFY = "https://ntfy.sh/"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

# Schulferien Sachsen-Anhalt laut KMK-Ferienkalender, erster und letzter Ferientag
FERIEN = [
    (date(2026, 12, 21), date(2027, 1, 2)),
    (date(2027, 2, 1), date(2027, 2, 6)),
    (date(2027, 3, 22), date(2027, 3, 27)),
    (date(2027, 5, 15), date(2027, 5, 22)),
    (date(2027, 7, 10), date(2027, 8, 20)),
    (date(2027, 10, 18), date(2027, 10, 23)),
    (date(2027, 12, 20), date(2027, 12, 31)),
]

WOCHENTAGE = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


# --- Abruf ---
# Holt eine Adresse als Text. Wirft bei Netzfehler oder HTTP-Fehler, der Lauf zählt dann als gescheitert
def holen(url: str) -> str:
    anfrage = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    with urllib.request.urlopen(anfrage, timeout=30) as antwort:
        return antwort.read().decode("utf-8", errors="replace")


# --- easyJet ---
# Macht aus der Antwort des Tarifkalenders ein Dictionary Tag -> günstigster Preis an diesem Tag.
# Der Kalender liefert je Tag meist einen Flug, gibt es mehrere, zählt der billigste.
# Einzelne kaputte Tage (Fehlerfeld, Preis fehlt) werden übersprungen. Bleibt kein Tag übrig,
# ist die Antwort leer oder umgebaut, das zählt als gescheiterter Abruf
def tagespreise(antwort: str) -> dict[str, float]:
    fluege = json.loads(antwort)
    if not isinstance(fluege, list):
        raise ValueError("easyJet: unerwartete Antwort, keine Liste")
    preise: dict[str, float] = {}
    for flug in fluege:
        try:
            if flug.get("serviceError"):
                continue
            tag = str(flug["departureDateTime"])[:10]
            date.fromisoformat(tag)
            preis = float(flug["outboundPrice"])
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if preis > 0 and (tag not in preise or preis < preise[tag]):
            preise[tag] = preis
    if not preise:
        raise ValueError("easyJet: keine Preise in der Antwort")
    return preise


# Bildet alle Paare aus Hin- und Rückflug mit 7 bis 21 Tagen Aufenthalt und Abflug ab morgen bis
# in VORLAUF Tagen. Gepaart wird über das Datum: zu jedem Hinflugtag wird der Rückflugtag im
# Dictionary nachgeschlagen, nie über die Position in zwei Listen.
# Ergebnis je Hinflugtag nur das billigste Paar, damit ein Termin nicht 15-mal erscheint
def beste_paare(ziel: str, hin: dict[str, float], rueck: dict[str, float], heute: date) -> list[dict]:
    paare = []
    for hin_tag, hin_preis in hin.items():
        abflug = date.fromisoformat(hin_tag)
        if not heute < abflug <= heute + timedelta(days=VORLAUF):
            continue
        bestes = None
        for naechte in range(AUFENTHALT[0], AUFENTHALT[1] + 1):
            rueck_tag = (abflug + timedelta(days=naechte)).isoformat()
            if rueck_tag not in rueck:
                continue
            preis = round(hin_preis + rueck[rueck_tag], 2)
            # Bei gleichem Preis bleibt der kürzere Aufenthalt, weil die Schleife mit 7 Tagen beginnt
            if bestes is None or preis < bestes["preis"]:
                bestes = {"ziel": ziel, "hin": hin_tag, "rueck": rueck_tag, "preis": preis}
        if bestes:
            paare.append(bestes)
    return sorted(paare, key=lambda p: (p["preis"], p["hin"]))  # lambda: sortiert nach Preis, dann Datum


# --- Deal-Feeds ---
# Holt den Inhalt eines Feldes wie <title> aus einem Feed-Eintrag als reinen Text, ohne CDATA,
# HTML-Tags und Maskierungen wie &amp;
def feld(block: str, tag: str) -> str:
    treffer = re.search(rf"<{tag}\b[^>]*>(.*?)</{tag}>", block, re.DOTALL)
    if not treffer:
        return ""
    wert = re.sub(r"^\s*<!\[CDATA\[(.*)\]\]>\s*$", r"\1", treffer.group(1), flags=re.DOTALL)
    wert = re.sub(r"<[^>]+>", " ", html.unescape(wert))
    return re.sub(r"\s+", " ", html.unescape(wert)).strip()


# Liest Einträge aus einem RSS-Feed. Absichtlich mit Mustern statt XML-Parser, weil Travel-Dealz
# ungültiges XML liefert (& ohne Maskierung). Kein Eintrag gefunden heißt: Seite blockt oder ist umgebaut
def feed_eintraege(text: str) -> list[dict]:
    eintraege = []
    for block in re.findall(r"<item\b.*?</item>", text, re.DOTALL):
        link = feld(block, "link")
        # Kennung: Mydealz hängt eine feste Nummer an die Adresse, der Text davor ändert sich mit dem Titel
        kennung = feld(block, "guid") or link
        nummer = re.search(r"-(\d{5,})/?$", kennung)
        eintraege.append({"titel": feld(block, "title"), "link": link,
                          "id": nummer.group(1) if nummer else kennung, "text": feld(block, "description")})
    if not eintraege:
        raise ValueError("Feed ohne Einträge")
    return eintraege


# Beträge, die kein Flugpreis sind: "bis zu 200€ Rabatt", "statt 129€", "80 € sparen", "Gutschein 50€"
RABATT = re.compile(
    r"(?:bis zu|statt|spar\w*|rabatt|gutschein|cashback|ersparnis)\s*€?\s*\d[\d.,]*\s*(?:€|EUR\b|Euro\b)?"
    r"|\d[\d.,]*\s*(?:€|EUR\b|Euro\b)\s*(?:rabatt|ersparnis|cashback|gutschein|günstiger|sparen)", re.IGNORECASE)


# Findet Eurobeträge in einem Text: "89€", "ab 89 €", "€89", "EUR 89", "149,- €", "56,53 €", "1.190€".
# Rabatte und Streichpreise werden vorher entfernt
def preise_in(text: str) -> list[float]:
    werte = []
    text = RABATT.sub(" ", text)
    for vorn, hinten in re.findall(r"(?:€|\bEUR)\s*(\d[\d.,]*)|(\d[\d.,]*)(?:,-)?\s*(?:€|EUR\b|Euro\b)", text):
        zahl = (vorn or hinten).rstrip(".,")
        if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d{1,2})?", zahl):
            zahl = zahl.replace(".", "").replace(",", ".")
        else:
            zahl = zahl.replace(",", ".")
        try:
            werte.append(float(zahl))
        except ValueError:
            continue
    return werte


BERLIN = re.compile(r"\bBER\b|berlin", re.IGNORECASE)
ZIEL_ORT = re.compile(r"hurghada|sharm|scharm|marsa\s*alam|\bHRG\b|\bSSH\b|\bRMF\b", re.IGNORECASE)
AEGYPTEN = re.compile(r"ägypten|aegypten|egypt", re.IGNORECASE)


# Entscheidet, ob ein Deal gemeldet wird: Berlin und ein Ziel oder Ägypten genannt, dazu ein Preis
# unter der Schwelle. Der Preis kommt aus dem Titel, nur wenn dort keiner steht aus dem Text.
# Ohne jeden Preis nur, wenn der Titel selbst Berlin und ein Ziel nennt
def feed_treffer(eintrag: dict) -> bool:
    titel, gesamt = eintrag["titel"], eintrag["titel"] + " " + eintrag["text"]
    if not (BERLIN.search(gesamt) and (ZIEL_ORT.search(gesamt) or AEGYPTEN.search(gesamt))):
        return False
    preise = preise_in(titel) or preise_in(eintrag["text"])
    if preise:
        return min(preise) < SCHWELLE
    return bool(BERLIN.search(titel) and ZIEL_ORT.search(titel))


# --- Ferien und Datumsformat ---
def in_ferien(tag: str) -> bool:
    d = date.fromisoformat(tag)
    return any(anfang <= d <= ende for anfang, ende in FERIEN)


# "2027-02-03" -> "Mi 03.02."
def kurz(tag: str) -> str:
    d = date.fromisoformat(tag)
    return f"{WOCHENTAGE[d.weekday()]} {d:%d.%m.}"


# 89.0 -> "89 €", 111.54 -> "111,54 €"
def euro(preis: float) -> str:
    text = f"{preis:.2f}".replace(".", ",").removesuffix(",00")
    return f"{text} €"


# --- Abgleich mit dem Gemeldeten ---
# Wählt aus den Treffern unter der Schwelle, was gemeldet wird: Termine (Ziel + Hinflugtag), die noch
# nicht gemeldet sind oder mindestens SPUERBAR Euro billiger als zuletzt gemeldet.
# Ein Termin bleibt bis zum Abflug gemeldet, auch wenn der Preis zwischendurch steigt: nichts doppelt
def abgleichen(treffer: list[dict], gemeldet: dict) -> list[dict]:
    neu = []
    for t in treffer:
        alt = gemeldet.get(f"{t['ziel']} {t['hin']}")
        if alt is None or t["preis"] <= alt["preis"] - SPUERBAR:
            neu.append({**t, "vorher": alt["preis"] if alt else None})  # {**t, ...}: Kopie von t mit Zusatzfeld
    return neu


# Trägt einen erfolgreich gemeldeten Treffer ein. Erst nach dem Senden, damit ein gescheiterter
# Push beim nächsten Lauf wiederholt wird
def eintragen(gemeldet: dict, t: dict) -> None:
    gemeldet[f"{t['ziel']} {t['hin']}"] = {"preis": t["preis"], "rueck": t["rueck"]}


# Entfernt Abgelaufenes: gemeldete Termine, deren Hinflug vorbei ist, und Feed-Treffer nach 30 Tagen
def aufraeumen(state: dict, heute: date) -> None:
    state["gemeldet"] = {k: v for k, v in state["gemeldet"].items()  # Dictionary-Comprehension: filtert
                         if k.split()[1] > heute.isoformat()}
    feed_grenze = (heute - timedelta(days=30)).isoformat()
    state["feeds"] = {k: v for k, v in state["feeds"].items() if v["datum"] >= feed_grenze}


# --- Meldung ---
def easyjet_link(t: dict) -> str:
    return (f"https://www.easyjet.com/de/buy/flights?isOneWay=off&dep=BER&dest={t['ziel']}"
            f"&dd={t['hin']}&rd={t['rueck']}&apax={PERSONEN}&cpax=0&ipax=0")


def google_link(t: dict) -> str:
    frage = f"Flights from BER to {t['ziel']} on {t['hin']} through {t['rueck']} nonstop"
    return "https://www.google.com/travel/flights?hl=de&curr=EUR&q=" + urllib.parse.quote(frage)


# Baut eine Push je Ziel: oben der billigste neue Termin, darunter Airline, Gepäck, Ferien.
# Gibt es mehrere neue Termine, folgt eine Zeile mit bis zu vier weiteren und der Zahl der übrigen
def nachricht_flug(neue: list[dict]) -> dict:
    t = neue[0]
    titel = f"{ZIELE[t['ziel']]} {euro(t['preis'])} · {kurz(t['hin'])}–{kurz(t['rueck'])}"
    zeile = "easyJet direkt · nur kleines Handgepäck"
    if t["vorher"]:
        zeile += f" · vorher {euro(t['vorher'])}"
    if in_ferien(t["hin"]):
        zeile += " · Ferien LSA"
    weitere = [f"{kurz(w['hin'])} {euro(w['preis'])}" + (" Ferien LSA" if in_ferien(w["hin"]) else "")
               for w in neue[1:5]]  # List-Comprehension: eine kurze Angabe je weiterem Termin
    if len(neue) > 5:
        weitere.append(f"{len(neue) - 5} weitere in deals.md")
    if weitere:
        zeile += "\nAuch: " + ", ".join(weitere)
    return {"title": titel, "message": zeile, "click": easyjet_link(t), "priority": 4,
            "actions": [{"action": "view", "label": "easyJet", "url": easyjet_link(t)},
                        {"action": "view", "label": "Google Flights", "url": google_link(t)}]}


def nachricht_feed(quelle: str, eintrag: dict) -> dict:
    return {"title": f"Deal-Tipp ({quelle})", "message": eintrag["titel"][:200], "click": eintrag["link"],
            "priority": 4, "actions": [{"action": "view", "label": "Deal öffnen", "url": eintrag["link"]}]}


# Schickt eine Nachricht als JSON an ntfy.sh. JSON statt Kopfzeilen, damit € und Umlaute ankommen
def senden(kanal: str, nachricht: dict) -> None:
    daten = json.dumps({"topic": kanal, **nachricht}).encode("utf-8")
    anfrage = urllib.request.Request(NTFY, data=daten, method="POST",
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(anfrage, timeout=30) as antwort:
        if antwort.status != 200:
            raise RuntimeError(f"ntfy antwortet {antwort.status}")


# --- deals.md ---
def deals_text(treffer: list[dict], bestpreise: dict, feeds: dict, heute: date, fehler: list[str]) -> str:
    kopf = (f"Direktflüge ab BER, hin und zurück, {AUFENTHALT[0]}–{AUFENTHALT[1]} Tage, Abflug bis "
            f"{heute + timedelta(days=VORLAUF):%d.%m.%Y}. Treffer: unter {euro(SCHWELLE)} pro Person.")
    z = [kopf, ""]
    z += ["## Treffer", ""]
    if treffer:
        z += ["| Ziel | Hin | Zurück | Preis | Ferien LSA |", "|---|---|---|--:|---|"]
        z += [f"| {ZIELE[t['ziel']]} | {kurz(t['hin'])}{t['hin'][2:4]} | {kurz(t['rueck'])}{t['rueck'][2:4]} "
              f"| {euro(t['preis'])} | {'ja' if in_ferien(t['hin']) else ''} |" for t in treffer]
    else:
        z.append("Derzeit keine.")
    z += ["", "## Bestpreis je Ziel", "", "| Ziel | Hin | Zurück | Preis |", "|---|---|---|--:|"]
    for code, name in ZIELE.items():
        b = bestpreise.get(code)
        z.append(f"| {name} | {kurz(b['hin'])}{b['hin'][2:4]} | {kurz(b['rueck'])}{b['rueck'][2:4]} | {euro(b['preis'])} |"
                 if b else f"| {name} | – | – | {'Abruf gescheitert' if code in fehler else 'kein Paar'} |")
    frisch = [v for v in feeds.values() if v["datum"] >= (heute - timedelta(days=FEED_TAGE)).isoformat()]
    if frisch:
        z += ["", "## Deals aus Feeds", ""]
        z += [f"- {v['datum'][8:10]}.{v['datum'][5:7]}. [{v['titel']}]({v['link']}) ({v['quelle']})"
              for v in sorted(frisch, key=lambda v: v["datum"], reverse=True)]
    return "\n".join(z) + "\n"


# --- Lauf ---
# Ein vollständiger Durchgang. `schicken` ist die Sendefunktion (im Probelauf nur Ausgabe).
# Gibt deals.md als Text und die Liste der gescheiterten Quellen zurück, state wird verändert
def lauf(state: dict, heute: date, schicken) -> tuple[str, list[str]]:
    fehler: list[str] = []
    treffer: list[dict] = []
    bestpreise: dict = {}

    # easyJet: je Ziel Hin- und Rückrichtung einmal abrufen, mit Pause, um den Dienst zu schonen
    for code in ZIELE:
        try:
            hin = tagespreise(holen(EASYJET.format(von="BER", nach=code)))
            time.sleep(2)
            rueck = tagespreise(holen(EASYJET.format(von=code, nach="BER")))
            time.sleep(2)
        except Exception as e:
            fehler.append(code)
            print(f"easyJet {code}: {e}", file=sys.stderr)
            continue
        paare = beste_paare(code, hin, rueck, heute)
        if paare:
            bestpreise[code] = paare[0]
        unter = [p for p in paare if p["preis"] < SCHWELLE]
        treffer += unter
        neue = abgleichen(unter, state["gemeldet"])
        if neue:
            try:
                schicken(nachricht_flug(neue))
                for t in neue:
                    eintragen(state["gemeldet"], t)
            except Exception as e:
                fehler.append(f"ntfy {code}")
                print(f"ntfy {code}: {e}", file=sys.stderr)

    # Feeds: jeder Treffer wird einmal gemeldet, erkannt an seiner ID
    for quelle, url in FEEDS.items():
        try:
            eintraege = feed_eintraege(holen(url))
        except Exception as e:
            fehler.append(quelle)
            print(f"{quelle}: {e}", file=sys.stderr)
            continue
        for e in eintraege:
            if e["id"] in state["feeds"] or not feed_treffer(e):
                continue
            try:
                schicken(nachricht_feed(quelle, e))
                state["feeds"][e["id"]] = {"titel": e["titel"], "link": e["link"], "quelle": quelle,
                                           "datum": heute.isoformat()}
            except Exception as ex:
                fehler.append(f"ntfy {quelle}")
                print(f"ntfy {quelle}: {ex}", file=sys.stderr)

    aufraeumen(state, heute)
    return deals_text(treffer, bestpreise, state["feeds"], heute, fehler), fehler


# Alarm beim dritten gescheiterten Lauf in Folge, danach einmal am Tag (48 Läufe), solange es scheitert
def alarm_faellig(in_folge: int) -> bool:
    return in_folge >= FEHLER_ALARM and (in_folge - FEHLER_ALARM) % 48 == 0


# Liest state.json. Ist die Datei unlesbar, beginnt Reef mit leerem Stand und meldet das als Fehler.
# Folge: bereits gemeldete Treffer können einmal erneut kommen, danach ist der Stand wieder sauber
def state_laden() -> tuple[dict, list[str]]:
    state, fehler = {}, []
    if STATE.exists():
        try:
            state = json.loads(STATE.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                raise ValueError("kein Objekt")
        except (OSError, ValueError) as e:
            state, fehler = {}, [f"state.json unlesbar, neu angelegt: {e}"]
    # setdefault: legt fehlende Felder an, ohne vorhandene zu überschreiben
    for feld, leer in (("gemeldet", {}), ("feeds", {}), ("fehler", 0), ("woche", "")):
        state.setdefault(feld, leer)
    return state, fehler


# Startpunkt. Jeder Fehler, auch ein unerwarteter, landet im Fehlerzähler, damit nach drei
# gescheiterten Läufen in Folge die Push an NTFY_FEHLER geht
def main() -> int:
    probelauf = "--probelauf" in sys.argv
    if hasattr(sys.stdout, "reconfigure"):  # damit € und Umlaute auch in der Windows-Konsole lesbar sind
        sys.stdout.reconfigure(encoding="utf-8")
    heute = datetime.now(ZoneInfo("Europe/Berlin")).date()
    state, ladefehler = state_laden()
    kanal = os.environ.get("NTFY_KANAL", "")
    # lambda n: ... ist eine kleine Funktion ohne Namen, die eine Nachricht n entgegennimmt
    if probelauf:
        schicken = lambda n: print("PUSH:", json.dumps(n, ensure_ascii=False, indent=1))
    elif kanal:
        schicken = lambda n: senden(kanal, n)
    else:
        print("NTFY_KANAL fehlt, Abbruch", file=sys.stderr)
        return 1

    try:
        text, fehler = lauf(state, heute, schicken)
    except Exception as e:
        text, fehler = None, [f"Absturz: {type(e).__name__}: {e}"]
        print(fehler[0], file=sys.stderr)
    fehler = ladefehler + fehler

    state["fehler"] = state["fehler"] + 1 if fehler else 0
    # ISO-Woche ändert sich einmal pro Woche und erzwingt so einen Commit, der das Repo aktiv hält
    state["woche"] = f"{heute.isocalendar().year}-W{heute.isocalendar().week:02d}"

    if probelauf:
        print(text or "")
        print("Fehler:", fehler or "keine")
        return 0

    if alarm_faellig(state["fehler"]):
        log = f"{os.environ.get('GITHUB_SERVER_URL', '')}/{os.environ.get('GITHUB_REPOSITORY', '')}/actions"
        try:
            senden(os.environ["NTFY_FEHLER"], {"title": f"Reef: {state['fehler']} Läufe gescheitert",
                                               "message": "; ".join(fehler)[:300], "click": log})
        except Exception as e:
            print(f"Fehler-Push: {e}", file=sys.stderr)

    # Nach einem Absturz bleibt das alte deals.md stehen. Fehlt es ganz, kommt ein Platzhalter,
    # damit der Commit-Schritt beide Dateien findet
    if text is None and not DEALS.exists():
        text = "Letzter Lauf gescheitert, noch keine Daten.\n"
    if text is not None:
        DEALS.write_text(text, encoding="utf-8")
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
