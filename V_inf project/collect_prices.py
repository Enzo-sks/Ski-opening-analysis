"""Relevé des prix des forfaits (extension, pas le cœur du projet).

Une page /<region>/<station>/forfaits-de-ski par station de la table stations.
Mêmes règles que collect.py (skiinfo_common) : robots.txt vérifié pour chaque URL,
en-tête From, une requête à la fois avec pause de 4 à 6 s, disjoncteur, pas de paramètres d'URL.

Écrit dans une NOUVELLE table `prices` de data/panel.sqlite, en format long :
une ligne par (station, relevé, type de forfait, catégorie, durée).
Prix absent ou illisible -> NULL, jamais 0.

Cohabitation avec collect.py (prioritaire) :
- verrou propre data/prices.lock (deux relevés de prix ne tournent jamais ensemble) ;
- ne démarre pas, et s'arrête proprement avant la requête suivante, si data/collect.lock existe
  ou si l'heure de Paris est dans une fenêtre réservée (07:45-08:30 et 16:45-17:30) ;
- on relance simplement plus tard : la reprise saute les stations déjà relevées ce jour-là.

N'écrit rien dans les tables existantes (ni requests_log) : le journal des requêtes va dans
logs/prices_requests.csv. La table prices n'est PAS envoyée vers Turso par sync_turso.py.

Usage : py collect_prices.py            (relevé du jour, run_id PRIX_AAAA-MM-JJ, avec reprise)
        py collect_prices.py --limite 5 (test sur 5 stations)
Codes de sortie : 0 complet, 2 interrompu (à relancer), 3 erreur, 4 disjoncteur déjà actif, 5 disjoncteur.
"""
import argparse
import csv
import json
import re
import sys
import time
from datetime import time as heure

import skiinfo_common as C

PARSER_VERSION = "prices-1.0.0"
LOCK_PRIX = C.DATA_DIR / "prices.lock"
FENETRES_RESERVEES = [(heure(7, 45), heure(8, 30)), (heure(16, 45), heure(17, 30))]
LOG_REQ = C.LOG_DIR / "prices_requests.csv"
LOG_RUNS = C.LOG_DIR / "prices_runs.csv"
N_ECHANTILLON = 5  # pages OK gardées en HTML brut par relevé (traçabilité)

CATEGORIES = ["adult", "children", "teenager", "senior"]
DUREES_JOUR = {"weekday": "WeekdayPrice", "weekend": "WeekendPrice", "halfday": "HalfDayPrice",
               "2day": "2DayPrice", "6day": "6DayPrice"}
DEVISES = {"€": "EUR", "EUR": "EUR", "CHF": "CHF", "Fr.": "CHF", "SFr.": "CHF"}

SCHEMA_PRIX = """
CREATE TABLE IF NOT EXISTS prices (
    station_id TEXT NOT NULL,
    run_id TEXT NOT NULL,                 -- PRIX_AAAA-MM-JJ
    ticket_type TEXT NOT NULL,            -- daily / season
    category TEXT NOT NULL,               -- adult / children / teenager / senior
    duration TEXT NOT NULL,               -- weekday / weekend / halfday / 2day / 6day / season
    price_raw TEXT,                       -- chaîne telle que publiée ("1,536.80")
    price_num REAL,                       -- NULL si absent ou illisible, jamais 0 par défaut
    currency TEXT,                        -- EUR / CHF (NULL si symbole inconnu)
    currency_raw TEXT,                    -- symbole publié ("€", "CHF")
    age_range TEXT,                       -- tranche d'âge publiée pour la catégorie
    note TEXT,                            -- texte libre de la station (période, conditions)
    season TEXT,                          -- forfait saison : "2026-2027"
    expires TEXT,                         -- forfait saison : date d'expiration publiée
    source_last_modified TEXT,            -- date de dernière mise à jour du tarif chez Skiinfo
    scraped_at_utc TEXT, scraped_at_paris TEXT,
    url TEXT, http_code INTEGER,
    fetch_status TEXT,                    -- OK / NO_PRICE_DATA / PARSE_FAIL / HTTP_xxx / NETWORK_ERROR / ROBOTS_DISALLOW
    parser_version TEXT,
    PRIMARY KEY (station_id, run_id, ticket_type, category, duration)
);
CREATE INDEX IF NOT EXISTS idx_prices_run ON prices(run_id);
"""
COLS = ["station_id", "run_id", "ticket_type", "category", "duration", "price_raw", "price_num",
        "currency", "currency_raw", "age_range", "note", "season", "expires", "source_last_modified",
        "scraped_at_utc", "scraped_at_paris", "url", "http_code", "fetch_status", "parser_version"]
