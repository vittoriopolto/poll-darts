# PDC180 Poll Bot 🎯

Bot Telegram per i pronostici sulle partite di freccette: per ogni partita di una giornata pubblica un
sondaggio nel gruppo, registra chi vota cosa, e dopo che l'admin inserisce i vincitori genera la
classifica (+1 punto per ogni pronostico giusto), anche come immagine.

Stack: Python 3.12 · python-telegram-bot 22 · Postgres (Neon) · deploy su Render (webhook).

## Come si usa

| Dove | Comando | Cosa fa |
|---|---|---|
| privato o gruppo (admin) | `/start_event nome` | apre un evento e restituisce l'**ID evento**: tutte le giornate create da ora ne fanno parte (un evento alla volta) |
| privato o gruppo (admin) | `/end_event [ID o nome]` | chiude l'evento (senza argomenti: quello in corso). I risultati si possono inserire anche dopo |
| privato (admin) | `/eventi` | elenco eventi con numero di giornate |
| privato (admin) | `/giornata_evento ID_GIORNATA ID_EVENTO` | sposta una giornata in un altro evento (`nessuno` per toglierla) |
| privato o gruppo (admin) | `/orario_giornata ID ORARIO` | corregge l'orario di inizio (es. `/orario_giornata 6 28/11 14:00`). Se la nuova chiusura è già passata toglie i voti arrivati dopo e chiude subito i sondaggi con il messaggio nel gruppo |
| privato o gruppo (admin) | `/chiudi_sondaggi ID` | chiude subito i sondaggi della giornata e lo scrive nel gruppo (i voti già dati restano) |
| privato (admin) | `/crea_giornata` | chiede nome, partite (`GIOCATORE 1 - GIOCATORE 2`, una per riga) e orario di inizio; salva e restituisce l'**ID giornata** |
| gruppo (admin) | `/lancia_sondaggi ID` | muta il gruppo, pubblica la copertina "PDC180 POLL" e un sondaggio per partita, poi riapre il gruppo e avvisa in privato chi ha attivato 🔔 in `/impostazioni` (nel report: quanti avvisi sono partiti) |
| gruppo (admin) | `/lancia_sondaggi ID mancanti` | pubblica solo i sondaggi che non sono andati a buon fine (es. *Timed out*), senza copertina e senza mutare. Prima cancella dal gruppo l'eventuale sondaggio comparso comunque: il bot non lo conosce e i suoi voti non verrebbero contati |
| — | (automatico) | i sondaggi si chiudono **5 minuti prima** dell'inizio giornata |
| privato (admin) | `/risultati_giornata ID` | per ogni partita senza risultato: bottoni *Giocatore 1* / *Giocatore 2* / *Non disputata* / *Giornata non conclusa*. Rilanciandolo riprende da dove mancava |
| privato (admin) | `/risultati_giornata ID tutte` | ripassa tutte le partite per correggere un risultato |
| gruppo / privato | `/ranking` | classifica globale (nel gruppo: tutte le giornate lanciate in quel gruppo) |
| gruppo / privato | `/ranking_evento [ID o nome]` | classifica di un evento (default: quello in corso, o l'ultimo chiuso) |
| gruppo / privato | `/ranking_giornata [ID]` | classifica di una giornata (default: l'ultima lanciata nel gruppo) |
| gruppo / privato | `/classifica_finale [ID o nome]` | immagine col **podio** dell'evento (default: quello in corso, o l'ultimo chiuso): nome evento, date della prima e dell'ultima giornata, 1° al centro, 2° a sinistra, 3° a destra. I pari merito stanno insieme sullo stesso gradino. Da admin in privato: anteprima e bottone *📣 Manda sul gruppo* |
| gruppo / privato | `/ranking_txt`, `/ranking_evento_txt`, `/ranking_giornata_txt` | stessa classifica ma solo testo (niente immagine) e con i nomi **senza @**, così nessuno riceve notifiche |
| privato (admin) | `/giornate` | elenco giornate (dalla più recente per orario di inizio) con stato e risultati inseriti, e sotto le partite: tocca ✏️ accanto a una partita per aprire subito l'inserimento del suo risultato. Sotto l'elenco, per ogni giornata: **👀** la nasconde da `/giornate` (o la rimostra; classifiche e risultati non cambiano) e **🔀** la sposta in un'altra fase. `/giornate nascoste` elenca solo quelle nascoste |
| privato (admin) | `/giornate_pdc` | legge dal calendario PDC le partite ancora da giocare e propone una giornata per ogni giorno, con l'orario (italiano) di ogni partita: un tasto per giorno o *Crea tutte*. Compaiono solo le partite con giocatori e orario già usciti; rilanciandolo aggiunge quelle nuove (nella giornata dello stesso giorno, se non è ancora lanciata) e aggiorna gli orari cambiati. Le giornate vanno nella fase corrente. L'orario si vede in `/partite`. Nel tabellone, sempre dal calendario PDC: data e ora sopra le partite da giocare e le date di ogni turno sotto il suo nome |
| privato (admin) | `/risultato_partita ID` | dà o corregge il risultato di una sola partita (bottoni come in `/risultati_giornata`, più *Annulla*) |
| privato (admin) | `/leggi_risultati [ID]` | legge dal sito PDC i risultati mancanti delle giornate con i sondaggi lanciati (o solo della giornata ID), con le domande extra (+180, AVG, chiusura) dalle statistiche PDC, e li salva con ✅ (anche dal link 🎯 in `/giornate`). Le statistiche possono arrivare qualche ora dopo la fine: le extra in attesa si leggono rilanciando il comando |
| admin | `/start_poll` · `/stop_poll` | accende e spegne il **live score**: ogni minuto (`LIVE_POLL_SECONDS`) legge i punteggi in diretta PDC del torneo `LIVE_TOURNAMENT` (default 10873, Mondiale 2026/27) e a ogni set vinto, dopo 30 secondi (`LIVE_SEND_DELAY`), scrive il punteggio nel topic generale del gruppo; all'ultimo set annuncia il vincitore (i set per vincere arrivano dal calendario PDC del turno) e salva il risultato nella partita della giornata lanciata, se non c'è già, avvisando l'admin in privato (salvataggio e avviso sono immediati); un paio di minuti dopo, quando le statistiche PDC sono definitive, salva anche le domande extra (+180, AVG, chiusura). Resta acceso anche dopo un riavvio del bot |
| privato (admin) | `/cerca_risultati ID` | cerca su TheSportsDB i risultati mancanti della giornata e li salva con un tasto (anche dal link 🔎 in `/giornate`); sotto *Chi ha vinto?* c'è il tasto 🔎 *Cerca risultato* per una sola partita |
| privato (admin) | *incolla testo* | incolla in chat i risultati copiati da diretta.it (blocchi Finale / giocatore / giocatore / punti / punti): il bot li abbina alle partite senza risultato delle giornate di questi giorni e li salva con ✅ |
| privato (admin) | 📷 *screenshot* | mandi uno o più screenshot di diretta.it (anche un album; vanno bene sovrapposti). Il bot legge le partite con l'OCR gratuito Tesseract (pacchetto `tesserocr`), salta quelle tagliate sul bordo e i doppioni. **Partite finite**: abbina i punteggi alle partite senza risultato e propone ✅ Salva, come per il testo incollato. **Partite da giocare**: dice quali sono 📌 già in una giornata (di 2 giorni fa fino a fra 3 giorni) e propone 🆕 *Crea giornata* con le altre. Accanto a ogni partita c'è ✏️: per ogni giocatore scegli ✅ il nome suggerito, 📝 quello letto o ⌨️ lo scrivi a mano, oppure 🗑 ignori la partita |
| privato (admin) | `/crea_giornata` + 📷 | al punto 2, invece del testo, manda gli screenshot: arriva l'elenco con ✅ (nomi riconosciuti) o ⚠️ (nome nuovo o incerto), i tasti ✏️ N (stesse scelte: suggerito, letto, a mano, ignora) e 🗑 N per togliere, ➡️ *Avanti*; al punto 3 c'è il tasto con l'orario della prima partita. Le partite già in una giornata non vengono aggiunte |
| privato (admin) | (punteggio) | quando il bot chiede *Chi ha vinto?*: **1)** tocchi il vincitore, poi i tasti 1️⃣–9️⃣ con i suoi punti, poi quelli del perdente (0️⃣ fino a uno meno del vincitore; c'è anche *Senza punteggio*); **2)** oppure scrivi i punti `2 3` (giocatore 1, spazio, giocatore 2) e il vincitore lo capisce da solo |
| privato o gruppo (admin) | `/partite ID` | in testo: 🏆 nome evento, 📁 nome giornata, ⏰ orario di inizio e l'elenco delle partite (✓ giocata, con vincitore e punteggio in grassetto · ○ da giocare · 🚫 non disputata). In privato poi chiede con un bottone se mandarlo nel gruppo (quello in cui è stata lanciata la giornata, altrimenti quello dell'ultima giornata lanciata, altrimenti il gruppo in cui il bot ha visto attività più di recente); nel gruppo cancella il comando e lo manda come messaggio a sé |
| privato (admin) | `/tabellone_imposta [ID o nome evento]` | salva il **tabellone** dell'evento (default: quello in corso): incolli le partite del 1° turno nell'ordine del tabellone, una per riga, es. `1 Wessel Nijman NED - 64 Henry Coates ENG` (testa di serie e nazione facoltative, vanno bene anche le bandiere 🇳🇱; prima riga facoltativa `Titolo: …`). Servono 2, 4, 8, 16, 32 o 64 partite. Il testo si può mettere anche nello stesso messaggio del comando, a capo. Rilanciandolo si sostituisce |
| privato o gruppo (admin) | `/tabellone [ID o nome evento]` | immagine del tabellone (stile PDC180: metà sinistra rossa, destra blu, finale al centro). I risultati sono quelli delle partite delle giornate dell'evento, abbinate per nome (anche solo cognome o `Smith M.`): i vincitori avanzano da soli. In privato anteprima + bottone per mandarlo nel gruppo; nel gruppo lo pubblica subito |
| privato (admin) | `/partite ID` + tabellone | se l'evento della giornata ha un tabellone, dopo l'elenco chiede **🏆 Aggiorno il tabellone?**: **FULL** = tutto il tabellone, **LIGHT** = solo dal turno in corso in poi, più grande (al 2° turno il 1° sparisce; mai meno di 8 partite per lato, quindi da ottavi in poi si vedono anche i turni prima), *NO* = non lo aggiorna. Manda l'anteprima, poi chiede se mandare nel gruppo *Elenco + tabellone*, *Solo elenco*, *Solo tabellone* o *No* |
| privato (admin) | `/delete_event ID o nome` | elimina un evento: bottoni "evento + giornate" (cancella tutto, voti compresi) o "solo l'evento" (le giornate restano, senza evento) |
| privato (admin) | `/delete_session ID` | elimina una giornata con partite e voti; chiude i suoi sondaggi se ancora aperti |
| privato (admin) | `/delete_match ID_GIORNATA [N]` | elimina la partita N (senza N mostra le partite come bottoni) e i suoi voti; le successive vengono rinumerate |
| privato (admin) | `/modifica_partita ID_PARTITA Giocatore 1 - Giocatore 2` | corregge i nomi dei giocatori (anche nelle domande extra e nel sondaggio «vince l'evento»); la partita resta nel programma. Senza nomi mostra il comando già pronto da copiare. Se il sondaggio è già nel gruppo e i voti sono aperti chiede (facoltativo) se **rilanciarlo**: con *Sì* toglie il vecchio sondaggio, cancella i suoi voti e lo ripubblica con i nomi giusti |
| privato (admin) | `/escludi_partita ID_PARTITA` | **esclude dal conteggio** una partita: dopo la conferma cancella i suoi voti (e quelli delle sue domande extra) e chiude il sondaggio se ancora aperto. La partita resta nel programma |
| | | Ogni eliminazione chiede conferma con un bottone. I messaggi già pubblicati nel gruppo restano |
| privato (admin) | `/crea_feedback` | crea un **feedback**: chiede il testo della domanda, poi le risposte una alla volta (*➕ Aggiungi risposta* / *✅ Fine domanda*), poi la domanda successiva, finché non premi *🛑 Stop feedback*. Restituisce l'**ID feedback** |
| gruppo (admin) | `/consigli [ID]` | pubblica un'immagine "Dammi qualche feedback" con il bottone **Dai qualche consiglio sui sondaggi**: chi lo preme apre il bot in privato e risponde alle domande con i bottoni (default: l'ultimo feedback creato) |
| privato | `/suggerimento` | il bot chiede il suggerimento; il messaggio successivo viene salvato e mandato **subito** in privato agli admin (anche qualsiasi testo scritto al bot da chi non è admin) |
| privato (admin) | `/suggerimenti` | due bottoni: **✍️ Messaggio** chiede il testo del post e del tasto (default «💡 Scrivi un suggerimento»), mostra l'anteprima e lo manda nel gruppo; il tasto apre il bot in privato (`?start=suggerimenti`). **📋 Risposte**: tutti i suggerimenti in un unico messaggio, raggruppati per persona |
| privato (admin) | `/risultati_feedback [ID]` | per ogni domanda: % e numero di voti per risposta, con il link 🔎 *dettaglio*. Senza ID: elenco dei feedback |
| privato (admin) | `/risultati_feedback ID N` | chi ha votato cosa alla domanda N (lo stesso del link *dettaglio*) |
| privato o gruppo (admin) | `/quantisiamo` | post **«Quanti siamo?»** (immagine + tasto **🎯 Parlaci di te**, `?start=chisiamo`). In privato: anteprima e *📣 Manda nel gruppo* / *Annulla*; nel gruppo lo pubblica subito |
| privato (tutti) | tasto o `/chisiamo` | 3 domande con bottoni: regione (20 regioni + Estero), gioco (Soft / Steel / Soft + Steel / Non gioco), AVG (<35, 35-45, 45-55, 55-65, 65-75, +75). Dopo ogni risposta il riepilogo si aggiorna (⏳ = mancante). Ripetendo si aggiornano le risposte |
| privato (admin) | `/stats_chisiamo` | percentuali (e numeri) delle risposte per regione, gioco e AVG |
| gruppo (admin) | `/muta`, `/smuta`, `/membri` | mute manuale; quanti membri il bot conosce |
| gruppo con topic (admin) | `/topic_sondaggi` | scritto **dentro un topic** (es. «POLL GAME», chiuso agli utenti): da lì in poi copertina, sondaggi, messaggio di chiusura, classifiche e podio pubblicati dall'admin, partite e tabellone vanno in quel topic, e il gruppo **non viene più mutato** durante l'invio. Nel generale senza argomenti mostra l'impostazione; `/topic_sondaggi no` torna al generale. Le classifiche chieste dagli utenti arrivano nel topic in cui scrivono |
| gruppo con topic (admin) | `/topic_partite` | come sopra, per gli **aggiornamenti partite**: `/partite` (con i risultati) e il tabellone mandati nel gruppo vanno nel topic in cui lo scrivi. Senza, vanno nel topic sondaggi. `/topic_partite no` per toglierlo. Nel gruppo `/partite` non mostra le domande extra (in privato sì) |
| gruppo con topic (admin) | `/topic_ranking` | come sopra, per le **classifiche** (`/ranking`, `/ranking_giornata`, `/ranking_fase`, `/ranking_evento`) e il podio (`/classifica_finale`) pubblicati dall'admin. Senza, vanno nel topic sondaggi. `/topic_ranking no` per toglierlo |
| gruppo con topic (admin) | `/topic_ranking_wdc` | come sopra, per la **classifica generale** dell'evento (Ranking WDC). Ogni volta che la classifica di fase va nel gruppo, il bot cancella qui la classifica generale precedente e manda quella nuova (immagini, senza tag, senza chiedere). Anche `/ranking_evento` pubblicata dall'admin va qui e rimpiazza la precedente. `/topic_ranking_wdc no` per toglierlo |
| privato (tutti) | `/impostazioni` | stato del tag con i bottoni ✅ Start Tag / 🛑 Stop Tag: con lo stop in classifica (testo, immagine, risultati feedback) compari col nome senza @, quindi niente notifica. Di default il tag è attivo. Sotto, 🔔 Attiva notifiche / 🔕 Disattiva notifiche: chi le attiva riceve in privato «Sondaggi pubblicati» con il tasto 🗳️ Vai a votare (apre il gruppo sul primo sondaggio). Di default spente; chi blocca il bot viene tolto dagli avvisi |
| privato (admin) | `/notifica [ID]` | rimanda a mano l'avviso in privato della giornata (default: l'ultima lanciata) |
| ovunque | `/help` | tutti i comandi divisi per gruppi. L'admin in privato ha l'elenco completo e un tasto per gruppo con le spiegazioni; gli altri (e chiunque nel gruppo) vedono solo i comandi per tutti. I testi sono in `pdc/helptext.py` |
| ovunque | `/mio_id` | mostra il tuo ID Telegram (serve per `ADMIN_IDS`) |
| ovunque | `/version` | commit GitHub in esecuzione (hash, titolo, data) e da quando il bot è acceso: serve a controllare se un rilascio è online |

