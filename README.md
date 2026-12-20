# Österreichischer GBV-Angebotsmonitor

Ein Python-Monitor fragt öffentliche Angebotslisten von GESIBA, Heimbau, BWSG
und Wien-Süd ab, wendet Filter aus `config.json` an und sendet neu gefundene
Treffer als Telegram-Direktnachricht mit Link zum Inserat. Er benötigt keine
zusätzlichen Python-Pakete.

## Einrichtung

1. Das Repository auf GitHub **privat** anlegen und die Dateien hochladen.
2. Mit dem Bot in Telegram einmal `/start` senden und die Chat-ID ermitteln.
3. Unter **Settings → Secrets and variables → Actions** diese Repository-Secrets
   anlegen:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
4. Unter **Actions** den Workflow aktivieren.
5. Filter in `config.json` setzen und committen. `null` bzw. leere Listen
   bedeuten keine Einschränkung. Unterstützt werden `locations`,
   `max_monthly_cost`, `max_purchase_price`, `min_area_m2`, `max_area_m2`,
   `min_rooms`, `max_rooms`, `include_keywords` und `exclude_keywords`.

Lokal kann die Auswertung ohne Telegram-Versand und ohne Statusänderung geprüft
werden:

```powershell
python monitor.py --dry-run
```

Für einen echten lokalen Versand müssen dieselben beiden Umgebungsvariablen
gesetzt sein. Eine Nachricht wird erst nach erfolgreichem Telegram-Versand als
gesendet gespeichert.

## Zeitplan und Kontingent

Der Workflow startet werktags alle zehn Minuten zwischen 05:00 und 18:50 UTC.
`monitor.py` verarbeitet Angebote nur montags bis freitags zwischen 06:00 und
20:59 Uhr Wiener Ortszeit. Da GitHub-Cron UTC verwendet, läuft der Abruf im
Winter ungefähr von 06:00 bis 19:50 Uhr und im Sommer von 07:00 bis 20:50 Uhr
Wiener Zeit. Das sind höchstens 84 geplante Läufe pro Arbeitstag bzw. bei 23
Arbeitstagen 1.932 Läufe im Monat.
Der Job ist auf eine Minute begrenzt; damit bleibt er unter 2.000 abgerechneten
Minuten, sofern die Begrenzung nicht häufig erreicht wird. GitHub kann
geplante Läufe verzögern oder auslassen; der Zeitplan ist keine
Echtzeitgarantie.

Der Workflow speichert den Deduplizierungsstatus in GitHub Actions Cache. Der
Cache ist nicht als dauerhafte Datenbank garantiert; nach einem Cache-Verlust
können bereits vorhandene Treffer erneut gemeldet werden.
Beim ersten erfolgreichen Lauf werden alle bereits vorhandenen Angebote, die
still den Filtern entsprechen, nur als Ausgangsbestand gespeichert und nicht
gemeldet. Benachrichtigungen beginnen mit Angeboten, die danach neu erscheinen.

## Quellenhinweise

Die SOZIALBAU-Angebotsplattform zeigt ohne Anmeldung keine Angebote. Sie ist
deshalb in `config.json` deaktiviert; der Monitor versucht nicht, Registrierung
oder Login zu umgehen. Die anderen Seiten werden mit einem identifizierenden
User-Agent und mindestens 1,5 Sekunden Abstand zwischen den Abrufen angefragt.
Bei Änderungen am HTML-Markup müssen die Parser in `monitor.py` angepasst
werden.