STATUTS_FINAUX = ("OK", "NO_PRICE_DATA", "PARSE_FAIL", "HTTP_404", "HTTP_410", "ROBOTS_DISALLOW")


class Pause(Exception):
    """Arrêt volontaire et propre (collect.py prioritaire, fenêtre réservée, disjoncteur posé)."""


# ---------------------------------------------------------------------------
# Verrou propre aux prix
# ---------------------------------------------------------------------------
class VerrouPrix:
    def __enter__(self):
        C.DATA_DIR.mkdir(exist_ok=True)
        for _ in range(2):
            try:
                with open(LOCK_PRIX, "x", encoding="utf-8") as f:
                    f.write(f"{C.iso(C.maintenant()[0])}\n")
                return self
            except FileExistsError:
                if time.time() - LOCK_PRIX.stat().st_mtime > 3 * 3600:
                    LOCK_PRIX.unlink(missing_ok=True)
                    continue
                raise RuntimeError("Un relevé de prix est déjà en cours (data/prices.lock).")
        raise RuntimeError("Impossible de poser data/prices.lock.")

    def __exit__(self, *exc):
        LOCK_PRIX.unlink(missing_ok=True)
        return False


def raison_de_ceder():
    """Renvoie un motif d'arrêt si collect.py est prioritaire maintenant, sinon None."""
    if C.STOP_FILE.exists():
        return "disjoncteur actif (STOP_DISJONCTEUR.txt)"
    if C.LOCK_FILE.exists():
        return "collect.py est en cours (collect.lock)"
    h = C.maintenant()[1].time()
    for debut, fin in FENETRES_RESERVEES:
        if debut <= h < fin:
            return f"fenêtre réservée à collect.py ({debut:%H:%M}-{fin:%H:%M})"
    return None


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------
def _resoudre(flight, valeur):
    """Les objets Next.js peuvent être des références "$1b" vers une ligne "1b:{...}" du flux."""
    if isinstance(valeur, str) and re.fullmatch(r"\$[0-9a-f]+", valeur):
        m = re.search(r"(?:^|\n)" + valeur[1:] + r":", flight)
        if not m:
            return None
        try:
            return json.JSONDecoder().raw_decode(flight, m.end())[0]
        except ValueError:
            return None
    return valeur


def extraire_objet(flight, cle, slug):
    """Premier objet `cle` dont resort.slug == slug (évite les stations voisines/recommandées)."""
    for m in re.finditer('"%s":' % cle, flight):
        try:
            obj = json.JSONDecoder().raw_decode(flight, m.end())[0]
        except ValueError:
            continue
        obj = _resoudre(flight, obj)
        if not isinstance(obj, dict):
            continue
        resort = _resoudre(flight, obj.get("resort"))
        if isinstance(resort, dict) and resort.get("slug") == slug:
            return obj
    return None


def prix_num(brut):
    if brut is None:
        return None
    s = str(brut).strip().replace(",", "").replace("'", "").replace("’", "").replace(" ", "")
    try:
        v = float(s)
    except ValueError:
        return None
    return v if v > 0 else None  # un « 0 » publié n'est pas un prix exploitable


def _txt(x):
    return x if isinstance(x, str) and x.strip() else None


def lignes_prix(flight, slug):
    """Liste de dicts (ticket_type, category, duration, ...). None si aucun objet tarifaire."""
    jour = extraire_objet(flight, "dailyLiftTickets", slug)
    saison = extraire_objet(flight, "seasonLiftTickets", slug)
    if jour is None and saison is None:
        return None
    out = []
    for obj, typ in ((jour, "daily"), (saison, "season")):
        obj = obj or {}
        cur_raw = _txt(obj.get("currency"))
        base = {
            "currency_raw": cur_raw, "currency": DEVISES.get(cur_raw) if cur_raw else None,
            "note": _txt(obj.get("note")), "source_last_modified": _txt(obj.get("lastModified")),
            "season": _txt(obj.get("season")) if typ == "season" else None,
            "expires": _txt(obj.get("expires")) if typ == "season" else None,
        }
        durees = DUREES_JOUR if typ == "daily" else {"season": "Price"}
        for cat in CATEGORIES:
            for dur, suffixe in durees.items():
                brut = obj.get(cat + suffixe)
                brut = str(brut) if brut not in (None, "") else None
                out.append({**base, "ticket_type": typ, "category": cat, "duration": dur,
                            "price_raw": brut, "price_num": prix_num(brut),
                            "age_range": _txt(obj.get(cat + "Age"))})
    return out


