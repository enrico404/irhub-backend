# IRHub

IRHub è il telecomando di casa per i condizionatori collegati a un BroadLink. Dal telefono accendi, scegli i gradi e le ventole, leggi la temperatura della stanza e lasci che il clima si regoli da solo: a un orario, oppure inseguendo il sensore (Segui). Tutto resta sulla rete di casa. Non serve un cloud e non serve un account.

La gestione completa del clima, oggi, è quella dei condizionatori Arca/Midea. Accensione usa i gradi e le ventole salvati sulla schermata, e Segui calcola il segnale per ogni temperatura. Le altre marche si possono aggiungere allo stesso modo: il progetto prevede già la scelta della marca, e con un agente AI si può insegnare al codice il protocollo di una marca nuova, come è stato fatto per Arca/Midea. Finché quella marca non c'è, il tasto invia per intero il segnale imparato dal telecomando originale.

IRHub è pensato per restare acceso su un Raspberry Pi, nella stessa rete dei BroadLink e dei sensori.

## Come si avvia

Sul Raspberry Pi servono Docker e un utente SSH che possa usare Docker senza password. Il computer da cui pubblichi l'app deve avere Node.js e il client Docker, e deve raggiungere il Raspberry in SSH.

I due repository stanno uno accanto all'altro, con questi nomi:

```text
qualcosa/
  irhub-backend/
  irhub-frontend/
```

Nella cartella `irhub-backend` copia la configurazione e indica il Raspberry e i dispositivi veri:

```powershell
copy .env.example .env
```

```text
DEPLOY_HOST=192.168.1.50
DEPLOY_USER=il-tuo-utente
BROADLINK_DRIVER=real
```

`DEPLOY_HOST` è l'indirizzo del Raspberry. `DEPLOY_USER` è l'utente SSH. Poi, da `irhub-backend` oppure da `irhub-frontend`:

```powershell
npm run deploy
```

Il computer costruisce l'immagine e la avvia sul Raspberry, sulla rete della macchina, così i BroadLink si lasciano scoprire. A fine comando compare l'indirizzo da aprire sul telefono, per esempio `http://192.168.1.50:8000`. Il telefono deve stare sulla stessa Wi-Fi.

Se lanci il comando sul Raspberry stesso, lascia `DEPLOY_HOST` vuoto e scrivi `DEPLOY_NETWORK=host`.

Nell'app ufficiale BroadLink il dispositivo va sbloccato, altrimenti IRHub non può comandarlo. Senza `ACCESS_TOKEN` la pagina è aperta a chiunque sia su quella rete: per limitarla, scrivi un token nel `.env` e incollalo in Impostazioni sul telefono.

## Backend

Questo repository è il servizio. Parla con i BroadLink e con i sensori, esegue le routine agli orari stabiliti e serve la pagina del frontend, così il telefono apre tutto da un indirizzo solo.

### Cosa c'è dentro

| | |
| --- | --- |
| **Dispositivi** | BroadLink RM3 mini e RM4 mini. Scoperta in rete, salvataggio, test di raggiungibilità |
| **Codici IR** | Apprendimento dal telecomando originale (fino a 60 s), invio, importazione, esportazione |
| **Clima** | Per Arca/Midea, i bit di temperatura e ventola nel frame. Per un'altra marca, il segnale imparato per intero |
| **Sensori** | TP-Link Tapo (H100/H110/H200/H500), `http_json`, `push` e `manual`, con retention a 30 giorni |
| **Routine** | Orari settimanali, più passi per routine, `skip` o `recover` dopo un fermo, fuso `Europe/Rome` |
| **Follow Me** | Un profilo lega dispositivo, sensore e codec e rincorre la temperatura stanza per stanza |
| **Pagina** | Serve la build del frontend |

### Come è fatto

Hexagonal, con le dipendenze che puntano verso l'interno:

```text
app/
  domain/          record, errori e impostazioni — nessun import esterno
  services/        le regole: routine, sensori, follow me, codec, telecomandi
  adapters/        BroadLink, Tapo, SQLite, migrazioni
  api/             le rotte FastAPI
  web.py           la pagina del frontend
```

`app/domain` e `app/services` sono coperti dai test al 85% e non toccano mai la rete: gli adapter si sostituiscono con un doppio in memoria. È per questo che la suite gira in pochi secondi senza hardware collegato.

### Sviluppo su questo computer

Serve Python 3.11 o superiore e [uv](https://docs.astral.sh/uv/).

```powershell
uv sync --all-groups --frozen
uv run python scripts/task.py install
copy .env.example .env
uv run python scripts/task.py run
```

All'avvio stampa l'indirizzo da aprire sul telefono, per esempio `http://192.168.1.20:8000`. Con `make` installato, gli stessi comandi sono `make install` e `make run`. Per l'hardware vero, nel `.env` metti `BROADLINK_DRIVER=real`.

Il container descritto sopra tiene il database nel volume `irhub-data` e ha un tetto di memoria di 256 MB. Dentro, l'ascolto è su `0.0.0.0` e il database è `/data/irhub.sqlite3`, qualunque sia `HOST` o `DATABASE_PATH` nel file.

| Comando | Effetto |
| --- | --- |
| `dev` | Ricarica automatica, porta 8000 |
| `test` | pytest |
| `lint` | ruff, formato e mypy strict |
| `build` | Ambiente senza dipendenze di sviluppo |
| `check` | lint, mypy, test e copertura minima |

### Configurazione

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

### L'hardware

Se il BroadLink è ancora bloccato, l'API risponde `errors.device.locked`.

Il tick IR della libreria `python-broadlink` è **32,84 µs**, non il valore approssimato 30,45: il round-trip perde un po' di precisione, come nella libreria stessa.

### Attenzione a cosa esponi

Il server ascolta sulla rete di casa, quindi chi è su quel Wi-Fi raggiunge la pagina. Senza `ACCESS_TOKEN` l'app è aperta a chiunque sia connesso: il log lo segnala all'avvio. Imposta un token, oppure `HOST=127.0.0.1` per tenerla sul singolo computer.

La password Wi-Fi non viene mai scritta né nel database né nei log. Il token del WebSocket viaggia nella query perché un browser non può mandare `Authorization` all'apertura della connessione.

### Limiti noti

Restano fuori RM Pro, radio e prese, il cloud BroadLink, più utenti, i trigger di routine basati sui sensori e le notifiche. Il codec `protocol` incluso è sintetico e non è il protocollo di una marca: Arca/Midea ha il suo. I test normali non toccano la rete; `pytest --hardware` esegue anche la scoperta reale.

### Il resto del progetto

Il frontend è in [irhub-frontend](https://github.com/enrico404/irhub-frontend): l'interfaccia Vue che questo processo serve. Le due parti comunicano via REST e WebSocket sotto `/api`.
