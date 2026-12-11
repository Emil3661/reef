"""Tests für reef.py: Paarbildung, Aufenthalt, Schwelle, Ferien, doppelte Meldungen, Abgelaufenes,
Feeds und Fehlerzähler. Kein Netz: Abrufe und Pausen werden ersetzt. Start: python -m pytest"""

import json
from datetime import date, timedelta

import pytest

import reef

HEUTE = date(2027, 1, 10)


# Baut eine Antwort im Format des easyJet-Tarifkalenders aus {Tag: Preis}
def kalender(preise: dict[str, float]) -> str:
    return json.dumps([{"departureDateTime": f"{tag}T07:00:00", "outboundPrice": p, "flightNumber": "1"}
                       for tag, p in preise.items()])


# Ersetzt den Abruf: easyJet-Antworten je Strecke, Feeds je Adresse. Fehlt eine Strecke, scheitert der Abruf
@pytest.fixture
def netz(monkeypatch):
    antworten = {}

    def holen(url):
        for schluessel, text in antworten.items():
            if schluessel in url:
                return text
        raise OSError(f"kein Netz für {url}")

    monkeypatch.setattr(reef, "holen", holen)
    monkeypatch.setattr(reef.time, "sleep", lambda s: None)
    leer = "<rss><item><title>Nichts</title><link>x</link></item></rss>"
    for url in reef.FEEDS.values():
        antworten[url] = leer
    # Standard je Strecke: ein Flug weit außerhalb des Zeitfensters, also gültige Antwort ohne Paar
    for code in reef.ZIELE:
        strecke(antworten, code, {"2030-01-01": 500.0}, {"2030-01-10": 500.0})
    return antworten


def strecke(netz, code, hin, rueck):
    netz[f"departureAirport=BER&arrivalAirport={code}"] = kalender(hin)
    netz[f"departureAirport={code}&arrivalAirport=BER"] = kalender(rueck)


def leerer_state():
    return {"gemeldet": {}, "feeds": {}, "fehler": 0, "woche": ""}


def tag(n):
    return (HEUTE + timedelta(days=n)).isoformat()


# --- Paarbildung und Aufenthalt ---
def test_paare_ueber_datum_nicht_position():
    # Rückflüge absichtlich ungeordnet: gepaart wird über das Datum, nicht über die Reihenfolge
    hin = {tag(10): 40.0, tag(30): 60.0}
    rueck = {tag(40): 20.0, tag(17): 30.0}
    paare = reef.beste_paare("SSH", hin, rueck, HEUTE)
    assert [(p["hin"], p["rueck"], p["preis"]) for p in paare] == [
        (tag(10), tag(17), 70.0), (tag(30), tag(40), 80.0)]


def test_aufenthalt_grenzen():
    hin = {tag(10): 10.0}
    # 6 und 22 Tage fallen heraus, obwohl sie am billigsten sind; 7 und 21 zählen
    for naechte, erwartet in ((6, None), (7, tag(17)), (21, tag(31)), (22, None)):
        paare = reef.beste_paare("SSH", hin, {tag(10 + naechte): 1.0}, HEUTE)
        assert (paare[0]["rueck"] if paare else None) == erwartet


def test_billigstes_paar_je_hinflug():
    paare = reef.beste_paare("SSH", {tag(10): 50.0}, {tag(17): 40.0, tag(20): 30.0, tag(25): 30.0}, HEUTE)
    assert len(paare) == 1
    assert paare[0]["rueck"] == tag(20)  # bei gleichem Preis der kürzere Aufenthalt


def test_vorlauf():
    rueck = {tag(n + 7): 1.0 for n in (0, 1, reef.VORLAUF, reef.VORLAUF + 1)}
    hin = {tag(n): 1.0 for n in (0, 1, reef.VORLAUF, reef.VORLAUF + 1)}
    assert sorted(p["hin"] for p in reef.beste_paare("SSH", hin, rueck, HEUTE)) == [tag(1), tag(reef.VORLAUF)]