def lignes_vides(statut):
    """Lignes NULL quand la page n'a pas pu être lue : la station reste visible dans le panel."""
    out = []
    for typ, durees in (("daily", DUREES_JOUR), ("season", {"season": None})):
        for cat in CATEGORIES:
            for dur in durees:
                out.append({"ticket_type": typ, "category": cat, "duration": dur})
    return out


# ---------------------------------------------------------------------------
# Écriture
# ---------------------------------------------------------------------------
def ecrire(con, station_id, run_id, lignes, commun):
    con.execute("DELETE FROM prices WHERE station_id=? AND run_id=?", (station_id, run_id))
    for l in lignes:
        row = {c: None for c in COLS}
        row.update(commun)
        row.update(l)
        row.update({"station_id": station_id, "run_id": run_id, "parser_version": PARSER_VERSION})
        con.execute(f"INSERT INTO prices({','.join(COLS)}) VALUES ({','.join('?' * len(COLS))})",
                    [row[c] for c in COLS])
    con.commit()


def journal_csv(row):
    neuf = not LOG_REQ.exists()
    with open(LOG_REQ, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["run_id", "ts_utc", "ts_paris", "url", "attempt",
                                          "http_code", "duree_s", "octets", "statut"])
        if neuf:
            w.writeheader()
        w.writerow(row)