**Nomi letti dagli screenshot**: diretta.it scrive `Bialecki S.`; il bot lo abbina al giocatore già usato nelle
partite o nei tabelloni (`Sebastian Białecki`, accenti e lettere come ł compresi) e salva sempre quel nome, preferendo
il nome completo. Un nome mai visto resta come l'ha letto (⚠️ *nuovo*) e lo puoi correggere con ✏️.

Formati orario accettati: `25/11/2026 15:30`, `25/11 15:30`, `domani 15:30`, `15:30` (fuso `Europe/Rome`).
Separatori partite accettati: `-`, `–`, `vs`. Numerazione iniziale (`1)`, `1.`) ignorata.

Tre livelli di classifica: **giornata** → **evento** (insieme di giornate) → **globale** (tutto).
Il riepilogo di `/crea_giornata` mostra a quale evento verrà assegnata la giornata.

A fine inserimento risultati il bot offre il bottone **📣 Pubblica classifica nel gruppo**.

**Classifiche lanciate da admin** (qualsiasi `/ranking…`, anche le `_txt` e il bottone qui sopra):
il bot prepara la classifica e chiede con i bottoni 1) *Metto l'immagine?* sì/no, 2) *Taggo le persone?*
sì/no. In privato poi manda l'anteprima di cosa pubblicherebbe e chiede **📣 Manda sul gruppo / Annulla**
(gruppo = quello della giornata, altrimenti l'ultimo usato). Nel gruppo la terza domanda non c'è: pubblica subito.
Chi ha scelto 🛑 Stop Tag resta comunque senza @. Per chi non è admin i comandi funzionano come prima.

Con l'immagine: le immagini (1/2, 2/2…) arrivano insieme in un album con didascalia solo l'intro
(titolo e sottotitolo), poi un messaggio di testo con la classifica completa.

## Regolamento punti

Ogni evento ha un regolamento (`/regole_evento [id] giornate|classico`). Gli eventi creati prima del Mondiale
2026/27 restano **classico** (+1 per ogni vincitore indovinato); quelli nuovi sono **giornate**:

- +3 per ogni "chi vince", +1 per ogni domanda extra (+180, AVG più alto, chiusura più alta), 🏆 Vince l'evento +2
- 🧙‍♂️ **Sensitivo** +2: indovini un vincitore votato da meno del 25% di chi ha votato quella partita
- 🎯 **9 Dart** +5: almeno N risposte giuste nella giornata (N = 9, si cambia con `/nine_dart ID_giornata N`)

**Domande extra**: prima di lanciare i sondaggi tocca ✏️ *Domande extra* (dopo `/crea_giornata`, sotto
`/partite ID`, in `/giornate`, oppure `/extra ID`), scegli una partita e aggiungi 💯 +180, 📈 AVG + alto o
🔝 Chiusura + alta (180 e chiusura hanno anche *Pareggio*). Ogni domanda diventa un sondaggio subito dopo la sua
partita e vale +1; il risultato si dà con lo stesso giro di `/risultati_giornata` (tasti dei giocatori e 🤝 Pareggio).
Una volta pubblicato il sondaggio non si toglie più dal menu (si elimina con `/delete_match`).

**Fasi**: `/fase 1° turno` apre una fase nell'evento in corso e le giornate create da quel momento vanno lì
(`/fase` senza nome elenca le fasi, `/giornata_fase ID_giornata ID_fase` sposta una giornata; con solo l'ID giornata, o col tasto 🔀 in `/giornate`, scegli la fase coi tasti). `/ranking_fase [id]`
dà la classifica della fase. Nelle classifiche di fase ed evento accanto al nome ci sono le medaglie vinte nelle
giornate concluse (tutti i risultati inseriti): podio = i primi 3 punteggi della giornata, a pari punti stessa medaglia.
Nel testo di fase ed evento la riga è corta, punti in grassetto e poi medaglie e bonus (solo con le regole a
giornate): `1. Nome – 27 - 🥇2 🥈1 · 🧙‍♂️3 · 🎯1` (medaglie, quanti Sensitivo, quanti 9 Darter).

Con le regole a giornate `/partite ID` aggiunge in fondo la **TOP 3 di Giornata** (punti e risposte giuste / domande che hanno già il risultato, es. `🥇 nome - 14pt - 4/4`; provvisoria finché mancano
risultati) e i **Bonus**. Nella classifica, tra parentesi, ci sono risposte giuste / votate.

## Tema delle immagini

`/tema mondiale` mette tutte le immagini (copertina, classifiche, podio, tabellone, consigli, quanti siamo) in
verde/giallo come il tabellone del Mondiale; `/tema classico` torna al rosso/blu del logo. La scelta resta salvata.
Nelle classifiche di fase ed evento l'immagine mostra le medaglie dei podi di giornata (dischetti oro/argento/bronzo
col numero). Con le regole a giornate ci sono anche due colonne prima di PUNTI: sfera viola = bonus Sensitivo,
bersaglio = bonus 9 Darter (puntino se zero), con la legenda in fondo.

## Immagine "A vs B" e foto dei giocatori

Al lancio, prima di ogni sondaggio "chi vince" il bot manda un'immagine semplice: giocatore A a sinistra, VS,
giocatore B a destra, bandiere e nomi in basso, in alto data (senza ora) e nome della fase. Se la foto manca c'è
una sagoma; se l'immagine non parte il sondaggio esce lo stesso.

Le foto si abbinano per nome (basta anche il solo cognome, se è di un solo giocatore):
- `assets/giocatori/*.webp` + `index.json`: foto già pronte (PDC scontornate + qualificati dal wiki World of Darts, scontornate con rembg);
- `/profile_pics` (admin, in privato): elenco dei giocatori del tabellone dell'evento, in ordine di cognome, con
  ✅/❌. Tocchi un nome e mandi la foto (meglio come file PNG trasparente); vince su quella del repository e si
  salva nel DB (tabella `player_photos`). Una foto con sfondo viene messa in un riquadro.
- `/scarica_foto` (admin, in privato): tutte le foto in uno zip (`caricate/` = quelle del DB, `repository/` = le altre,
  `nomi.json` = name_key -> nome).

## Come funziona Telegram (cose importanti)

- **I voti arrivano a ogni click**, non a fine sondaggio: il bot riceve un update `poll_answer` ogni
  volta che qualcuno vota, cambia o ritira il voto. Quindi la classifica si può vedere anche a metà
  giornata, appena hai inserito qualche risultato. Questo vale **solo per i sondaggi non anonimi**:
  il bot li crea sempre con `is_anonymous=False`. Conseguenza: nel gruppo tutti possono vedere chi
  ha votato cosa.
- **Elenco iscritti**: la Bot API **non permette** di scaricare la lista dei membri di un gruppo
  (solo gli admin, con `getChatAdministrators`). Non serve: il bot salva ID, username e nome di
  chiunque **voti** (è l'unica cosa che conta per la classifica), scriva nel gruppo, entri o esca.
  `/membri` mostra quanti ne conosce. Se servisse davvero l'elenco completo bisognerebbe usare un
  "userbot" MTProto (Telethon/Pyrogram) con un account utente: sconsigliato e non incluso.
- **Chiusura dei sondaggi**: Telegram accetta una chiusura automatica (`close_date`) solo entro 10
  minuti. Se lanci i sondaggi entro 10 minuti dalla chiusura il bot usa `close_date`; altrimenti un
  job interno controlla ogni 30 secondi e chiama `stopPoll`. In più i voti arrivati dopo l'orario di
  chiusura vengono **ignorati nel conteggio** in ogni caso.
- **Mute**: il bot deve essere **admin del gruppo** con il permesso *Limitare utenti* (e meglio anche
  *Eliminare messaggi*, per far sparire il comando `/lancia_sondaggi`). Gli admin del gruppo possono
  scrivere anche col gruppo mutato. Con `MUTE_MODE=invio` (default) il gruppo resta mutato solo
  mentre il bot pubblica; con `MUTE_MODE=chiusura` resta mutato fino alla chiusura dei sondaggi.
  Con un topic sondaggi impostato (`/topic_sondaggi`) il bot non muta: basta chiudere quel topic.
- **Limite messaggi**: Telegram consente ai bot ~20 messaggi al minuto per gruppo. Con più di ~18
  partite il bot rallenta da solo (rate limiter), quindi la pubblicazione può durare 1-2 minuti.

## Setup

### 1. Bot (BotFather)
1. `/newbot` → copia il token (`BOT_TOKEN`).
2. Aggiungi il bot al gruppo e rendilo **admin** (Limitare utenti, Eliminare messaggi).
3. Scrivi `/mio_id` al bot in privato per scoprire il tuo ID (`ADMIN_IDS`). Se il bot non è ancora
   deployato, @userinfobot dà lo stesso numero.

### 2. Database (Neon)
1. Crea un progetto su [neon.tech](https://neon.tech) (regione EU, es. Frankfurt).
2. *Connect* → copia la connection string (`postgresql://...?sslmode=require`) → `DATABASE_URL`.
   Va bene sia quella diretta sia quella "pooled". Le tabelle vengono create in automatico al primo avvio.
3. Il free tier mette in pausa il database dopo 5 minuti di inattività: si risveglia da solo in ~1 secondo.
   Il bot è fatto per lasciarlo dormire: apre la connessione alla prima query e la chiude dopo 10 secondi senza
   query; i job interni (chiusura sondaggi, `keep_awake`) usano gli orari tenuti in memoria; i messaggi nel gruppo
   di chi è già registrato non scrivono nel database. Se modifichi `sessions` a mano dalla console di Neon, il bot
   se ne accorge al primo uso successivo del database (es. un comando `/giornate`) o al riavvio.

### 3. Codice su GitHub
Pubblica questa cartella in un repository GitHub (privato va benissimo).

### 4. Render
1. [dashboard.render.com](https://dashboard.render.com) → **New → Blueprint** → scegli il repo:
   legge `render.yaml` e crea il web service. (In alternativa *New → Web Service* con build
   `pip install -r requirements.txt` e start `python -m pdc`.)
   L'OCR degli screenshot (Tesseract) arriva col pacchetto pip `tesserocr` e il modello in `assets/tessdata`:
   non serve installare niente su Render.
2. Imposta le variabili: `BOT_TOKEN`, `DATABASE_URL`, `ADMIN_IDS`.
3. Al deploy il bot registra da solo il webhook su `https://<tuo-servizio>.onrender.com/telegram`.

**Free tier di Render**: il servizio si addormenta dopo 15 minuti senza traffico e si risveglia alla
prima richiesta (~30-60 secondi; Telegram riprova da solo, quindi nessun voto si perde). Mentre dorme
però non esegue la chiusura programmata dei sondaggi: il bot li chiude al risveglio e comunque non
conta i voti arrivati in ritardo. Dalla versione con il job `keep_awake`, **finché ci sono sondaggi aperti** il bot chiama da solo il proprio
`/health` ogni 10 minuti e quindi resta sveglio fino alla chiusura; se comunque si è fermato (es. riavvio), al
risveglio chiude subito i sondaggi scaduti e lo scrive nel gruppo indicando l'orario previsto. Per il resto della
giornata conviene una di queste:
- un ping gratuito ogni 10 minuti su `https://<tuo-servizio>.onrender.com/health`
  (es. cron-job.org o UptimeRobot): 750 ore gratis al mese bastano per tenerlo sveglio sempre;
- oppure il piano *Starter* (sempre acceso).

### Variabili d'ambiente

| Variabile | Obbligatoria | Default | Note |
|---|---|---|---|
| `BOT_TOKEN` | sì | | da BotFather |
| `DATABASE_URL` | sì | | Neon |
| `ADMIN_IDS` | sì | | ID separati da virgola |
| `TIMEZONE` | | `Europe/Rome` | |
| `CLOSE_MINUTES_BEFORE` | | `5` | minuti prima dell'inizio in cui chiudere |
| `COVER_TITLE` | | `PDC180 POLL` | titolo sulla copertina generata |
| `MUTE_MODE` | | `invio` | `invio` o `chiusura` |
| `WEBHOOK_SECRET` | | derivato dal token | |
| `PUBLIC_URL` | | `RENDER_EXTERNAL_URL` | solo fuori da Render; se vuoto → polling |
| `BREVO_API_KEY` | | | per mandare il tabellone per mail (/aggiungi_mail); chiave API di Brevo |
| `MAIL_FROM` | | | mittente delle mail, verificato su Brevo (Senders) |
| `MAIL_FROM_NAME` | | `PDC180 POLL` | nome del mittente |

**Tabellone per mail**: Render Free blocca l'SMTP (Gmail ecc.), quindi le mail partono con l'API HTTPS di
Brevo (gratis fino a 300 al giorno). Crea un account su brevo.com, verifica il mittente in *Senders*,
crea una chiave in *SMTP & API > API Keys* e metti `BREVO_API_KEY` e `MAIL_FROM` su Render.

**Copertina personalizzata**: metti un file `assets/cover.png` (o `.jpg`) nel repo e verrà usato al
posto di quella generata.

## In locale

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env   # compila i valori
set -a; source .env; set +a
python -m pdc --polling      # niente webhook: comodo per provare
```

Attenzione: finché il bot gira in polling in locale, il webhook di Render viene disattivato.
Ridistribuisci (o riavvia) su Render per riattivarlo.

Test (serve un Postgres vuoto, viene **svuotato**):
```bash
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/pdc_test pytest -q
```

## Struttura

```
pdc/
  main.py       avvio: webhook (Starlette+uvicorn) o polling
  handlers.py   tutti i comandi, i bottoni e la registrazione dei voti
  db.py         query Postgres (asyncpg)
  schema.sql    tabelle (create in automatico)
  parsing.py    lettura partite/orari, piazzamenti a pari merito
  images.py     copertina e classifica in PNG (Pillow)
  version.py    commit git in esecuzione, per /version
  ocr.py        lettura screenshot di diretta.it (Tesseract) e abbinamento dei nomi
assets/logo.jpg logo PDC180 (usato nelle immagini)
assets/fonts    DejaVu Sans e Liberation Sans (licenze libere)
render.yaml     configurazione Render
assets/tessdata modello inglese di Tesseract (OCR degli screenshot)
```

Punteggio: +1 per ogni voto uguale al vincitore. Pari merito per gradini di punteggio (1, 1, 2, 3…), come podio e medaglie. Le partite
"non disputate" non danno punti a nessuno. Nell'immagine della classifica la colonna "%" è la
percentuale di pronostici giusti sui voti dati a partite che hanno già un risultato (arrotondata); nel testo
tra parentesi ci sono giuste / votate. Aggiungendo `txt` ai comandi di classifica (es. `/ranking txt`,
`/ranking_giornata 3 txt`, `/ranking_evento txt`) arriva solo il testo, senza immagine.