def test_tagespreise_billigster_flug_je_tag():
    text = json.dumps([
        {"departureDateTime": "2027-02-03T07:00:00", "outboundPrice": 80},
        {"departureDateTime": "2027-02-03T19:00:00", "outboundPrice": 60},
        {"departureDateTime": "2027-02-04T07:00:00", "outboundPrice": 0},
    ])
    assert reef.tagespreise(text) == {"2027-02-03": 60.0}


# --- Schwelle, Ferien, Meldung ---
def test_schwelle(netz):
    strecke(netz, "SSH", {tag(10): 50.0, tag(11): 50.0}, {tag(17): 49.99, tag(18): 50.0})
    gesendet = []
    text, fehler = reef.lauf(leerer_state(), HEUTE, gesendet.append)
    assert fehler == []
    assert len(gesendet) == 1  # eine Push je Ziel
    assert gesendet[0]["title"].startswith("Sharm 99,99 €")
    assert "Auch" not in gesendet[0]["message"]  # 100,00 € ist kein Treffer
    trefferteil = text.split("## Bestpreis")[0]
    assert "99,99 €" in trefferteil and "| 100 € |" not in trefferteil


def test_ferien_grenzen():
    assert reef.in_ferien("2027-02-01") and reef.in_ferien("2027-02-06")
    assert not reef.in_ferien("2027-01-31") and not reef.in_ferien("2027-02-07")
    assert reef.in_ferien("2027-05-15") and reef.in_ferien("2027-05-22")


def test_nachricht_ferien_und_links():
    t = {"ziel": "SSH", "hin": "2027-02-03", "rueck": "2027-02-10", "preis": 89.0, "vorher": None}
    n = reef.nachricht_flug([t, {**t, "hin": "2027-03-01", "preis": 95.5}])
    assert n["title"] == "Sharm 89 € · Mi 03.02.–Mi 10.02."
    assert n["message"].startswith("easyJet direkt · nur kleines Handgepäck · Ferien LSA")
    assert "Auch: Mo 01.03. 95,50 €" in n["message"] and "Mo 01.03. 95,50 € Ferien" not in n["message"]
    assert "dd=2027-02-03&rd=2027-02-10" in n["click"]
    assert "2027-02-03%20through%202027-02-10" in n["actions"][1]["url"]


# --- Doppelte Meldungen ---
def test_keine_doppelte_meldung(netz):
    strecke(netz, "HRG", {tag(10): 50.0}, {tag(17): 40.0})
    state, gesendet = leerer_state(), []
    reef.lauf(state, HEUTE, gesendet.append)
    reef.lauf(state, HEUTE, gesendet.append)
    assert len(gesendet) == 1
    # 4,99 € billiger: nicht spürbar, keine Push
    strecke(netz, "HRG", {tag(10): 45.01}, {tag(17): 40.0})
    reef.lauf(state, HEUTE, gesendet.append)
    assert len(gesendet) == 1
    # 5 € billiger: Push mit altem Preis
    strecke(netz, "HRG", {tag(10): 45.0}, {tag(17): 40.0})
    reef.lauf(state, HEUTE, gesendet.append)
    assert len(gesendet) == 2 and "vorher 90 €" in gesendet[1]["message"]


def test_gescheiterte_push_wird_wiederholt(netz):
    strecke(netz, "HRG", {tag(10): 50.0}, {tag(17): 40.0})
    state = leerer_state()

    def kaputt(n):
        raise OSError("ntfy weg")

    _, fehler = reef.lauf(state, HEUTE, kaputt)
    assert fehler == ["ntfy HRG"] and state["gemeldet"] == {}
    gesendet = []
    reef.lauf(state, HEUTE, gesendet.append)
    assert len(gesendet) == 1


# --- Abgelaufenes ---
def test_abgelaufenes_faellt_heraus(netz):
    state = leerer_state()
    state["gemeldet"] = {
        f"SSH {tag(-1)}": {"preis": 80.0, "rueck": tag(6)},     # Abflug vorbei
        f"SSH {tag(0)}": {"preis": 80.0, "rueck": tag(7)},      # Abflug heute
        f"SSH {tag(21)}": {"preis": 80.0, "rueck": tag(28)},    # bleibt bis zum Abflug
    }
    state["feeds"] = {"alt": {"titel": "a", "link": "l", "quelle": "q", "datum": tag(-31)},
                      "neu": {"titel": "b", "link": "l", "quelle": "q", "datum": tag(-8)}}
    text, _ = reef.lauf(state, HEUTE, lambda n: None)
    assert list(state["gemeldet"]) == [f"SSH {tag(21)}"]
    assert list(state["feeds"]) == ["neu"]
    assert "Deals aus Feeds" not in text  # älter als FEED_TAGE


