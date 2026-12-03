# Programmazione oraria: più orari e azioni vere

## Il problema

La pagina Ore permette un solo orario e pretende l'ID di un codice scritto a mano. Il motore
(`app/services/scheduler.py`) già esegue più trigger e più passi per routine, ma l'esperienza
utente non lo espone e i passi disponibili sono troppo tecnici.

## Cosa vede l'utente

Form "Nuova programmazione":

1. Nome.
2. Uno o più orari (`07:00`, `19:00`, ...). Le stesse azioni partono a ogni orario.
3. Giorni Lun-Dom, con scorciatoie Feriali e Tutti.
4. Azioni in sequenza:
   - Telecomando: telecomando + nome di un tasto imparato (accensione, caldo, freddo, ventola,
     spento, oppure un tasto qualunque).
   - Clima: condizionatore + gradi 16-30, con la casella "poi attiva Segui". Invia il frame
     appreso riscrivendo il byte di temperatura, quindi imposta un vero setpoint; se la casella
     e' spuntata, l'azione produce anche un passo `follow_me_enable`.
   - Segui: attiva o disattiva un profilo Follow Me. L'attivazione invia subito anche il frame
     di attivazione.
   - Attesa: N secondi tra due comandi.
5. Politica in caso di ritardo: ignora, oppure recupera entro 15 minuti.

L'azione Clima compare solo per i condizionatori con un frame Midea riconosciuto: per gli altri
il telecomando funziona solo tramite i tasti imparati.

L'elenco mostra, per ogni routine: orari, giorni, azioni in italiano, interruttore acceso/spento
ed eliminazione.

## Modello dati

Nessuna tabella nuova. Si estende il vocabolario dei passi:

| tipo | parametri | effetto |
|---|---|---|
| `send_code` | `code_id` | invariato |
| `send_code_name` | `remote_id`, `name` | cerca il codice per nome sul telecomando e lo invia |
| `climate_temp` | `remote_id`, `temperature_c` | riscrive la temperatura nel frame Midea attivo del telecomando e lo invia |
| `follow_me_enable` | `profile_id` | abilita e attiva subito Follow Me |
| `follow_me_disable` | `profile_id` | disabilita Follow Me |
| `wait` | `seconds` | invariato |

`send_code_name` evita che reimparare un tasto rompa le routine gia' salvate: l'ID del codice
cambia, il nome no.

La migrazione `007_routine_step_types.sql` ricrea `routine_steps` con il nuovo vincolo `CHECK`;
SQLite non permette di modificare un CHECK sul posto.

La routine ha gia' un solo elenco di passi condiviso da tutti i trigger: gli orari multipli non
richiedono modifiche al modello.

## Backend

- `app/services/midea.py`: porting Python di `withMideaTemp` (estrazione bit, nibble di
  temperatura, complemento, ricodifica pulsazioni) e di `is_midea_active_frame`.
- `Scheduler._run_step` gestisce i nuovi tipi tramite un `StepRunner` iniettato, cosi' i test
  restano senza hardware.
- `follow_me_enable` chiama `enable` e poi `activate`: beep all'orario giusto.
- Validazione in creazione: `send_code_name` deve trovare il codice, `climate_temp` deve trovare
  un frame Midea attivo sul telecomando, `profile_id` deve esistere. Errore 422 con
  `translation_key` dedicata.
- `PATCH /api/routines/{id}` con `{enabled}` per l'interruttore.
- `GET /api/routines` restituisce anche `triggers` e `steps`, cosi' la lista e' completa in una
  sola richiesta.
- `DELETE` gia' presente.

## Frontend

- `api.ts`: tipi `Trigger`, `Step`, forma estesa di `Routine`, `createRoutine` con liste,
  `updateRoutineEnabled`.
- `RoutinesView.vue` riscritta come compositore: orari multipli, giorni, righe di azione con
  selettore telecomando/tasto, clima/gradi con casella "poi attiva Segui", segui, attesa;
  anteprima testuale delle azioni.
- Carica dispositivi, telecomandi e codici per popolare i selettori; il clima compare solo per
  telecomandi con un frame Midea riconosciuto.
- i18n italiano per tutte le nuove stringhe, senza gergo tecnico.

## Test

- Unit: `withMideaTemp` equivalente a quello TypeScript; `climate_temp` invia il frame con la
  temperatura giusta; `send_code_name` trova il codice; `follow_me_enable` chiama enable e
  activate; errore di validazione quando il tasto o il frame mancano.
- HTTP: creazione con due orari e tre azioni, `PATCH` dell'interruttore, elenco con
  `triggers`/`steps`.
- Frontend: test di `RoutinesView` con API mockata per la costruzione del payload.

## Fuori perimetro

Modifica completa di una routine esistente, fasce con ripetizione ogni N minuti, trigger basati
sui sensori, notifiche.
