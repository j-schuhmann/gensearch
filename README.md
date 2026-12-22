# Österreichischer GBV-Angebotsmonitor

Ein Python-Monitor fragt öffentliche Angebotslisten von SOZIALBAU, GESIBA,
Heimbau, Bauhilfe, Lebenswert Wohnen, BWSG, Wien-Süd, ÖSW, ÖVW,
wohnen.at, Siedlungsunion, FRIEDEN, SGN und ARWAG ab, wendet Filter aus
`config.json` an und sendet neu gefundene Treffer als Telegram-Direktnachricht
mit Link zum Inserat. Er benötigt keine zusätzlichen Python-Pakete.

## Einrichtung

1. Das Repository auf GitHub **privat** anlegen und die Dateien hochladen.
2. Jede empfangende Person muss dem Bot einmal `/start` senden. Ermittle die
   Chat-ID jeder Person.
3. Unter **Settings → Secrets and variables → Actions** diese Repository-Secrets
   anlegen:
   - `TELEGRAM_BOT_TOKEN` — BotFather-Token ohne Leerzeichen/Zeilenumbrüche
   - `TELEGRAM_CHAT_IDS` — Chat-IDs durch Kommas oder Leerzeichen getrennt,
     zum Beispiel `123456789,987654321`
4. Unter **Actions** den Workflow aktivieren. Ein manueller Start über
   **Run workflow** führt standardmäßig denselben normalen Poll wie der Cron-Job
   aus. Nur wenn `notify_existing` ausdrücklich aktiviert wird, startet der
   Test-Job und sendet **alle aktuell passenden Angebote erneut an alle
   Empfänger**, auch wenn sie schon bekannt sind. Jede Testnachricht beginnt
   und endet mit `-------------TESTRUN----------`. Das kann viele Nachrichten
   erzeugen; nur zum Testen aktivieren. Pushes und Pull Requests starten
   zusätzlich einen CI-Job mit Unit- und Konfigurationstests; dieser Job fragt
   keine Anbieter ab und benötigt keine Telegram-Secrets.
5. Filter in `config.json` setzen und committen. `null` bzw. leere Listen
   bedeuten keine Einschränkung. Unterstützt werden `locations`,
   `max_monthly_cost`, `max_purchase_price`, `min_area_m2`, `max_area_m2`,
   `min_rooms`, `max_rooms`, `include_keywords` und `exclude_keywords`.
   `locations` wird nur mit dem extrahierten Angebotsort abgeglichen; Angebote
   ohne erkannten Ort werden bei gesetztem Ortsfilter ausgeschlossen.
   Die Zimmer-Untergrenze ist 3. BWSG, GESIBA und Wien-Süd filtern dies bereits
   über ihre Such-URLs; Heimbau, Bauhilfe, SOZIALBAU und SGN werden nach den
   ausgelesenen Zimmerangaben gefiltert. Lebenswert Wohnen übernimmt Zimmer-,
   Orts- und Preisgrenzen bereits in der Suche; die gemeinsamen Filter prüfen
   die Ergebnisse zusätzlich.
   Das maximale Monatsentgelt beträgt für alle Anbieter außer ARWAG 1.500 €;
   Angebote ohne angegebenes Monatsentgelt bleiben dabei berücksichtigt.
   ÖSW wird mit den konfigurierten Filtern für Wohnung, Miete und 80–100 m²
   abgefragt; 3- und 4-Zimmer-Ergebnisse werden getrennt geladen.
   ÖVW verwendet seinen Suchfilter für Wohnungen, Miete, Sofortbezug,
   Zimmeranzahl, Fläche und Monatsentgelt; der gemeinsame Ortsfilter prüft
   anschließend den erkannten Angebotsort.
   wohnen.at wird auf fertige Mietwohnungen begrenzt. Projektseiten werden
   nach dem ersten Lauf nur bei neuen Projekten oder geänderter Wohnungsanzahl
   gelesen; beim ersten Lauf wird der aktuelle Stand als Ausgangsbestand
   gespeichert. Verfügbare Einheiten werden einzeln nach den gemeinsamen
   Filtern geprüft. Ist in der Projektliste keine Wohnungsanzahl erkennbar,
   wird der Projektlink einmalig gesendet; mangels Wohnungsdaten können die
   Zimmer- und Preisfilter für diesen Hinweis nicht geprüft werden.
   Siedlungsunion wird über die Liste „Sofort Wohnen“ abgefragt. Die
   Monatsentgelte werden aus dem Euro-Symbol im Inserat gelesen; ausdrücklich
   als Eigentum ausgewiesene Kaufangebote werden ausgeschlossen.
   FRIEDEN nutzt die Suchparameter der konfigurierten URL für Mietform,
   Wohnungstyp, Wien, Zimmer, Fläche und Preis. Der monatliche Preis wird aus
   dem Nutzungsentgelt gelesen, nicht aus der zusätzlich angezeigten Kaution.
   Bauhilfe lädt die Detailseiten der gelisteten Sofort-Wohnungen, um
   Monatsentgelt, Fläche und Zimmer zu erfassen. Lebenswert Wohnen fragt über
   die öffentliche Suchmaske Mietwohnungen ab und
   folgt den Ergebnisseiten. SGN berücksichtigt nur als Miete ausgewiesene
   Wohnungszeilen, nicht Stellplätze oder Eigentumsangebote.
   ARWAG lädt Wohnangebote ab drei Zimmern sowohl für Miete als auch Mietkauf.
   Für beide Angebotsarten sind eigene Such-URLs in `config.json` hinterlegt.
   Die Mietpreisgrenze wird dort bewusst nicht angewendet; Monatsmieten werden
   dennoch aus den Listenkarten übernommen. Mietkauf-Karten zeigen teils nur
   Kaufpreis und Anzahlung, daher werden dafür keine Detailseiten abgerufen.
   Die Angebotszahl im Actions-Protokoll zeigt nur Treffer nach diesen Filtern.

