# Programmazione oraria: più orari e azioni vere — piano

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans. Steps use `- [x]`.

**Goal:** La pagina Ore diventa un compositore: più orari, giorni, e azioni vere (telecomando,
clima con gradi, Segui, attesa) senza dover incollare ID.

**Architecture:** Il motore esistente (`Scheduler`, `routine_triggers`, `routine_steps`) regge
già più orari e più passi. Si aggiungono due tipi di passo (`send_code_name`, `climate_temp`),
si porta in Python la riscrittura del byte di temperatura Midea, si valida in creazione e si
riscrive la vista Vue come compositore.

**Tech Stack:** Python 3.11 / FastAPI / SQLite (migrazioni SQL), Vue 3 + TypeScript + vue-i18n,
pytest, vitest.

## Global Constraints

- Italiano per tutto il testo visibile; niente gergo tecnico, niente ID nella UI.
- `mypy --strict` su `app`, `ruff` linea 100, copertura `fail_under = 85` su `app.domain` e
  `app.services`.
- `eslint --max-warnings 0` e `vue-tsc -b` devono passare.
- Nessuna nuova dipendenza.
- I parametri dei passi viaggiano come `dict` JSON: nessun cambio di schema oltre al `CHECK`.

---

### Task 1: Riscrittura della temperatura Midea in Python

**Files:**
- Create: `backend/app/services/midea.py`
- Create: `backend/tests/test_midea.py`
- Modify: `backend/app/services/codecs.py` (`is_midea_active_frame` delega)

**Interfaces:**
- Produce: `midea_bytes(frame: bytes) -> list[int] | None`,
  `with_midea_temp(frame: bytes, temperature_c: int) -> bytes`,
  `find_midea_frame(codes: Sequence[Code]) -> bytes | None`.

- [x] Test: `with_midea_temp` cambia solo il byte di temperatura e il suo complemento; frame non
      Midea e gradi fuori tabella sollevano `IrFrameError`.
- [x] Implementazione: porting di `withMideaTemp` da `frontend/src/midea.ts`.
- [x] `is_midea_active_frame` usa `midea_bytes` (stessa semantica, un solo posto).
- [x] `uv run pytest tests/test_midea.py tests/test_remotes.py -q`.

### Task 2: Nuovi tipi di passo nel dominio

**Files:**
- Modify: `backend/app/domain/records.py` (`StepType`, `_STEP_TYPES`, `_STEP_FIELDS`,
  `_step_params`)
- Modify: `backend/tests/test_domain_records.py`

- [x] Test parametrico con `send_code_name` e `climate_temp`; rifiuto di 15 e 31 gradi.
- [x] `_step_params` valida per tipo: `send_code_name` richiede `remote_id` + `name`,
      `climate_temp` richiede `remote_id` + `temperature_c` in 16..30.
- [x] `uv run pytest tests/test_domain_records.py -q`.

### Task 3: Migrazione 007

**Files:**
- Create: `backend/app/adapters/storage/migrations/007_routine_step_types.sql`

- [x] Ricreare `routine_steps` con il nuovo `CHECK` (elenco tipi), copiando le righe esistenti.
- [x] `uv run pytest tests/test_storage.py -q` (la migrazione gira su `:memory:` ad ogni test).

### Task 4: Esecuzione dei nuovi passi

**Files:**
- Modify: `backend/app/services/scheduler.py`
- Modify: `backend/tests/test_scheduler.py`

**Interfaces:**
- Consuma: `midea.find_midea_frame`.
- Produce: `Scheduler(..., send_named=Callable[[str, str], None],
  send_temperature=Callable[[str, int], None], activate=Callable[[str], None] | None)`,
  `Scheduler.set_enabled(routine_id, enabled) -> Routine`,
  `Scheduler.find_routine(routine_id) -> Routine`.

