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

## Cosa resta fuori

RM Pro, radio, prese, cloud BroadLink, più utenti, trigger di routine basati sul sensore e notifiche. Il Bluetooth dei sensori risponde `501`. L'isolamento Wi-Fi del router non è verificato: se il telefono non vede l'RM mini, l'indirizzo IP va inserito a mano dalla rete che lo raggiunge.