Lokal kann die Auswertung ohne Telegram-Versand und ohne Statusänderung geprüft
werden:

```powershell
python monitor.py --dry-run
```

Für einen echten lokalen Versand müssen `TELEGRAM_BOT_TOKEN` und
`TELEGRAM_CHAT_IDS` gesetzt sein. `TELEGRAM_CHAT_ID` wird für bestehende
Einzel-Empfänger-Konfigurationen weiterhin unterstützt. Eine Nachricht wird
für jeden Empfänger einzeln zugestellt; erfolgreiche Zustellungen werden
pro Empfänger gespeichert, damit ein Fehler bei einem Chat nicht bereits
erfolgreich benachrichtigte Empfänger erneut anschreibt. Bei einem
Verbindungsabbruch zur Telegram API wird der Versand an denselben Empfänger
insgesamt bis zu drei Mal mit wachsendem Abstand versucht. Auch Teilerfolge
fehlgeschlagener Actions-Läufe werden im Cache gespeichert, damit der nächste
automatische Lauf nur noch offene Zustellungen wiederholt. Ein Abbruch, nachdem
Telegram die Nachricht angenommen hat, aber bevor die API-Antwort zurückkommt,
kann dennoch zu einer doppelten Nachricht führen.

## Zeitplan und Kontingent

Der Workflow startet werktags alle zehn Minuten zwischen 05:07 und 18:57 UTC.
`monitor.py` verarbeitet Angebote nur montags bis freitags zwischen 06:00 und
20:59 Uhr Wiener Ortszeit. Da GitHub-Cron UTC verwendet, läuft der Abruf im
Winter ungefähr von 06:00 bis 19:50 Uhr und im Sommer von 07:00 bis 20:50 Uhr
Wiener Zeit. Das sind höchstens 84 geplante Läufe pro Arbeitstag bzw. bei 23
Arbeitstagen 1.932 Läufe im Monat.
Der Poll-Job hat ein Zeitlimit von zwei Minuten. Die Protokolle zeigen Abruf-
und Gesamtdauer pro Anbieter, damit langsame Quellen erkennbar sind. Bei 1.932
Läufen pro Monat entsprächen zwei Minuten pro Lauf bis zu 3.864 Runner-Minuten;
das kann das 2.000-Minuten-Freikontingent überschreiten. Beobachte deshalb die
tatsächlichen Laufzeiten und den Actions-Verbrauch; das Timeout ist eine
Sicherheitsgrenze, kein Zielwert. GitHub kann geplante Läufe verzögern oder
auslassen; der Zeitplan ist keine Echtzeitgarantie.