def resume_csv(row):
    neuf = not LOG_RUNS.exists()
    with open(LOG_RUNS, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if neuf:
            w.writeheader()
        w.writerow(row)


# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limite", type=int, help="ne traiter que N stations (test)")
    args = ap.parse_args()
    log = C.configurer_logs("collect_prices")

    motif = raison_de_ceder()
    if motif:
        log.warning(f"Relevé des prix non lancé : {motif}.")
        return 4 if C.STOP_FILE.exists() else 2

    debut_utc, debut_loc = C.maintenant()
    run_id = f"PRIX_{debut_loc:%Y-%m-%d}"
    try:
        verrou = VerrouPrix().__enter__()
    except RuntimeError as e:
        log.warning(str(e))
        return 2
    con = C.ouvrir_db()
    con.executescript(SCHEMA_PRIX)
    n_ok = n_nodata = n_fail = n_echant = 0
    statut_run, code = "COMPLETE", 0
    try:
        stations = [r["station_id"] for r in con.execute("SELECT station_id FROM stations ORDER BY station_id")]
        faits = {r[0] for r in con.execute(
            f"SELECT DISTINCT station_id FROM prices WHERE run_id=? AND fetch_status IN "
            f"({','.join('?' * len(STATUTS_FINAUX))})", (run_id, *STATUTS_FINAUX))}
        a_faire = [s for s in stations if s not in faits]
        if args.limite:
            a_faire = a_faire[:args.limite]
        log.info(f"Relevé {run_id} : {len(stations)} stations, {len(faits)} déjà faites, {len(a_faire)} à faire "
                 f"(≈ {len(a_faire) * 5.5 / 60:.0f} min)")
        if not a_faire:
            return 0

        def journal(row):
            row["run_id"] = run_id
            journal_csv(row)
            return None

        client = C.ClientPoli(log, journal=journal)
        pol = C.charger_robots(client)

        for i, sid in enumerate(a_faire, 1):
            motif = raison_de_ceder()
            if motif:
                raise Pause(motif)
            url = f"{C.BASE_URL}/{sid}/forfaits-de-ski"
            utc, loc = C.maintenant()
            commun = {"url": url, "scraped_at_utc": C.iso(utc), "scraped_at_paris": C.iso(loc)}
            if not pol.autorise(url)[0]:
                ecrire(con, sid, run_id, lignes_vides("ROBOTS_DISALLOW"), {**commun, "fetch_status": "ROBOTS_DISALLOW"})
                n_fail += 1
                continue
            r, finale, _ = client.get_avec_retry(url, pol)
            if r is None:
                ecrire(con, sid, run_id, lignes_vides("NETWORK_ERROR"), {**commun, "fetch_status": "NETWORK_ERROR"})
                n_fail += 1
                continue
            commun["http_code"] = r.status_code
            if r.status_code != 200:
                st = f"HTTP_{r.status_code}"
                ecrire(con, sid, run_id, lignes_vides(st), {**commun, "fetch_status": st})
                C.sauver_html_gz(r.content, C.RAW_DIR / "prices_fail", f"{run_id}__{sid.replace('/', '__')}")
                n_fail += 1
                continue
            try:
                flight = C.extraire_flight(r.content.decode("utf-8", errors="replace"))
                lignes = lignes_prix(flight, sid.split("/", 1)[1])
            except Exception as e:
                log.warning(f"{sid} : PARSE_FAIL ({type(e).__name__})")
                lignes, flight = "FAIL", None
            if lignes == "FAIL":
                ecrire(con, sid, run_id, lignes_vides("PARSE_FAIL"), {**commun, "fetch_status": "PARSE_FAIL"})
                C.sauver_html_gz(r.content, C.RAW_DIR / "prices_fail", f"{run_id}__{sid.replace('/', '__')}")
                n_fail += 1
            elif lignes is None:
                ecrire(con, sid, run_id, lignes_vides("NO_PRICE_DATA"), {**commun, "fetch_status": "NO_PRICE_DATA"})
                n_nodata += 1
            else:
                ecrire(con, sid, run_id, lignes, {**commun, "fetch_status": "OK"})
                n_ok += 1
                if n_echant < N_ECHANTILLON and not faits:
                    C.sauver_html_gz(r.content, C.RAW_DIR / "prices_sample", f"{run_id}__{sid.replace('/', '__')}")
                    n_echant += 1
            if i % 50 == 0:
                log.info(f"  {i}/{len(a_faire)} pages (OK {n_ok}, sans tarif {n_nodata}, échecs {n_fail})")
    except Pause as p:
        statut_run, code = "INTERRUPTED", 2
        log.warning(f"Pause : {p}. Relancez plus tard : la reprise saute les stations déjà faites.")
    except C.Disjoncteur as e:
        statut_run, code = "BLOCKED", 5
        utc, _ = C.maintenant()
        C.STOP_FILE.write_text(f"{C.iso(utc)} UTC, relevé des prix {run_id}\n{e}\n", encoding="utf-8")
        if e.contenu:
            C.sauver_html_gz(e.contenu, C.RAW_DIR / "blocked", f"{run_id}__{utc:%H%M%S}")
        log.critical(f"DISJONCTEUR : {e}")
        log.critical("Arrêt immédiat. Plus aucune collecte (ni panel ni prix) ne démarrera tant que "
                     "data/STOP_DISJONCTEUR.txt existe. Ne pas contourner.")
    except RuntimeError as e:
        statut_run, code = "ERROR", 3
        log.error(str(e))
    finally:
        verrou.__exit__(None, None, None)

    tot = con.execute("SELECT fetch_status, COUNT(DISTINCT station_id) FROM prices WHERE run_id=? "
                      "GROUP BY fetch_status", (run_id,)).fetchall()
    n_prix = con.execute("SELECT COUNT(DISTINCT station_id) FROM prices WHERE run_id=? AND ticket_type='daily' "
                         "AND category='adult' AND duration='weekday' AND price_num IS NOT NULL", (run_id,)).fetchone()[0]
    con.close()
    fin_utc, _ = C.maintenant()
    log.info(f"RÉSUMÉ {run_id} : {statut_run} | ce lancement : OK {n_ok}, sans tarif {n_nodata}, échecs {n_fail}")
    for st, n in tot:
        log.info(f"   {st:<16} {n} stations (cumul du relevé)")
    log.info(f"   prix adulte journée renseigné : {n_prix} stations")
    resume_csv({"run_id": run_id, "started_utc": C.iso(debut_utc), "ended_utc": C.iso(fin_utc),
                "status": statut_run, "n_ok": n_ok, "n_no_price": n_nodata, "n_fail": n_fail,
                "n_adult_day_price_cumul": n_prix, "parser_version": PARSER_VERSION})
    return code


if __name__ == "__main__":
    code = main()
    if code in (0, 2):  # relevé complet ou mis en pause : on envoie ce qui est prêt vers Turso
        try:
            import sync_turso
            sync_turso.synchroniser(C.configurer_logs("collect_prices"))
        except Exception as e:
            C.configurer_logs("collect_prices").error(f"Turso : erreur inattendue ({type(e).__name__})")
    sys.exit(code)