def test_kein_zweites_mal_nach_preisanstieg(netz):
    strecke(netz, "SSH", {tag(10): 50.0}, {tag(17): 40.0})
    state, gesendet = leerer_state(), []
    reef.lauf(state, HEUTE, gesendet.append)
    # Preis steigt über die Schwelle und fällt Tage später auf denselben Wert: keine zweite Push
    strecke(netz, "SSH", {tag(10): 80.0}, {tag(17): 40.0})
    reef.lauf(state, HEUTE + timedelta(days=4), gesendet.append)
    strecke(netz, "SSH", {tag(10): 50.0}, {tag(17): 40.0})
    reef.lauf(state, HEUTE + timedelta(days=5), gesendet.append)
    assert len(gesendet) == 1


# --- Feeds ---
@pytest.mark.parametrize("titel, text, erwartet", [
    ("Berlin – Hurghada ab 89€ hin & zurück", "", True),
    ("Direktflüge BER – Sharm el-Sheikh für 79,99 € (Feb)", "", True),
    ("Hurghada ab 89€", "Flüge ab Frankfurt", False),             # kein Berlin
    ("Berlin – Hurghada ab 149€", "", False),                     # zu teuer
    ("Ägypten: Flüge ab 95€", "ab Berlin, Hamburg und München", True),
    ("Direktflüge Berlin (BER) – Hurghada (HRG) im Frühjahr", "", True),   # ohne Preis, eindeutig
    ("Ägypten im Frühjahr ab Berlin", "", False),                 # ohne Preis, nur Land
    ("Berlin – Palma 56,53 €", "", False),                        # anderes Ziel
    ("Hurghada: 1 Woche All-Inclusive ab 1.190€", "Flüge ab Berlin", False),
])
def test_feed_treffer(titel, text, erwartet):
    assert reef.feed_treffer({"titel": titel, "text": text}) is erwartet


def test_preise():
    assert reef.preise_in("ab 1.190€, sonst 56,53 € oder €89 bzw. 99 Euro") == [1190.0, 56.53, 89.0, 99.0]
    assert reef.preise_in("für 149,- € oder EUR 79") == [149.0, 79.0]


def test_preis_mit_strich_zaehlt():
    assert reef.feed_treffer({"titel": "Berlin – Hurghada für 149,- €", "text": "ab 89 € Hotel"}) is False


def test_mydealz_kennung_bleibt_bei_neuem_titel():
    roh = "<rss><item><title>t</title><link>l</link><guid>https://www.mydealz.de/deals/{}-2893614</guid></item></rss>"
    assert reef.feed_eintraege(roh.format("berlin-hurghada-89-eur"))[0]["id"] == "2893614"
    assert reef.feed_eintraege(roh.format("berlin-hurghada-79-eur"))[0]["id"] == "2893614"


def test_viele_neue_termine():
    t = {"ziel": "HRG", "hin": "2027-02-03", "rueck": "2027-02-10", "preis": 80.0, "vorher": None}
    neue = [{**t, "hin": f"2027-02-{d:02d}"} for d in range(3, 15)]
    assert "7 weitere in deals.md" in reef.nachricht_flug(neue)["message"]


def test_feed_mit_ungueltigem_xml():
    roh = ("<rss><channel><item><title>A & B: Berlin &#8211; Hurghada ab 89€</title>"
           "<link>https://x/1</link><guid>g1</guid><description><![CDATA[<p>Text &amp; mehr</p>]]></description>"
           "</item></channel></rss>")
    (e,) = reef.feed_eintraege(roh)
    assert e["titel"] == "A & B: Berlin – Hurghada ab 89€" and e["id"] == "g1" and e["text"] == "Text & mehr"
    with pytest.raises(ValueError):
        reef.feed_eintraege("<html>Zugriff verweigert</html>")