Der Workflow speichert den Deduplizierungsstatus in GitHub Actions Cache. Der
Cache ist nicht als dauerhafte Datenbank garantiert; nach einem Cache-Verlust
können bereits vorhandene Treffer erneut gemeldet werden.
Beim ersten erfolgreichen Lauf werden alle bereits vorhandenen Angebote, die
still den Filtern entsprechen, nur als Ausgangsbestand gespeichert und nicht
gemeldet. Benachrichtigungen beginnen mit Angeboten, die danach neu erscheinen.

### Optionaler externer Zeitplan mit cron-job.org

cron-job.org kann den Workflow über GitHub's `workflow_dispatch` API starten.
Der Workflow muss vorher auf `main` veröffentlicht sein. Ohne
`notify_existing`-Eingabe führt der API-Aufruf einen normalen Poll aus; diese
Eingabe darf für den regulären Zeitplan nicht auf `true` gesetzt werden.

In cron-job.org einen HTTP-Job mit diesen Werten anlegen:

- Methode: `POST`
- URL: `https://api.github.com/repos/j-schuhmann/gensearch/actions/workflows/monitor.yml/dispatches`
- Header `Accept`: `application/vnd.github+json`
- Header `Authorization`: `Bearer <fine-grained-token>`
- Header `X-GitHub-Api-Version`: `2026-03-10`
- Header `Content-Type`: `application/json`
- Body: `{"ref":"main"}`

Der fine-grained token sollte nur Zugriff auf dieses Repository und die
Repository-Berechtigung **Actions: write** haben. Den Token nur im
Authorization-Header als geschützten Wert in cron-job.org speichern, nie in
einer URL oder im Repository.

Den Zeitplan auf UTC, Montag bis Freitag, Stunden 05 bis 18 und die Minuten
07, 17, 27, 37, 47 und 57 setzen, damit er dem bisherigen GitHub-Zeitplan
entspricht. Solange beide Zeitpläne aktiv sind, können doppelte Poll-Läufe
entstehen; die Concurrency-Einstellung serialisiert sie und der Status-Cache
verhindert normalerweise doppelte Benachrichtigungen. Nach erfolgreichem Test
kann der GitHub-`schedule`-Trigger entfernt werden, wenn cron-job.org der einzige
Zeitplan sein soll.

## Quellenhinweise

SOZIALBAUs öffentliche Liste „Sofort verfügbar“ wird ohne Anmeldung über den
Seitenaufruf und dessen öffentliche AJAX-Navigation abgerufen. Dabei werden
höchstens zwei Ergebnisseiten gelesen; weitere Ergebnisseiten bleiben
unberücksichtigt. Die Seite stellt keinen stabilen Einzel-Link pro Wohnung
bereit; die Telegram-Nachricht verlinkt deshalb auf die Angebotsliste und nennt
Adresse und Objektdaten. Zwischen SOZIALBAU-Aufrufen sowie zwischen den übrigen
Anbietern liegen mindestens 1,5 Sekunden. ÖSW erlaubt pro Abruf nur eine
Zimmeranzahl; der Monitor fragt deshalb 3 und 4 Zimmer einzeln ab. Bei Quellen
mit Zimmer-Spannen wird die Spanne angezeigt und ein Treffer gewertet, wenn sie
die Zimmer-Untergrenze erfüllt. Bei Änderungen am HTML-Markup müssen die Parser
in `monitor.py` angepasst werden. Bei einem HTTP-Timeout wird die betroffene
Quelle protokolliert und für diesen Lauf übersprungen; ebenso wird bei HTTP 403
die betroffene Quelle als zugriffsverweigert protokolliert und übersprungen.
Die übrigen Quellen werden weiter abgefragt. Andere Abruffehler bleiben
sichtbar und brechen den Lauf ab.
