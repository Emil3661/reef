# Reef

Meldet per [ntfy](https://ntfy.sh) Direktflüge ab Berlin (BER) nach Sharm el-Sheikh, Hurghada und Marsa Alam, wenn hin und zurück zusammen unter 100 € pro Person kosten (7–21 Tage Aufenthalt, Abflug in den nächsten 6 Monaten).

- Quellen: Tarifkalender von easyJet, Deal-Feeds von Travel-Dealz und Mydealz
- Läuft als GitHub Action (`.github/workflows/reef.yml`), alle 30 Minuten angestoßen von einem Google Apps Script über `workflow_dispatch`, und endet am `REEF_ENDE`
- Gemeldet wird nur Neues oder mindestens 5 € Billigeres. Aktuelle Treffer und Bestpreise: [deals.md](deals.md)
- Secrets: `NTFY_KANAL` für Treffer, `NTFY_FEHLER` für die Meldung nach drei gescheiterten Läufen
- Lokal ohne Senden: `python reef.py --probelauf` · Tests: `python -m pytest`
