# IRHub backend

API locale per amministrare i telecomandi a infrarossi BroadLink **RM3 mini** e **RM4 mini**, con le routine e la funzione Follow Me / I FEEL previste nelle fasi successive.

Questo repository è **solo il backend**. Il frontend sta nella cartella sorella `frontend` e ha un repository Git proprio. Non c'è un remoto: niente `origin`, niente push.

La Fase 0 è lo scheletro: configurazione, endpoint di salute, driver finto e controlli locali. Il driver reale, i dispositivi, i codici IR e Follow Me arrivano dopo.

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

L'API ascolta `http://127.0.0.1:8000`. `GET /api/health` risponde `{"status":"ok"}`. La documentazione interattiva è su `http://127.0.0.1:8000/docs`.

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
| `dev` | Ricarica automatica, sempre su `127.0.0.1:8000` |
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
| `HOST` | `127.0.0.1` | Indirizzo di ascolto. `0.0.0.0` e `::` sono rifiutati |
| `ALLOW_PUBLIC_BIND` | `0` | `1` per accettare un host pubblico, solo se lo si vuole davvero |
| `PORT` | `8000` | Porta TCP |
| `DATABASE_PATH` | `data/irhub.sqlite3` | File SQLite, usato dalle fasi successive |
| `ACCESS_TOKEN` | vuoto | Token Bearer. Se manca, l'app parte e scrive un avviso nel log |
| `BROADLINK_DRIVER` | `fake` | `fake` per il driver in memoria, `real` non è ancora disponibile |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |

Il file `.env` è ignorato da Git. Non mettere segreti nel repository.

## BroadLink

Per il controllo locale il dispositivo va **sbloccato** nell'app ufficiale BroadLink, e il computer che esegue il backend deve essere sulla stessa rete. In questa fase non viene inviato alcun segnale: `BROADLINK_DRIVER=real` si rifiuta di avviare finché il driver hardware non è implementato.

Libreria verificata: `broadlink` 0.19.0. Le firme usate dal futuro driver sono coperte da `tests/test_broadlink_library.py` (`discover`, `hello`, `setup`, `ping`, `enter_learning`, `check_data`, `send_data` su RM mini 3 e RM4 mini).

## Test

```powershell
uv run python scripts/task.py check
```

I test non usano la rete né l'hardware. La copertura richiesta vale per il dominio e i servizi, non per gli adapter HTTP.

## Dipendenze su ARM e Termux

Verifica fatta il 2 dicembre 2026, versione `pydantic-core` 2.50.5.

- **PC Windows x64, CPython 3.14.3:** installazione eseguita. `fastapi`, `pydantic-core`, `broadlink`, `cryptography` e `uvicorn` si installano da wheel.
- **Raspberry Pi OS 64-bit (glibc, aarch64):** PyPI pubblica wheel `manylinux` per `pydantic-core` e, nella risoluzione di questo lockfile, per `cryptography`. L'installazione non è stata eseguita su un Raspberry.
- **Termux (Android, non glibc):** le wheel PyPI non sono utilizzabili. `pydantic-core` e `cryptography` vanno installate dal [Termux User Repository](https://termux-user-repository.github.io/pypi/), per esempio con `--extra-index-url https://termux-user-repository.github.io/pypi/`. L'installazione non è stata eseguita su un telefono. Se quel passaggio fallisce sul dispositivo, l'alternativa è abbandonare FastAPI e usare Starlette senza `pydantic-core`. Per ora il backend resta su FastAPI.

`broadlink` 0.19.0 è Python puro e dipende da `cryptography`.

## Cosa non c'è ancora

Dispositivi, codici IR, sensori, routine, Follow Me, interfaccia completa, PWA e la guida di installazione dettagliata per Raspberry e Termux. Quelle parti sono le fasi successive.
