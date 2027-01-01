"""Testi di /help: tutti i comandi divisi per gruppi.

L'admin riceve l'elenco completo con una riga corta per comando (deve stare in un solo messaggio Telegram) e un
tasto per gruppo che apre le spiegazioni. Gli altri ricevono subito le spiegazioni dei soli comandi per tutti.
Un comando nuovo va aggiunto qui: tests/test_help.py controlla che non ne manchi nessuno."""
from __future__ import annotations

from dataclasses import dataclass

from .db import WINNER_POINTS

TITLE = "🎯 <b>Bot sondaggi freccette</b>"


@dataclass(frozen=True)
class Cmd:
    names: str          # "/partite", o più comandi: "/muta, /smuta"
    short: str          # riga dell'elenco completo
    args: str = ""      # argomenti, mostrati solo nelle spiegazioni
    detail: str = ""    # spiegazione (se manca vale short)
    everyone: bool = False


@dataclass(frozen=True)
class Group:
    key: str
    title: str
    cmds: tuple[Cmd, ...]
    notes: tuple[str, ...] = ()  # cose che si fanno senza un comando (solo admin)


GROUPS = (
    Group("ev", "🏆 Eventi e fasi", (
        Cmd("/start_event", "apre un evento", "<i>nome</i>", "Apre un evento: le giornate create da ora finiscono lì."),
        Cmd("/end_event", "chiude l'evento", "[<i>id o nome</i>]", "Chiude l'evento (senza niente: quello in corso)."),
        Cmd("/eventi", "elenco eventi", detail="Elenco degli eventi con i loro ID."),
        Cmd("/fase", "apre una fase", "[<i>nome</i>]",
            "Apre una fase nell'evento in corso (es. 1° turno): le giornate create da ora vanno lì.\n"
            "Senza nome elenca le fasi."),
        Cmd("/giornata_fase", "sposta una giornata di fase", "<i>id_giornata</i> [<i>id_fase</i>|nessuna]",
            "Sposta una giornata in un'altra fase.\nCon il solo ID scegli la fase coi tasti (anche da 🔀 in /giornate)."),
        Cmd("/giornata_evento", "sposta una giornata di evento", "<i>id_giornata</i> <i>id_evento</i>|nessuno",
            "Sposta una giornata in un altro evento."),
        Cmd("/regole_evento", "regolamento punti", "[<i>id</i>] giornate|classico",
            "Regolamento punti dell'evento (gli eventi nuovi partono con «giornate»)."),
        Cmd("/delete_event", "elimina un evento", "<i>id o nome</i>",
            "Elimina un evento, con o senza le sue giornate."),
    )),
    Group("gi", "📅 Giornate", (
        Cmd("/crea_giornata", "crea una giornata", detail="Crea una giornata: nome, partite, orario."),
        Cmd("/giornate_pdc", "crea le giornate dal calendario PDC",
            detail="Legge dal calendario PDC le partite da giocare e crea le giornate, una per giorno, con l'orario di "
                   "ogni partita.\nRilanciato, aggiunge le partite nuove e aggiorna gli orari cambiati."),
        Cmd("/giornate", "elenco giornate con gli ID", "[nascoste]",
            "Ultime giornate con le partite e i loro ID.\n👀 nasconde una giornata, 🔀 la sposta di fase.\n"
            "<code>/giornate nascoste</code> per rivedere le nascoste."),
        Cmd("/partite", "partite di una giornata", "<i>id</i>",
            "Elenco partite in testo.\nIn privato chiede se aggiornare il tabellone e se mandarlo nel gruppo."),
        Cmd("/orario_giornata", "corregge l'orario", "<i>id</i> <i>orario</i>",
            "Corregge l'orario di inizio.\nSe la chiusura è già passata chiude subito i sondaggi e toglie i voti "
            "arrivati dopo."),
        Cmd("/extra", "domande extra (180, AVG, chiusura)", "<i>id</i>",
            "In privato: tocca una partita e aggiungi le domande extra (+1 punto).\n"
            "💯 +180, 📈 AVG + alto, 🔝 Chiusura + alta. 180 e chiusura hanno anche Pareggio.\n"
            "C'è anche il tasto dopo /crea_giornata e in /partite."),
        Cmd("/aggiungi_winner", "sondaggio «chi vince l'evento»", "<i>id</i>",
            "Aggiunge il sondaggio «chi vince l'evento» a una giornata già creata.\n"
            "Se è già lanciata: poi <code>/lancia_sondaggi id mancanti</code>."),
        Cmd("/nine_dart", "soglia del bonus 9 Dart", "<i>id_giornata</i> <i>N</i>",
            "Risposte giuste per il bonus 🎯 9 Dart in quella giornata (di base 9)."),
        Cmd("/delete_session", "elimina una giornata", "<i>id</i>", "Elimina una giornata con partite e voti."),
        Cmd("/annulla", "annulla la creazione in corso",
            detail="Esce da /crea_giornata, /crea_feedback o /tabellone_imposta senza salvare."),
    ), (
        "🏆 Riga <code>WINNER</code> nell'elenco partite: sondaggio in più «chi vince l'evento» con i giocatori della "
        f"giornata (vale {WINNER_POINTS} punti).",
        "📷 Screenshot di diretta.it con partite da giocare: dice quali sono già in una giornata e crea le altre "
        "(anche dentro /crea_giornata).",
    )),
    Group("so", "🗳 Sondaggi e voti", (
        Cmd("/lancia_sondaggi", "pubblica i sondaggi (nel gruppo)", "<i>id</i> [mancanti]",
            "Nel gruppo: pubblica copertina e sondaggi e avvisa in privato chi ha attivato 🔔 in /impostazioni.\n"
            "Se non c'è un topic sondaggi, muta il gruppo durante l'invio.\n"
            "Con <code>mancanti</code> pubblica solo i sondaggi non andati a buon fine (es. Timed out)."),
        Cmd("/chiudi_sondaggi", "chiude subito i sondaggi", "<i>id</i>",
            "Chiude subito i sondaggi della giornata e lo scrive nel gruppo."),
        Cmd("/notifica", "rimanda l'avviso in privato", "[<i>id</i>]",
            "Rimanda l'avviso «sondaggi pubblicati» a chi ha attivato 🔔 (senza ID: l'ultima giornata lanciata)."),
        Cmd("/stats", "votanti e statistiche", "[<i>id</i>]",
            "Sondaggi aperti e chiusi, votanti e voti dell'ultima giornata lanciata (o di quella indicata), giornate "
            "da lanciare, risultati da inserire, numeri generali.\n"
            "Scritto nel gruppo, il comando sparisce e la risposta arriva in privato."),
        Cmd("/aggiungi_voto", "vota per conto di un utente", "<i>@username</i>",
            "In privato, a bottoni: partite col sondaggio pubblicato, anche chiuso. Con 📂 Partite con risultato "
            "scegli una giornata e voti anche dove il risultato c'è già: i punti si ricalcolano.\n"
            "Nel sondaggio di Telegram non si vede, ma conta per punti e classifiche."),
    )),
    Group("pa", "✏️ Correggere le partite", (
        Cmd("/modifica_partita", "corregge i nomi", "<i>id_partita</i> <i>Giocatore 1 - Giocatore 2</i>",
            "Corregge i nomi, la partita resta in programma.\nSe il sondaggio è già nel gruppo chiede se rilanciarlo "
            "(i voti vecchi si cancellano)."),
        Cmd("/escludi_partita", "non la conta in classifica", "<i>id_partita</i>",
            "Cancella i voti di quella partita e delle sue extra: non conta in classifica, ma resta in programma."),
        Cmd("/delete_match", "elimina una partita", "<i>id_giornata</i> [<i>n° partita</i>]",
            "Elimina una partita e i suoi voti."),
    )),
    Group("ri", "✅ Risultati e live", (
        Cmd("/leggi_risultati", "legge i risultati dal sito PDC", "[<i>id</i>]",
            "Legge dal sito PDC i risultati mancanti delle giornate lanciate (o solo di quella), extra comprese, e li "
            "salva con ✅.\nAnche da 🎯 in /giornate."),
        Cmd("/risultati_giornata", "inserisci i risultati", "<i>id</i> [tutte]",
            "Inserisci i vincitori (riprende da dove eri rimasto).\n"
            "Con <code>tutte</code> rivedi e correggi tutti i risultati."),
        Cmd("/risultato_partita", "risultato di una partita", "<i>id_partita</i>",
            "Dai o correggi il risultato di una sola partita (anche da ✏️ in /giornate)."),
        Cmd("/cerca_risultati", "cerca su TheSportsDB", "<i>id</i>",
            "Cerca su TheSportsDB i risultati mancanti della giornata (anche da 🔎 in /giornate)."),
        Cmd("/start_poll", "accende il live score",
            detail="A ogni set vinto scrive il punteggio nella chat generale del gruppo; a fine partita salva il "
                   "risultato e, un paio di minuti dopo, le domande extra (+180, AVG, chiusura)."),
        Cmd("/stop_poll", "spegne il live score"),
    ), (
        "🎯 Per dare un risultato: tocca il vincitore e poi i punti, oppure scrivi i punti <code>2 3</code> "
        "(giocatore 1, giocatore 2).",
        "📋 Incolla in chat i risultati copiati da diretta.it: il bot li abbina alle partite e li salva con ✅.",
        "📷 Manda gli screenshot di diretta.it con partite finite: propone i risultati da salvare.",
    )),
    Group("cl", "📊 Classifiche", (
        Cmd("/ranking", "classifica globale", "[txt]",
            "Classifica globale (con <code>txt</code> solo come testo).", everyone=True),
        Cmd("/ranking_evento", "classifica dell'evento", "[<i>id o nome</i>]",
            "Classifica di un evento (senza niente: quello in corso o l'ultimo).", everyone=True),
        Cmd("/ranking_fase", "classifica della fase", "[<i>id</i>]",
            "Classifica di una fase dell'evento (senza ID: quella corrente).", everyone=True),
        Cmd("/ranking_giornata", "classifica della giornata", "[<i>id</i>]",
            "Classifica di una giornata (senza ID: l'ultima).", everyone=True),
        Cmd("/classifica_finale", "podio dell'evento", "[<i>id o nome</i>]",
            "Podio dell'evento: 1° al centro, 2° a sinistra, 3° a destra.", everyone=True),
        Cmd("/ranking_txt, /ranking_evento_txt, /ranking_fase_txt, /ranking_giornata_txt", "solo testo, senza @",
            detail="Come sopra, solo testo e senza tag @.", everyone=True),
    ), (
        "👮 Ogni /ranking… lanciato da admin chiede immagine sì/no e tag sì/no. In privato mostra l'anteprima e poi "
        "chiede se mandarla nel gruppo; nel gruppo la pubblica subito.",
    )),
    Group("ta", "🌳 Tabellone", (
        Cmd("/tabellone", "immagine del tabellone", "[<i>evento</i>]",
            "Immagine del tabellone con i risultati salvati."),
        Cmd("/tabellone_imposta", "accoppiamenti del 1° turno", "[<i>evento</i>]",
            "Incolla gli accoppiamenti del 1° turno: diventano il tabellone dell'evento."),
        Cmd("/aggiungi_mail", "email a cui mandarlo", "[<i>indirizzi</i>]",
            "Email a cui mandare il tabellone: dopo «Aggiorno il tabellone?» FULL o LIGHT il bot chiede se mandarlo "
            "anche per mail.\nSenza indirizzi mostra l'elenco (🗑 per togliere)."),
    )),
    Group("im", "🎨 Immagini e foto", (
        Cmd("/tema", "colori delle immagini", "mondiale|classico",
            "Colori di tutte le immagini: verde/giallo per il Mondiale, rosso/blu del logo."),
        Cmd("/profile_pics", "foto dei giocatori",
            detail="In privato: elenco dei giocatori con ✅ o ❌ per vedere, caricare o cambiare la foto dell'immagine VS."),
        Cmd("/scarica_foto", "tutte le foto in uno zip", detail="In privato: tutte le foto dei giocatori in uno zip."),
    )),
    Group("fe", "💬 Feedback e suggerimenti", (
        Cmd("/crea_feedback", "crea un feedback", detail="Crea un feedback: domande e risposte, una alla volta."),
        Cmd("/consigli", "invito a rispondere (nel gruppo)", "[<i>id</i>]",
            "Nel gruppo: invito con il bottone per rispondere (senza ID: l'ultimo feedback)."),
        Cmd("/risultati_feedback", "risposte ricevute", "[<i>id</i>] [<i>n° domanda</i>]",
            "Percentuali per domanda (senza ID: elenco dei feedback).\nCon il n° di domanda: chi ha votato cosa."),
        Cmd("/suggerimenti", "post e suggerimenti ricevuti",
            detail="In privato: ✍️ Messaggio prepara il post per il gruppo, 📋 Risposte mostra i suggerimenti ricevuti.\n"
                   "Ogni nuovo suggerimento ti arriva subito in privato."),
    )),
    Group("gk", "🎲 Quanti siamo e Premier League", (
        Cmd("/quantisiamo", "post «Quanti siamo?»",
            detail="Post con il tasto che apre 3 domande in privato (regione, soft/steel, AVG).\n"
                   "In privato mostra l'anteprima; nel gruppo lo pubblica subito."),
        Cmd("/stats_chisiamo", "percentuali delle risposte", detail="In privato: percentuali di «Quanti siamo?»."),
        Cmd("/pick_premier", "Pick your Premier League", "[chiudi|apri]",
            "Nel gruppo, dentro il topic: immagine con il tasto «Fai le tue scelte» e sotto votanti e voti, che si "
            "aggiornano da soli.\nIn privato mostra l'anteprima.\n"
            "<code>chiudi</code> e <code>apri</code> bloccano o riaprono le scelte."),
    )),
    Group("gr", "👥 Gruppo e topic", (
        Cmd("/topic_sondaggi", "topic dei sondaggi",
            detail="Scritto dentro un topic: copertina, sondaggi e chiusura vanno lì, e il gruppo non viene più mutato.\n"
                   "Ci vanno anche classifiche e partite, se non hanno un topic loro."),
        Cmd("/topic_partite", "topic di partite e tabellone",
            detail="Scritto dentro un topic: /partite e il tabellone vanno lì."),
        Cmd("/topic_ranking", "topic delle classifiche",
            detail="Scritto dentro un topic: classifiche e podio vanno lì."),
        Cmd("/topic_ranking_wdc", "topic della generale",
            detail="Scritto dentro un topic: la classifica generale dell'evento va lì e si aggiorna a ogni "
                   "/ranking_fase mandata nel gruppo."),
        Cmd("/muta, /smuta", "muta e smuta il gruppo", detail="Nel gruppo: lo muta o lo riapre a mano."),
        Cmd("/membri", "quanti membri conosce il bot", detail="Nel gruppo: quanti membri conosce il bot."),
    )),
    Group("te", "👤 Per te", (
        Cmd("/miei_voti", "i tuoi voti e i tuoi punti",
            detail="In privato: i tuoi voti giornata per giornata, con i punti presi su ogni partita.\n"
                   "[ x ] = risultato non ancora inserito.", everyone=True),
        Cmd("/impostazioni", "tag e avvisi",
            detail="In privato: scegli se essere taggato con la @ in classifica e se ricevere 🔔 l'avviso quando "
                   "escono i sondaggi.", everyone=True),
        Cmd("/suggerimento", "scrivi un suggerimento",
            detail="In privato: scrivi un suggerimento per migliorare il gruppo e i sondaggi.", everyone=True),
        Cmd("/chisiamo", "3 domande su di te",
            detail="In privato: 3 domande su di te (regione, soft/steel, AVG).", everyone=True),
        Cmd("/mio_id", "il tuo ID Telegram", detail="Mostra il tuo ID Telegram.", everyone=True),
    )),
    Group("bo", "⚙️ Bot", (
        Cmd("/help", "questo elenco", detail="Questo elenco.", everyone=True),
        Cmd("/ping", "controlla se il bot è sveglio",
            detail="Il bot risponde pong, con il tasto 🌐 Apri sito per svegliarlo quando dorme.", everyone=True),
        Cmd("/version", "versione online",
            detail="La versione del bot online (commit GitHub) e da quando è acceso.", everyone=True),
    )),
)
BY_KEY = {g.key: g for g in GROUPS}


def overview() -> str:
    """Elenco completo (admin): una riga corta per comando, tutto in un messaggio."""
    blocks = ["\n".join([f"<b>{g.title}</b>"] + [f"{c.names} – {c.short}" for c in g.cmds]) for g in GROUPS]
    return "\n\n".join([TITLE, *blocks, "👇 Tocca un gruppo per le spiegazioni."])


def _details(cmds: list[Cmd]) -> str:
    return "\n\n".join(f"{c.names} {c.args}".rstrip() + "\n" + (c.detail or c.short) for c in cmds)


def group_page(g: Group) -> str:
    """Spiegazioni di un gruppo (admin)."""
    return "\n\n".join([f"<b>{g.title}</b>", _details(list(g.cmds)), *g.notes])


def everyone() -> str:
    """Spiegazioni dei soli comandi per tutti."""
    blocks = [TITLE]
    for g in GROUPS:
        cmds = [c for c in g.cmds if c.everyone]
        if cmds:
            blocks.append(f"<b>{g.title}</b>\n\n{_details(cmds)}")
    return "\n\n".join(blocks)
