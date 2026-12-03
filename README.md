# IRHub backend

API locale per amministrare i telecomandi a infrarossi BroadLink **RM3 mini** e **RM4 mini**, con routine e Follow Me / I FEEL.

Questo repository è **solo il backend**. Il frontend sta nella cartella sorella `frontend` e ha un repository Git proprio. Non c'è un remoto: niente `origin`, niente push.

Sono pronti configurazione, salute del servizio, SQLite, codifica IR, dispositivi RM mini, codici, sensori, routine e Follow Me. L'interfaccia completa arriva dopo.

## Requisiti

- Python 3.11 o superiore
- [uv](https://docs.astral.sh/uv/)

Su questo PC lo sviluppo usa CPython 3.14. Il vincolo del progetto resta `>=3.11`, così Raspberry Pi OS può usare il Python di sistema.

## Installazione sul PC

Dalla cartella `backend`:

```powershell
uv sync --all-groups --frozen
uv run python scripts/task.py install
copy .env.example .env
uv run python scripts/task.py run
```

All'avvio il programma stampa l'indirizzo da aprire sul telefono, per esempio `http://192.168.1.20:8000`. Il telefono deve essere sulla stessa rete Wi-Fi. Su questo computer la stessa pagina è `http://127.0.0.1:8000`. `GET /api/health` risponde `{"status":"ok"}`.

`scripts/task.py install` copia anche l'hook Git `pre-commit`, che esegue lint, type check e test prima di ogni commit.

Su Linux, Raspberry Pi e Termux, se `make` è installato, gli stessi comandi sono:

```sh
make install
make run
make check
```

| Comando | Effetto |
| --- | --- |
| `install` | Dipendenze bloccate dal lockfile, più l'hook Git |
| `dev` | Ricarica automatica, in ascolto sulla rete di casa, porta `8000` |
| `test` | pytest |
| `lint` | ruff, formato e mypy strict |
| `build` | Ambiente di esecuzione senza dipendenze di sviluppo |
| `run` | Avvio con host e porta letti dalla configurazione |
| `check` | lint, mypy, test e copertura minima 85% su `app/domain` e `app/services` |

Senza `make`: `uv run python scripts/task.py <comando>`.

`build` toglie dal virtualenv gli strumenti di test. Per tornare a sviluppare: `uv sync --all-groups --frozen`.

## Configurazione

Copiare `.env.example` in `.env`. Le variabili d'ambiente del processo vincono sul file.

| Variabile | Predefinito | Significato |
| --- | --- | --- |
| `HOST` | `0.0.0.0` | Indirizzo di ascolto. `127.0.0.1` limita la pagina a questo computer |
| `ALLOW_PUBLIC_BIND` | `1` | `0` rifiuta `0.0.0.0` e `::` |
| `PORT` | `8000` | Porta TCP |
| `DATABASE_PATH` | `data/irhub.sqlite3` | File SQLite dei dispositivi e, più avanti, di codici e routine |
| `ACCESS_TOKEN` | vuoto | Token Bearer. Se manca, l'app parte e scrive un avviso nel log. `GET /api/health` resta pubblico |
| `BROADLINK_DRIVER` | `fake` | `fake` per il driver in memoria, `real` per i dispositivi sulla rete |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |
| `STATUS_INTERVAL_SECONDS` | `30` | Ogni quanti secondi i dispositivi salvati vengono ricontrollati |
| `WIFI_PROVISIONING` | `1` | `0` lo spegne. Invia le credenziali Wi-Fi a un dispositivo in modalità AP. La password non viene salvata |

Il file `.env` è ignorato da Git. Non mettere segreti nel repository.

## BroadLink

Per il controllo locale il dispositivo va **sbloccato** nell'app ufficiale BroadLink, e il computer che esegue il backend deve essere sulla stessa rete. Se il dispositivo è ancora bloccato, l'API risponde con la chiave `errors.device.locked` e il messaggio «Sblocca il dispositivo nell'app BroadLink e riprova».

Con `BROADLINK_DRIVER=real` il backend usa `python-broadlink` 0.19.0. La scoperta e i comandi verso l'hardware non partono durante i test normali: servono `uv run pytest --hardware`. RM mini 3 (`0x2737`) e RM4 mini, compreso RM4C mini, si possono salvare. Prese, RM Pro e tipi sconosciuti vengono mostrati come non supportati e non entrano nel database.

Il tick IR della libreria è **32,84 µs**, non il valore approssimato 30,45. La codifica è in `app/ir/frames.py` e il round-trip perde precisione: è lo stesso comportamento della libreria.

Quando `ACCESS_TOKEN` è impostato, le API dei dispositivi richiedono `Authorization: Bearer <token>`. Il WebSocket è `/api/ws?token=<token>`. La password Wi-Fi, se il provisioning è acceso, non viene scritta nel database né nel log.

Un telecomando si aggiunge a un dispositivo già salvato. L'apprendimento dura al massimo 60 secondi (30 di default) e si può annullare. Mentre un dispositivo impara o trasmette, un secondo comando riceve `errors.device.busy`. L'importazione di più di 200 codici è rifiutata e un file con un frame non valido non salva nulla. L'interfaccia può contare i secondi da sola: l'evento `learn.started` contiene `timeout_seconds`.

## Test

```powershell
uv run python scripts/task.py check
```

I test normali non usano la rete né l'hardware. La copertura richiesta vale per il dominio e i servizi, non per gli adapter HTTP. `pytest --hardware` esegue anche la scoperta reale.

## Dipendenze su ARM e Termux

Verifica fatta il 2 dicembre 2026, versione `pydantic-core` 2.50.5.

- **PC Windows x64, CPython 3.14.3:** installazione eseguita. `fastapi`, `pydantic-core`, `broadlink`, `cryptography` e `uvicorn` si installano da wheel.
- **Raspberry Pi OS 64-bit (glibc, aarch64):** PyPI pubblica wheel `manylinux` per `pydantic-core` e, nella risoluzione di questo lockfile, per `cryptography`. L'installazione non è stata eseguita su un Raspberry.
- **Termux (Android, non glibc):** le wheel PyPI non sono utilizzabili. `pydantic-core` e `cryptography` vanno installate dal [Termux User Repository](https://termux-user-repository.github.io/pypi/), per esempio con `--extra-index-url https://termux-user-repository.github.io/pypi/`. L'installazione non è stata eseguita su un telefono. Se quel passaggio fallisce sul dispositivo, l'alternativa è abbandonare FastAPI e usare Starlette senza `pydantic-core`. Per ora il backend resta su FastAPI.

`broadlink` 0.19.0 è Python puro e dipende da `cryptography`.

## Routine, sensori e Follow Me

Una routine ha gli stessi passi a ogni orario: per «caldo a mezzogiorno» e «spegnimento alle 21:30» servono due routine. I giorni vanno da lunedì `0` a domenica `6`, fuso `Europe/Rome`. Il 29 marzo 2026 alle 02:30 non esiste e l'orario viene saltato. Il 25 ottobre 2026 alle 02:30 esiste due volte e scatta solo la prima. Una routine parte se il controllo arriva entro 5 minuti dall'orario, così un dispositivo o un sensore lento non fa saltare il comando. Se l'app era spenta, `skip` non recupera; `recover` esegue se il ritardo è entro i minuti indicati, anche a cavallo della mezzanotte. La pagina Ore mostra la prossima esecuzione e gli ultimi tre esiti di ogni routine, e permette di modificarla senza cancellarla. Un passo fallito spegne il Follow Me acceso da quella stessa esecuzione e non blocca le altre routine.

Un sensore `push` o `manual` manda la temperatura a `POST /api/sensors/{id}/readings` con lo stesso token dell'API. Un sensore `http_json` indica nel config `url`, `temperature_key` e, se serve, `humidity_key` e `headers`: non è legato a una marca. Gli URL `file:` sono rifiutati. Il Bluetooth è solo un segnaposto: la risposta è `errors.sensor.ble`. Le letture più vecchie di `SENSOR_RETENTION_DAYS` (30 di default) vengono cancellate.

Follow Me collega un dispositivo, un sensore e un codec. L'intervallo va da 60 a 600 secondi (60 di default). Una lettura più vecchia di `stale_after_seconds` (900 di default) mette il profilo in `degraded`: si smette di inviare, oppure si manda una sola volta il codice di spegnimento indicato. Fuori dall'intervallo −10…50 °C non parte nessun frame di temperatura. Tra due frame infrarossi passano almeno 20 secondi. Su un dispositivo può essere attivo un solo profilo. `dry_run` prepara il frame senza trasmetterlo. Il codec `lookup_table` sceglie il frame appreso più vicino, entro la tolleranza. Il codec `protocol` di questo progetto è sintetico: scala, offset e checksum a somma. Non è il protocollo di una marca. Il frame I FEEL reale non è noto e non viene inventato.

## Sicurezza

Il server ascolta sulla rete di casa, così il telefono sullo stesso Wi-Fi apre la pagina. `HOST=127.0.0.1` lo limita a questo computer. `ALLOW_PUBLIC_BIND=0` rifiuta `0.0.0.0` e `::`. Senza token l'app è aperta a chi è sulla stessa rete: il log lo segnala all'avvio. La password Wi-Fi non viene salvata né scritta nei log. L'import di codici si ferma sopra i 200. Gli URL dei sensori accettano solo `http` e `https`. Il token del WebSocket sta nella query perché il browser non può mandare `Authorization` sull'apertura: va bene solo in locale. I frame infrarossi di Follow Me rispettano i 20 secondi di distanza.

## Cosa non c'è ancora

PWA e la guida di installazione da copiare su Raspberry e Termux. La pagina per il telefono è servita da questo processo, dalla build in `../frontend/dist`. Il tema segue quello di sistema (chiaro o scuro) su Windows, iPhone e Android. Lo schema è in `docs/ARCHITECTURE.md`. I frame catturati si analizzano con `uv run python tools/analyze_frames.py` o `POST /api/codecs/analyze`. La procedura è in `docs/IFEEL_CAPTURE_GUIDE.md`. Il file `tools/fixtures/captures.jsonl` è sintetico. Restano fuori RM Pro, radio, prese, cloud BroadLink, più utenti, trigger di routine sul sensore e notifiche.
