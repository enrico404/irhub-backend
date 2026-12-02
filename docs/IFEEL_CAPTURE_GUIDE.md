# Guida alla cattura dei frame I FEEL

Questa guida serve a raccogliere frame veri dal climatizzatore. Il backend non conosce il protocollo della marca e non lo inventa. I frame che arrivano da qui si analizzano solo come ipotesi: somma, XOR, somma dei nibble, complemento e CRC-8 (polinomio `0x07`, valore iniziale `0`).

## Cosa registrare

Per ogni temperatura, una riga JSON:

- `ts`: data e ora con fuso, per esempio `2026-12-02T12:00:00+01:00`
- `label`: la temperatura mostrata sul telecomando, come testo (`"21"`)
- `hex`: il frame BroadLink in esadecimale, minuscolo, senza spazi
- `pulses_us`: le durate in microsecondi restituite dalla decodifica, se le hai

Il file di esempio `tools/fixtures/captures.jsonl` è sintetico. Non va trasmesso a un climatizzatore come se fosse un comando reale.

## Come catturare

1. Avvia il backend con il driver reale e il token.
2. Metti il telecomando originale davanti all'RM mini.
3. Imposta una temperatura sul telecomando, per esempio 21 °C, e premi il tasto che il climatizzatore usa per I FEEL.
4. Chiama `POST /api/remotes/{id}/learn` con il nome `ifeel-21`.
5. Salva `frame_hex` e `pulses_us` della risposta, insieme alla temperatura.
6. Ripeti a passi di un grado, almeno da 18 a 28 °C, tenendo fermo tutto il resto (modalità, ventola, oscillazione).
7. Cattura anche il frame che attiva I FEEL, se è diverso dal frame di temperatura, e segnalo con `label` `activation`.

Se due temperature producono lo stesso hex, il byte della temperatura non è in quel frame. Se cambia un solo byte, quello è il candidato da provare in un codec `lookup_table` o, più avanti, in un codec descritto da te.

## Analisi

Dal backend:

```bash
uv run python tools/analyze_frames.py tools/fixtures/captures.jsonl
```

Oppure `POST /api/codecs/analyze` con lo stesso token delle altre API:

```json
{"frames": [{"label": "21", "hex": "010203", "pulses_us": null}]}
```

`consistent` elenca gli algoritmi che spiegano l'ultimo byte di tutti i frame. Un algoritmo coerente è un indizio, non la prova che il climatizzatore usi quel checksum. `varying` elenca gli indici dei byte che cambiano tra i frame.

Quando hai una cattura vera, si può aggiungere un codec `lookup_table` con una riga per ogni temperatura. Il codec `protocol` già presente resta un esempio sintetico.