- [x] `_run_step` gestisce `send_code_name` e `climate_temp`.
- [x] `follow_me_enable` chiama `enable` e poi `activate` (se presente).
- [x] `add_routine` valida telecomando, tasto e frame Midea **solo per i due tipi nuovi**.
      `send_code`, `follow_me_*` e `wait` restano non validati: i test esistenti li usano con
      riferimenti finti e la UI non li produce più. Chiavi: `errors.routine.button`,
      `errors.routine.no_midea`, `errors.remote.not_found`.
- [x] `set_enabled` per l'interruttore.
- [x] Test: due orari con le stesse azioni; tasto per nome; attivazione Segui; rifiuto al
      salvataggio quando il tasto o il frame mancano.
- [x] `uv run pytest tests/test_scheduler.py -q`.

### Task 5: RemoteService invia per nome e per temperatura

**Files:**
- Modify: `backend/app/services/remotes.py`
- Modify: `backend/tests/test_remotes.py`

- [x] `send_code_by_name(remote_id, name)` invia l'ultimo codice con quel nome, `CodeNotFound`
      se manca.
- [x] `send_midea_temperature(remote_id, temperature_c)` trova il frame Midea attivo, riscrive i
      gradi, invia con gli stessi eventi di `send_code` e notifica l'accensione.
- [x] Test con driver finto: frame inviato con i gradi attesi; errore chiaro senza frame Midea.
- [x] `uv run pytest tests/test_remotes.py -q`.

### Task 6: API routines

**Files:**
- Modify: `backend/app/api/routines.py`
- Modify: `backend/main` wiring in `backend/app/main.py`
- Modify: `backend/tests/test_scheduler.py` (parte HTTP)
- Modify: `backend/app/adapters/storage/database.py` (`update_routine`)

- [x] `GET /api/routines` include `triggers` e `steps`; `POST` risponde con lo stesso dettaglio.
- [x] `PATCH /api/routines/{id}` con `{enabled}`.
- [x] `main.py` passa `send_named`, `send_temperature`, `activate`.
- [x] Test HTTP: due orari + tre azioni, `PATCH` spegne, elenco con `triggers`/`steps`.
- [x] `uv run pytest -q && uv run ruff check . && uv run mypy app`.

### Task 7: Tipi e chiamate nel frontend

**Files:**
- Modify: `frontend/src/api.ts`

- [x] `RoutineTrigger`, `RoutineStep`, `Routine` con `triggers`/`steps` opzionali.
- [x] `createRoutine({ name, triggers, steps, recoverWithinMinutes })`.
- [x] `updateRoutineEnabled(id, enabled)` → `PATCH`.

### Task 8: Compositore nella pagina Ore

**Files:**
- Rewrite: `frontend/src/views/RoutinesView.vue`
- Modify: `frontend/src/i18n.ts`
- Modify: `frontend/src/style.css`
- Create: `frontend/src/views/RoutinesView.spec.ts`

- [x] Carica dispositivi, telecomandi (con nome dispositivo), codici per telecomando, profili
      Segui.
- [x] Form: nome, orari multipli (`input[type=time]` + aggiungi/togli), giorni con Feriali/Tutti,
      righe azione (select tipo + aggiungi), anteprima testuale.
- [x] Riga Telecomando: select telecomando + select funzione (nomi imparati).
- [x] Riga Clima: select condizionatore (solo con frame Midea) + gradi 16..30 + "Poi Segui"
      (profilo del dispositivo o niente).
- [x] Riga Segui: select profilo + attiva/disattiva. Riga Attesa: secondi.
- [x] Invio con controlli: almeno un orario, un giorno, un'azione; messaggi dedicati.
- [x] Elenco: orari, giorni, riepilogo azioni, interruttore, elimina.
- [x] Test vitest: due orari + clima con gradi + Segui → corpo POST atteso; interruttore → PATCH.
- [x] `npm run lint && npm test && npm run build`.

### Task 9: Documentazione

- [x] `backend/docs/ARCHITECTURE.md`: nuovi tipi di passo e significato di `climate_temp`.
- [x] Verifica finale: `make check` in backend e frontend.
