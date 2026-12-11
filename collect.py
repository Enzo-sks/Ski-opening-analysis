# -*- coding: utf-8 -*-
"""
collect.py : UN passage de collecte = toutes les pages région de la cohorte.

- Identifiant de passage (run_id) = créneau horaire : AAAA-MM-JJ_AM ou AAAA-MM-JJ_PM.
  Relancer pendant le même créneau REPREND le passage (pages déjà réussies ignorées),
  sans doublon (clé primaire station_id + run_id).
- Pause 4-6 s, 3 essais avec backoff (réseau/5xx), disjoncteur (403, 429, 400 répété,
  captcha...) qui écrit data/STOP_DISJONCTEUR.txt : plus aucun passage ne démarre ensuite.
- Chaque station de la cohorte a une ligne par passage. Si sa page a échoué ou si elle est
  absente : ligne avec toutes les mesures à NULL et fetch_status explicite
  (HTTP_xxx, PARSE_FAIL, BLOCKED, NOT_FETCHED, MISSING). Jamais de 0 ni de « fermé » inventé.
- HTML brut conservé (gzip) : échecs de parsing, blocages, et un échantillon par semaine.

Utilisation (PowerShell) :
    py collect.py                   # passage du créneau courant
    py collect.py --run-id TEST_1   # passage d'essai avec un identifiant libre
Codes de sortie : 0 OK, 1 partiel/erreur, 3 disjoncteur, 4 disjoncteur déjà actif, 5 déjà en cours.
"""

import csv
import hashlib
import sys

import skiinfo_common as C


