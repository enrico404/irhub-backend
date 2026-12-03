# Architettura

IRHub è un servizio locale. Il backend Python parla con gli RM mini sulla rete di casa. Il frontend Vue è un'interfaccia mobile. I due repository restano separati e senza remoto.

## Confini

- `app/domain` valida i dati e non conosce SQLite né la libreria BroadLink.
- `app/services` applica le regole: un dispositivo alla volta per imparare o trasmettere, una routine alla volta isolata dalle altre, un solo Follow Me attivo per dispositivo, almeno 20 secondi tra due frame.
- `app/adapters` contiene SQLite, il driver finto, il driver `broadlink` 0.19.0 e il client HTTP dei sensori.
- `app/api` traduce gli errori in `{code, message, translation_key}`. La salute è pubblica. Le altre rotte chiedono il token se `ACCESS_TOKEN` è impostato.

Il clock è iniettabile. I confronti di orario usano UTC, perché in `Europe/Rome` l'ora ripetuta di ottobre non si vede sottraendo due datetime con lo stesso fuso.

## Follow Me

Il profilo unisce dispositivo, sensore e codec. `dry_run` prepara il frame e non chiama il driver. `lookup_table` sceglie il frame appreso più vicino, entro la tolleranza. `protocol` è un codec sintetico con scala, offset e checksum a somma: non è il protocollo di una marca. Il frame I FEEL reale si aggiunge solo dopo una cattura, con `docs/IFEEL_CAPTURE_GUIDE.md`.

Se la lettura è più vecchia di `stale_after_seconds`, il profilo passa a `degraded`. Senza codice di riserva smette di trasmettere. Con un codice di spegnimento lo manda una sola volta.

## Routine

Una routine ha uno o più orari (`routine_triggers`) e **ogni orario ha le sue azioni**
(`routine_steps.trigger_id`): l'inizio accende, la fine spegne, e una modifica a un orario non
tocca gli altri. I passi sono:

| tipo | parametri | effetto |
|---|---|---|
| `send_code` | `code_id` | invia un codice per identificatore |
| `send_code_name` | `remote_id`, `name` | invia l'ultimo codice con quel nome, così reimparare un tasto non rompe la routine |
| `climate_temp` | `remote_id`, `temperature_c` | riscrive i gradi nel frame Midea del telecomando e lo invia |
| `follow_me_enable` | `profile_id` | abilita e attiva subito Follow Me |
| `follow_me_disable` | `profile_id` | disabilita Follow Me |
| `wait` | `seconds` | attesa fra due comandi |

Ogni orario deve avere almeno un passo: un orario vuoto è rifiutato al salvataggio
(`errors.routine.time_steps`), non alle sette del mattino. La migrazione `008_steps_per_trigger`
ha copiato le azioni condivise su tutti gli orari delle routine già salvate, che quindi continuano
a fare esattamente quello che facevano.

`climate_temp` funziona solo sui condizionatori Midea: `app/services/midea.py` estrae i bit, cambia
il nibble della temperatura e il suo complemento, poi ricodifica le pulsazioni. Per gli altri
condizionatori si usano i tasti imparati con `send_code_name`. Il controllo avviene al salvataggio,
non alle sette del mattino.

### Puntualità e recupero

Le routine hanno un orologio proprio (`monitor_routines`), separato dal ping dei dispositivi e dal
polling dei sensori: un hub lento non sposta più l'ora del comando. Una routine parte se il tick
arriva entro `LATE_WINDOW` (5 minuti) dal suo orario, oppure entro la finestra di recupero se la
politica è `recover`. Il ritardo si misura sull'occorrenza più recente, quindi una routine delle
23:50 recupera anche dopo mezzanotte. Le occorrenze sono registrate in `scheduler_slots` per
`(routine_id, trigger_id, data locale)`: modificare una routine ricrea i trigger ma conserva gli
slot già decisi per lo stesso orario, così una modifica non ripete il comando appena inviato.

`GET /api/routines` restituisce anche `next_run_at` e `recent_runs` (gli ultimi tre esiti), e ogni
esecuzione pubblica `routine.ran` sul WebSocket.

## Tema

Il frontend segue `prefers-color-scheme`: chiaro e scuro, senza interruttore. Lo stile usa variabili
CSS; `--accent-text`, `--accent-strong` e `--accent-solid` sono i toni che garantiscono il contrasto
AA sulle superfici chiare, dove `--accent` da solo si ferma a 3,7:1. `src/theme.ts` aggiorna
`theme-color` e la barra di stato iOS quando il sistema cambia tema, perché iOS non legge
l'attributo `media` su quel tag. Il telecomando nella pagina Clima resta scuro in entrambi i temi:
rappresenta un oggetto fisico.

## Cosa resta fuori

RM Pro, radio, prese, cloud BroadLink, più utenti, trigger di routine basati sul sensore e notifiche. Il Bluetooth dei sensori risponde `501`. L'isolamento Wi-Fi del router non è verificato: se il telefono non vede l'RM mini, l'indirizzo IP va inserito a mano dalla rete che lo raggiunge.