def test_feed_einmal_gemeldet(netz):
    netz[reef.FEEDS["Mydealz"]] = ("<rss><item><title>Berlin – Hurghada ab 89€</title><link>https://m/1</link>"
                                   "<guid>m1</guid></item></rss>")
    state, gesendet = leerer_state(), []
    text, _ = reef.lauf(state, HEUTE, gesendet.append)
    reef.lauf(state, HEUTE, gesendet.append)
    assert len(gesendet) == 1 and gesendet[0]["click"] == "https://m/1"
    assert "Berlin – Hurghada ab 89€" in text


# --- Fehler ---
def test_teilausfall(netz):
    del netz["departureAirport=BER&arrivalAirport=RMF"]
    strecke(netz, "SSH", {tag(10): 50.0}, {tag(17): 40.0})
    gesendet = []
    text, fehler = reef.lauf(leerer_state(), HEUTE, gesendet.append)
    assert fehler == ["RMF"] and len(gesendet) == 1
    assert "| Marsa Alam | – | – | Abruf gescheitert |" in text


def test_alarm_faellig():
    assert [n for n in range(100) if reef.alarm_faellig(n)] == [3, 51, 99]


def test_leere_antwort_ist_fehler(netz):
    strecke(netz, "SSH", {}, {})
    _, fehler = reef.lauf(leerer_state(), HEUTE, lambda n: None)
    assert fehler == ["SSH"]


def test_kaputter_tag_wird_uebersprungen():
    text = json.dumps([
        {"departureDateTime": "2027-02-03T07:00:00", "outboundPrice": None, "serviceError": {"code": 1}},
        {"departureDateTime": "2027-02-04T07:00:00", "outboundPrice": None},
        {"departureDateTime": None, "outboundPrice": 30},
        {"departureDateTime": "2027-02-05T07:00:00", "outboundPrice": 70, "serviceError": None},
    ])
    assert reef.tagespreise(text) == {"2027-02-05": 70.0}


def test_ausfall_behaelt_gemeldete(netz):
    del netz["departureAirport=SSH&arrivalAirport=BER"]
    state = leerer_state()
    state["gemeldet"] = {f"SSH {tag(20)}": {"preis": 80.0, "rueck": tag(27)}}
    reef.lauf(state, HEUTE + timedelta(days=10), lambda n: None)
    assert list(state["gemeldet"]) == [f"SSH {tag(20)}"]


@pytest.mark.parametrize("titel", [
    "Hurghada ab Berlin: 1 Woche All-Inclusive ab 1.190€ (80€ Rabatt)",
    "Ägypten-Gutschein: Bis zu 50€ Rabatt auf Flüge ab Berlin",
    "Sharm ab Berlin für 149€ statt 189€, 40 € sparen",
])
def test_rabatt_ist_kein_flugpreis(titel):
    assert reef.feed_treffer({"titel": titel, "text": ""}) is False


def test_state_unlesbar(tmp_path, monkeypatch):
    datei = tmp_path / "state.json"
    datei.write_text("{kaputt", encoding="utf-8")
    monkeypatch.setattr(reef, "STATE", datei)
    state, fehler = reef.state_laden()
    assert state == leerer_state() and fehler and "unlesbar" in fehler[0]


# Absturz in drei Läufen: Zähler steigt, beim dritten geht genau eine Push an NTFY_FEHLER,
# deals.md bekommt einen Platzhalter, der Treffer-Kanal bekommt nichts
def test_main_absturz_und_alarm(tmp_path, monkeypatch):
    monkeypatch.setattr(reef, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(reef, "DEALS", tmp_path / "deals.md")
    monkeypatch.setattr(reef.sys, "argv", ["reef.py"])
    monkeypatch.setenv("NTFY_KANAL", "treffer")
    monkeypatch.setenv("NTFY_FEHLER", "alarm")

    def absturz(*a):
        raise RuntimeError("kaputt")

    gesendet = []
    monkeypatch.setattr(reef, "lauf", absturz)
    monkeypatch.setattr(reef, "senden", lambda kanal, n: gesendet.append(kanal))
    for _ in range(3):
        assert reef.main() == 0
    assert gesendet == ["alarm"]
    assert json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["fehler"] == 3
    assert (tmp_path / "deals.md").exists()