def enregistrer_page(con, run_id, url, ts, code, statut, essais, n_json=None, n_html=None,
                     tronque="", h=None):
    with con:
        con.execute("INSERT OR REPLACE INTO page_fetches VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (run_id, url, ts, code, statut, essais, n_json, n_html, tronque, h))


def journal_csv(run_id, url, ts, code, duree, essais, statut, parse_ok):
    """Journal lisible par page (en plus de la table requests_log, qui a chaque requête)."""
    chemin = C.LOG_DIR / "pages_log.csv"
    nouveau = not chemin.exists()
    with open(chemin, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if nouveau:
            w.writerow(["ts_utc", "run_id", "url", "http_code", "duree_s", "n_attempts", "fetch_status", "parse_ok"])
        w.writerow([ts, run_id, url, code, duree, essais, statut, parse_ok])


def traiter_page(ctx, slug):
    """Télécharge et enregistre une page région. Renvoie True si un groupe est tronqué."""
    con, client, pol, run_id, log = ctx["con"], ctx["client"], ctx["pol"], ctx["run_id"], ctx["log"]
    url = C.url_region(slug)
    ok, pourquoi = pol.autorise(url)
    if not ok:
        utc, _ = C.maintenant()
        log.warning(f"{slug} : interdite par robots.txt ({pourquoi}), non lue")
        enregistrer_page(con, run_id, url, C.iso(utc), None, "ROBOTS_DISALLOW", 0)
        return False

    r, finale, essais = client.get_avec_retry(url, pol)
    utc, loc = C.maintenant()
    ts = C.iso(utc)
    if r is None or r.status_code != 200:
        code = getattr(r, "status_code", None)
        statut = f"HTTP_{code}" if code else "NETWORK_ERROR"
        log.error(f"{slug} : {statut} après {essais} essai(s)")
        enregistrer_page(con, run_id, url, ts, code, statut, essais)
        journal_csv(run_id, url, ts, code, client.derniere_duree, essais, statut, 0)
        return False

    contenu = r.content
    h = hashlib.sha256(contenu).hexdigest()
    html = contenu.decode("utf-8", errors="replace")
    n_html = len(set(C.RX_LIEN_STATION.findall(html)))
    try:
        groupes = C.extraire_groupes(C.extraire_flight(html))
        erreur = None
    except Exception as e:  # tout problème de structure = PARSE_FAIL, jamais un crash
        groupes, erreur = {}, repr(e)
    choix = C.stations_par_priorite(groupes)

    if not choix and n_html > 0 or not groupes:
        chemin = C.sauver_html_gz(contenu, C.RAW_DIR / "fail", f"{run_id}__{slug}")
        log.error(f"{slug} : PARSE_FAIL ({erreur or 'aucun groupe JSON'}) ; HTML : {chemin.name}")
        enregistrer_page(con, run_id, url, ts, 200, "PARSE_FAIL", essais, 0, n_html, "", h)
        C.marquer_parse(con, client.dernier_log_id, False)
        journal_csv(run_id, url, ts, 200, client.derniere_duree, essais, "PARSE_FAIL", 0)
        return False

    tronq = C.groupes_tronques(groupes)
    tronque_txt = ";".join(f"{c}:{r_}/{n}" for c, n, r_ in tronq)
    for c, n, r_ in tronq:
        log.warning(f"{slug} : groupe {c} ({C.GROUPES.get(c, ('?',))[0]}) tronqué, {r_}/{n}")

    lignes, nouvelles = [], []
    for sid, (cle, d, toutes) in choix.items():
        rec = C.normaliser_station(d, cle, utc, loc.date())
        if sid not in ctx["cohorte"]:
            if rec["region_slug"] not in ctx["perimetre"]:
                continue  # station d'une autre région affichée sur une page de secours
            nouvelles.append(rec)
        rec.update({
            "run_id": run_id, "scraped_at_utc": ts, "scrape_date": loc.date().isoformat(),
            "scrape_time_local": C.iso(loc), "page_url": finale, "http_code": 200,
            "fetch_status": "OK", "parser_version": C.PARSER_VERSION, "page_hash": h,
            "groups_all": ",".join(toutes),
        })
        lignes.append(tuple(rec.get(c) for c in C.SNAP_COLS))

    with con:  # une transaction par page : tout ou rien
        # une ligne « vide » (placeholder) d'un essai précédent est remplacée par la vraie mesure
        con.executemany("DELETE FROM snapshots WHERE run_id=? AND station_id=? AND fetch_status!='OK'",
                        [(run_id, l[1]) for l in lignes])
        con.executemany(f"INSERT OR IGNORE INTO snapshots ({', '.join(C.SNAP_COLS)}) "
                        f"VALUES ({', '.join('?' * len(C.SNAP_COLS))})", lignes)
        for rec in nouvelles:
            con.execute("INSERT OR IGNORE INTO stations (station_id, uuid, nom, pays, pays_code, region_slug, "
                        "region_page, zone, url, cohort, date_inclusion, etat_inclusion) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (rec["station_id"], rec["uuid"], rec["nom"], ctx["perimetre"][rec["region_slug"]]["pays"],
                         rec["pays_code"], rec["region_slug"], slug, ctx["perimetre"][rec["region_slug"]]["zone"],
                         f"{C.BASE_URL}/{rec['station_id']}/bulletin-neige", f"ADDED_{run_id}",
                         loc.date().isoformat(), rec["etat_norm"]))
            ctx["cohorte"][rec["station_id"]] = slug
            ctx["n_added"] += 1
            log.info(f"Nouvelle station ajoutée à la cohorte (tracée) : {rec['station_id']}")
    enregistrer_page(con, run_id, url, ts, 200, "OK", essais, len(lignes), n_html, tronque_txt, h)
    C.marquer_parse(con, client.dernier_log_id, True)
    journal_csv(run_id, url, ts, 200, client.derniere_duree, essais, "OK", 1)

    if ctx["echantillon"]:
        C.sauver_html_gz(contenu, C.RAW_DIR / "weekly" / ctx["semaine"], slug)
    log.info(f"{slug:<28} OK  {len(lignes):4d} stations  (essais={essais})")
    return bool(tronq)


def completer_manquants(con, run_id, bloque):
    """Une ligne par station de la cohorte : NULL partout + statut explicite si pas de mesure."""
    utc, loc = C.maintenant()
    statuts = {r["page_url"]: (r["fetch_status"], r["http_code"])
               for r in con.execute("SELECT page_url, fetch_status, http_code FROM page_fetches WHERE run_id=?", (run_id,))}
    deja = {r[0] for r in con.execute("SELECT station_id FROM snapshots WHERE run_id=?", (run_id,))}
    lignes = []
    for st in con.execute("SELECT station_id, region_page FROM stations"):
        if st["station_id"] in deja:
            continue
        url = C.url_region(st["region_page"])
        statut, code = statuts.get(url, ("BLOCKED" if bloque else "NOT_FETCHED", None))
        if statut == "OK":
            statut = "MISSING"  # page lue, mais station absente (troncature, retrait du site...)
        rec = {c: None for c in C.SNAP_COLS}
        rec.update({"run_id": run_id, "station_id": st["station_id"], "scraped_at_utc": C.iso(utc),
                    "scrape_date": loc.date().isoformat(), "scrape_time_local": C.iso(loc),
                    "page_url": url, "http_code": code, "fetch_status": statut,
                    "parser_version": C.PARSER_VERSION})
        lignes.append(tuple(rec[c] for c in C.SNAP_COLS))
    with con:
        con.executemany(f"INSERT OR IGNORE INTO snapshots ({', '.join(C.SNAP_COLS)}) "
                        f"VALUES ({', '.join('?' * len(C.SNAP_COLS))})", lignes)
    return len(lignes)


def resumer(con, run_id, statut, n_added, log, notes=""):
    utc, _ = C.maintenant()
    q = lambda sql: con.execute(sql, (run_id,)).fetchone()[0]
    n_pages = q("SELECT COUNT(*) FROM page_fetches WHERE run_id=?")
    n_pages_ok = q("SELECT COUNT(*) FROM page_fetches WHERE run_id=? AND fetch_status='OK'")
    n_cohort = q("SELECT COUNT(*) FROM snapshots WHERE run_id=?")
    n_ok = q("SELECT COUNT(*) FROM snapshots WHERE run_id=? AND fetch_status='OK'")
    pct = round(100 * n_ok / n_cohort, 1) if n_cohort else 0.0
    with con:
        con.execute("UPDATE runs SET ended_utc=?, status=?, n_pages=?, n_pages_ok=?, n_cohort=?, n_ok=?, "
                    "n_added=COALESCE(n_added,0)+?, pct_success=?, notes=COALESCE(notes,'')||? WHERE run_id=?",
                    (C.iso(utc), statut, n_pages, n_pages_ok, n_cohort, n_ok, n_added, pct, notes, run_id))
    log.info("=" * 60)
    log.info(f"RÉSUMÉ {run_id} : {statut} | pages {n_pages_ok}/{n_pages} | stations OK {n_ok}/{n_cohort} ({pct} %)")
    for r in con.execute("SELECT fetch_status, COUNT(*) n FROM snapshots WHERE run_id=? GROUP BY 1", (run_id,)):
        log.info(f"   fetch_status {r['fetch_status']:<14} {r['n']}")
    for r in con.execute("SELECT s.etat_norm, COUNT(*) n FROM snapshots s WHERE run_id=? AND fetch_status='OK' "
                         "GROUP BY 1 ORDER BY 2 DESC", (run_id,)):
        log.info(f"   état {r['etat_norm']:<18} {r['n']}")
    if pct < 95:
        log.warning("Taux de succès < 95 % : regardez logs/ et raw/fail/.")
    chemin = C.LOG_DIR / "runs_summary.csv"
    nouveau = not chemin.exists()
    with open(chemin, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if nouveau:
            w.writerow(["run_id", "ended_utc", "status", "pages_ok", "pages", "stations_ok", "cohort", "pct_success"])
        w.writerow([run_id, C.iso(utc), statut, n_pages_ok, n_pages, n_ok, n_cohort, pct])


def main():
    log = C.configurer_logs("collect")
    if C.STOP_FILE.exists():
        log.error(f"Disjoncteur actif : {C.STOP_FILE}. Analysez la cause, prévenez le groupe, "
                  "puis supprimez ce fichier pour réautoriser la collecte.")
        return 4
    run_id_force = None
    if "--run-id" in sys.argv:
        i = sys.argv.index("--run-id")
        run_id_force = sys.argv[i + 1] if i + 1 < len(sys.argv) else None

    try:
        verrou = C.Verrou().__enter__()
    except RuntimeError as e:
        log.error(str(e))
        return 5
    con = C.ouvrir_db()
    try:
        cohorte = {r["station_id"]: r["region_page"] for r in con.execute("SELECT station_id, region_page FROM stations")}
        if not cohorte:
            log.error("Cohorte vide : lancez d'abord  py build_cohort.py")
            return 1
        utc0, loc0 = C.maintenant()
        run_id = run_id_force or C.run_id_creneau(loc0)
        existant = con.execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if existant and existant["status"] == "COMPLETE":
            log.info(f"Passage {run_id} déjà complet : rien à faire.")
            return 0
        with con:
            if existant:
                log.info(f"Reprise du passage {run_id} (statut précédent : {existant['status']})")
                con.execute("UPDATE runs SET status='RUNNING', notes=COALESCE(notes,'')||? WHERE run_id=?",
                            (f"[reprise {C.iso(utc0)}]", run_id))
            else:
                con.execute("INSERT INTO runs (run_id, started_utc, status, parser_version, n_added) "
                            "VALUES (?,?,?,?,0)", (run_id, C.iso(utc0), "RUNNING", C.PARSER_VERSION))
        log.info(f"Passage {run_id} : {len(cohorte)} stations, pages : {len(set(cohorte.values()))}")

        iso_ = loc0.isocalendar()
        semaine = f"{iso_.year}-W{iso_.week:02d}"
        echantillon = con.execute("SELECT 1 FROM meta WHERE key=?", (f"sample_{semaine}",)).fetchone() is None
        deja_ok = {r[0] for r in con.execute(
            "SELECT page_url FROM page_fetches WHERE run_id=? AND fetch_status='OK'", (run_id,))}
        ordre = [r["region_slug"] for r in C.lire_regions()]
        pages = sorted(set(cohorte.values()), key=lambda p: ordre.index(p) if p in ordre else 999)
        a_faire = [p for p in pages if C.url_region(p) not in deja_ok]
        if deja_ok:
            log.info(f"{len(deja_ok)} page(s) déjà réussie(s) ignorée(s)")

        client = C.ClientPoli(log, journal=C.journal_db(con, run_id))
        ctx = {"con": con, "client": client, "pol": None, "run_id": run_id, "log": log,
               "cohorte": cohorte, "perimetre": {r["region_slug"]: r for r in C.lire_regions()},
               "echantillon": echantillon, "semaine": semaine, "n_added": 0}
        statut, notes = "COMPLETE", ""
        bloque = False
        try:
            ctx["pol"] = C.charger_robots(client)
            i = 0
            while i < len(a_faire):
                slug = a_faire[i]
                i += 1
                if traiter_page(ctx, slug) and slug in C.FALLBACK_SOUS_REGIONS:
                    for enf in C.FALLBACK_SOUS_REGIONS[slug]:
                        if enf not in a_faire and C.url_region(enf) not in deja_ok:
                            log.info(f"{slug} tronquée : ajout de la sous-région de secours {enf}")
                            a_faire.append(enf)
        except C.Disjoncteur as e:
            bloque, statut = True, "BLOCKED"
            utc, _ = C.maintenant()
            C.STOP_FILE.write_text(f"{C.iso(utc)} UTC, passage {run_id}\n{e}\n", encoding="utf-8")
            if e.contenu:
                C.sauver_html_gz(e.contenu, C.RAW_DIR / "blocked", f"{run_id}__{utc:%H%M%S}")
            log.critical("!" * 60)
            log.critical(f"DISJONCTEUR : {e}")
            log.critical("Arrêt immédiat. Plus aucun passage ne démarrera tant que "
                         "data/STOP_DISJONCTEUR.txt existe. Ne pas contourner.")
            notes = f"[BLOCKED: {str(e)[:200]}]"
        except RuntimeError as e:  # robots.txt illisible, etc.
            statut, notes = "PARTIAL", f"[{e}]"
            log.error(str(e))

        completer_manquants(con, run_id, bloque)
        if statut == "COMPLETE":
            n_ko = con.execute("SELECT COUNT(*) FROM page_fetches WHERE run_id=? AND fetch_status!='OK'",
                               (run_id,)).fetchone()[0]
            if n_ko:
                statut = "PARTIAL"
        if echantillon and statut == "COMPLETE":
            with con:
                con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"sample_{semaine}", run_id))
        resumer(con, run_id, statut, ctx["n_added"], log, notes)
        return {"COMPLETE": 0, "PARTIAL": 1, "BLOCKED": 3}[statut]
    finally:
        con.close()
        verrou.__exit__(None, None, None)


if __name__ == "__main__":
    code = main()
    # Envoi vers Turso APRÈS la mise à jour locale (déjà enregistrée quoi qu'il arrive).
    # Pas d'envoi si le disjoncteur est actif (4) ou si un autre passage tourne (5).
    if code not in (4, 5):
        try:
            import sync_turso
            sync_turso.synchroniser(C.configurer_logs("collect"))
        except Exception as e:  # un problème Turso ne doit jamais faire échouer la collecte
            C.configurer_logs("collect").error(f"Turso : erreur inattendue ({type(e).__name__})")
    sys.exit(code)
