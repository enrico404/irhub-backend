# IRHub · backend

Il cervello di casa: un servizio locale che parla con i telecomandi a infrarossi
BroadLink e con i sensori di temperatura, esegue le routine agli orari stabiliti e
serve la pagina che apri dal telefono.

Gira su un computer o un Raspberry nella rete di casa. Nessun cloud, nessun account:
i comandi escono solo dalla tua rete locale.

## Perché esiste

Un condizionatore comandato da un telecomando a infrarossi non sa che temperatura c'è
nella stanza. IRHub chiude quel cerchio: legge un sensore, decide, e manda il frame
infrarosso giusto. È la logica che l'app ufficiale BroadLink non offre — «se in
soggiorno ci sono 26 gradi, metti il clima a 24» — espressa come routine a orario o
come inseguimento continuo della temperatura (Follow Me).

## Cosa c'è dentro

| | |
| --- | --- |
| **Dispositivi** | BroadLink RM3 mini e RM4 mini. Scoperta in rete, salvataggio, test di raggiungibilità |
| **Codici IR** | Apprendimento dal telecomando originale (fino a 60 s), invio, importazione, esportazione |
| **Clima** | Codec dei frame **Midea** per temperatura, modalità e ventola |
| **Sensori** | TP-Link Tapo (H100/H110/H200/H500), `http_json`, `push` e `manual`, con retention a 30 giorni |
| **Routine** | Orari settimanali, più passi per routine, `skip` o `recover` dopo un fermo, fuso `Europe/Rome` |
| **Follow Me** | Un profilo lega dispositivo, sensore e codec e rincorre la temperatura stanza per stanza |
| **Pagina** | Serve la build del frontend, così il telefono apre tutto da un indirizzo solo |

## Come è fatto

Hexagonal, con le dipendenze che puntano verso l'interno:

```
app/
  domain/          record, errori e impostazioni — nessun import esterno
  services/        le regole: routine, sensori, follow me, codec, telecomandi
  adapters/        BroadLink, Tapo, SQLite, migrazioni
  api/             le rotte FastAPI
  web.py           la pagina del frontend
```

`app/domain` e `app/services` sono coperti dai test al 85% e non toccano mai la rete:
gli adapter si sostituiscono con un doppio in memoria. È per questo che la suite gira
in pochi secondi senza hardware collegato.

## Avvio

Serve Python 3.11 o superiore e [uv](https://docs.astral.sh/uv/).

```powershell
uv sync --all-groups --frozen
uv run python scripts/task.py install
copy .env.example .env
uv run python scripts/task.py run
```

All'avvio stampa l'indirizzo da aprire sul telefono, per esempio
`http://192.168.1.20:8000`. Il telefono deve stare sulla stessa rete Wi-Fi.

Con `make` installato, gli stessi comandi sono `make install` e `make run`.

## Docker

Un solo container serve la pagina e l'API. Il database sta nel volume `irhub-data`, quindi un aggiornamento non lo cancella. Il tetto di memoria del container è 256 MB.

```powershell
copy .env.example .env
npm run deploy
```

Lo stesso comando, dalla cartella del frontend, fa la stessa cosa. `DEPLOY_HOST` vuoto pubblica la porta su questo computer e stampa anche l'indirizzo da aprire sul telefono, nella stessa Wi-Fi.

Prima di quell'indirizzo, compila `ACCESS_TOKEN` (se è vuota, il deploy ne scrive una) e sul telefono incollala in Impostazioni. `BROADLINK_DRIVER=real` parla con i dispositivi veri.

Per il Raspberry compila là, via SSH, e usa la rete della macchina così i BroadLink rispondono alla scoperta. In `.env`:

```text
DEPLOY_HOST=192.168.1.50
DEPLOY_USER=il-tuo-utente
```

L'utente SSH deve poter usare Docker senza password. Poi di nuovo `npm run deploy`: ricostruisce l'immagine e ricrea il container. Dentro il container l'ascolto è su `0.0.0.0` e il database è `/data/irhub.sqlite3`, qualunque sia `HOST` o `DATABASE_PATH` nel file.

| Comando | Effetto |
| --- | --- |
| `dev` | Ricarica automatica, porta 8000 |
| `test` | pytest |
| `lint` | ruff, formato e mypy strict |
| `build` | Ambiente senza dipendenze di sviluppo |
| `check` | lint, mypy, test e copertura minima |

## Configurazione

Copia `.env.example` in `.env`. Le variabili d'ambiente del processo vincono sul file.

| Variabile | Predefinito | Significato |
| --- | --- | --- |
| `HOST` | `0.0.0.0` | Indirizzo di ascolto. `127.0.0.1` limita la pagina a questo computer |
| `ALLOW_PUBLIC_BIND` | `1` | `0` rifiuta `0.0.0.0` e `::` |
| `PORT` | `8000` | Porta TCP |
| `DATABASE_PATH` | `data/irhub.sqlite3` | File SQLite |
| `ACCESS_TOKEN` | vuoto | Token Bearer. Se manca, l'app parte e lo segnala nel log |
| `BROADLINK_DRIVER` | `fake` | `fake` in memoria, `real` per l'hardware |
| `WIFI_PROVISIONING` | `1` | Invia le credenziali Wi-Fi a un dispositivo in modalità AP |
| `DEPLOY_HOST` | vuoto | Macchina del container. Vuoto: questo computer. Un IP: il Raspberry, via SSH |
| `DEPLOY_USER` | vuoto | Utente SSH, obbligatorio se `DEPLOY_HOST` è impostato |
| `DEPLOY_SSH_PORT` | `22` | Porta SSH della macchina di destinazione |
| `DEPLOY_NETWORK` | vuoto | `bridge` su questo PC, `host` sul Raspberry. Vuoto sceglie da solo |

`.env` è ignorato da Git. Non mettere segreti nel repository.

## L'hardware

Per il controllo locale il dispositivo va **sbloccato** nell'app ufficiale BroadLink,
e il computer deve stare sulla stessa rete. Se è ancora bloccato, l'API risponde
`errors.device.locked`.

Il tick IR della libreria `python-broadlink` è **32,84 µs**, non il valore approssimato
30,45: il round-trip perde un po' di precisione, come nella libreria stessa.

## Attenzione a cosa esponi

Il server ascolta sulla rete di casa, quindi chi è su quel Wi-Fi raggiunge la pagina.
Senza `ACCESS_TOKEN` l'app è aperta a chiunque sia connesso: il log lo segnala
all'avvio. Imposta un token, oppure `HOST=127.0.0.1` per tenerla sul singolo computer.

La password Wi-Fi non viene mai scritta né nel database né nei log. Il token del
WebSocket viaggia nella query perché un browser non può mandare `Authorization`
all'apertura della connessione.

## Limiti noti

Restano fuori RM Pro, radio e prese, il cloud BroadLink, più utenti, i trigger di
routine basati sui sensori e le notifiche. Il codec `protocol` incluso è sintetico e
non riproduce il protocollo di una marca: il frame I FEEL reale non è noto e non viene
inventato. I test normali non toccano la rete; `pytest --hardware` esegue anche la
scoperta reale.

## Il resto del progetto

Il frontend è in [irhub-frontend](https://github.com/enrico404/irhub-frontend):
l'interfaccia Vue che questo processo serve. Le due parti comunicano via REST e
WebSocket sotto `/api`.
