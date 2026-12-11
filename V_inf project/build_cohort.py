# -*- coding: utf-8 -*-
"""
build_cohort.py : construit UNE FOIS la cohorte figée des stations, avant la collecte.

Lit les 32 pages région de regions_alpes.csv (+ les sous-régions de secours), garde les
stations dont la région canonique est dans notre périmètre, et écrit :
  - la table « stations » de data/panel.sqlite ;
  - cohort_frozen.csv (station_id, nom, pays, région, URL, date d'inclusion, cohort, zone...).

La cohorte n'est plus modifiée ensuite. collect.py y AJOUTE les nouvelles stations éventuelles
avec cohort = "ADDED_<run_id>" (traçable, jamais de suppression).

Utilisation (PowerShell) :
    py build_cohort.py               # construit la cohorte (~40 requêtes, ~4 min)
    py build_cohort.py --altitudes   # OPTIONNEL : altitude de chaque station (1 page/station,
                                     # ~765 requêtes, ~1 h ; reprend où il s'est arrêté)
    py build_cohort.py --force       # reconstruit, seulement si aucune donnée n'est encore collectée
"""

import csv
import re
import sys

import skiinfo_common as C


def lire_page(con, client, pol, slug, log):
    """Renvoie les groupes JSON d'une page région, ou None."""
    url = C.url_region(slug)
    ok, pourquoi = pol.autorise(url)
    if not ok:
        log.warning(f"{slug} : interdite ({pourquoi})")
        return None
    r, finale, _ = client.get_avec_retry(url, pol)
    if r is None or r.status_code != 200:
        log.error(f"{slug} : échec HTTP {getattr(r, 'status_code', 'réseau')}")
        return None
    try:
        groupes = C.extraire_groupes(C.extraire_flight(r.content.decode("utf-8", errors="replace")))
    except ValueError as e:
        groupes, err = {}, e
    else:
        err = None
    if not groupes:
        chemin = C.sauver_html_gz(r.content, C.RAW_DIR / "fail", f"COHORT__{slug}")
        log.error(f"{slug} : PARSE_FAIL ({err}) ; HTML sauvegardé : {chemin}")
        C.marquer_parse(con, client.dernier_log_id, False)
        return None
    C.marquer_parse(con, client.dernier_log_id, True)
    for cle, count, recus in C.groupes_tronques(groupes):
        log.warning(f"{slug} : groupe {cle} ({C.GROUPES.get(cle, ('?',))[0]}) TRONQUÉ : {recus} reçues sur {count}")
    return groupes


def construire(con, log, force):
    n_st = con.execute("SELECT COUNT(*) FROM stations").fetchone()[0]
    n_snap = con.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    if n_snap:
        log.error("Des données sont déjà collectées : la cohorte est figée, reconstruction refusée.")
        return 1
    if (n_st or C.COHORT_CSV.exists()) and not force:
        log.error("La cohorte existe déjà. Utilisez --force pour la reconstruire (avant toute collecte).")
        return 1

    regions = C.lire_regions()
    perimetre = {r["region_slug"]: r for r in regions}
    client = C.ClientPoli(log, journal=C.journal_db(con, "COHORT"))
    pol = C.charger_robots(client)
    _, loc = C.maintenant()
    stations, hors_perimetre = {}, 0

    def ajouter(groupes, page_slug):
        nonlocal hors_perimetre
        n = 0
        for sid, (cle, d, _) in C.stations_par_priorite(groupes).items():
            reg = d.get("region")
            if reg not in perimetre:
                hors_perimetre += 1
                continue
            if sid in stations:
                continue
            stations[sid] = {
                "station_id": sid, "uuid": d.get("uuid"), "nom": d.get("title"),
                "pays": perimetre[reg]["pays"], "pays_code": (d.get("country_code") or "")[:2],
                "region_slug": reg, "region_page": page_slug, "zone": perimetre[reg]["zone"],
                "url": f"{C.BASE_URL}/{sid}/bulletin-neige", "cohort": "BASE",
                "date_inclusion": loc.date().isoformat(),
                "etat_inclusion": C.GROUPES.get(cle, (f"groupe_{cle}", "UNKNOWN"))[1],
            }
            n += 1
        return n

    tronquees = set()
    for reg in regions:
        slug = reg["region_slug"]
        groupes = lire_page(con, client, pol, slug, log)
        if groupes is None:
            continue
        if C.groupes_tronques(groupes):
            tronquees.add(slug)
        log.info(f"{slug:<28} {ajouter(groupes, slug):4d} stations ajoutées (total {len(stations)})")

    # Sous-régions de secours : lues dans tous les cas pour vérifier qu'elles couvrent la région mère
    for parent, enfants in C.FALLBACK_SOUS_REGIONS.items():
        if parent not in perimetre:
            continue
        couvertes = set()
        for enf in enfants:
            groupes = lire_page(con, client, pol, enf, log)
            if groupes is None:
                continue
            couvertes |= {sid for sid in C.stations_par_priorite(groupes) if sid.startswith(parent + "/")}
            n = ajouter(groupes, enf)
            log.info(f"  secours {enf:<19} {n:4d} stations nouvelles")
        n_parent = sum(1 for s in stations if s.startswith(parent + "/"))
        log.info(f"Couverture de {parent} par {enfants} : {len(couvertes)}/{n_parent} stations"
                 + (" (page mère tronquée)" if parent in tronquees else ""))

    if hors_perimetre:
        log.info(f"{hors_perimetre} mentions de stations hors périmètre ignorées")

    # Contrôle avec le sitemap déjà téléchargé (aucune requête)
    if C.SITEMAP_LOCAL.exists():
        xml = C.SITEMAP_LOCAL.read_text(encoding="utf-8")
        sm = {f"{r}/{s}" for r, s in re.findall(
            r"<loc>https://www\.skiinfo\.fr/([a-z0-9-]+)/([a-z0-9-]+)/bulletin-neige</loc>", xml) if r in perimetre}
        absentes = sorted(sm - set(stations))
        log.info(f"Sitemap : {len(sm)} stations du périmètre ; {len(absentes)} absentes des pages région")
        for s in absentes[:30]:
            log.info(f"   absente : {s}")

    if not stations:
        log.error("Aucune station : rien n'est écrit.")
        return 1

    cols = ["station_id", "uuid", "nom", "pays", "pays_code", "region_slug", "region_page", "zone",
            "url", "cohort", "date_inclusion", "etat_inclusion"]
    with con:
        con.execute("DELETE FROM stations")
        con.executemany(f"INSERT INTO stations ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                        [tuple(s[c] for c in cols) for s in stations.values()])
    with open(C.COHORT_CSV, "w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig : lisible dans Excel
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(sorted(stations.values(), key=lambda s: s["station_id"]))

    # Résumé
    par_pays = {}
    for s in stations.values():
        par_pays.setdefault((s["pays"], s["zone"]), 0)
        par_pays[(s["pays"], s["zone"])] += 1
    log.info("=" * 60)
    log.info(f"COHORTE FIGÉE : {len(stations)} stations -> {C.COHORT_CSV.name} et table stations")
    for (p, z), n in sorted(par_pays.items()):
        log.info(f"   {p:<14} {z:<8} {n:4d}")
    log.info(f"Pages lues à chaque passage : {len({s['region_page'] for s in stations.values()})}")
    return 0


def completer_altitudes(con, log):
    """Une requête par station sans altitude. Reprend automatiquement après interruption."""
    a_faire = con.execute("SELECT station_id, url FROM stations WHERE altitude_fetched_utc IS NULL "
                          "ORDER BY station_id").fetchall()
    log.info(f"{len(a_faire)} stations sans altitude (durée estimée ~{len(a_faire) * 5 / 60:.0f} min)")
    if not a_faire:
        return 0
    client = C.ClientPoli(log, journal=C.journal_db(con, "ALTITUDES"))
    pol = C.charger_robots(client)
    for i, row in enumerate(a_faire, 1):
        ok, pourquoi = pol.autorise(row["url"])
        if not ok:
            log.warning(f"{row['url']} interdite ({pourquoi})")
            continue
        r, _, _ = client.get_avec_retry(row["url"], pol)
        base = sommet = deniv = None
        if r is not None and r.status_code == 200:
            try:
                base, sommet, deniv = C.extraire_altitude(C.extraire_flight(r.content.decode("utf-8", errors="replace")))
            except ValueError:
                pass
            C.marquer_parse(con, client.dernier_log_id, base is not None or sommet is not None)
        else:
            log.warning(f"{row['station_id']} : HTTP {getattr(r, 'status_code', 'réseau')}")
            continue  # sera retentée au prochain lancement
        utc, _ = C.maintenant()
        with con:
            con.execute("UPDATE stations SET altitude_base_m=?, altitude_sommet_m=?, denivele_m=?, "
                        "altitude_fetched_utc=? WHERE station_id=?",
                        (base, sommet, deniv, C.iso(utc), row["station_id"]))
        if i % 25 == 0:
            log.info(f"  {i}/{len(a_faire)} stations traitées")
    n = con.execute("SELECT COUNT(*) FROM stations WHERE altitude_sommet_m IS NOT NULL").fetchone()[0]
    log.info(f"Altitudes connues : {n} stations")
    # Mise à jour du CSV de cohorte avec les altitudes
    rows = [dict(r) for r in con.execute("SELECT * FROM stations ORDER BY station_id")]
    with open(C.COHORT_CSV, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return 0


def main():
    log = C.configurer_logs("build_cohort")
    if C.STOP_FILE.exists():
        log.error(f"Disjoncteur actif ({C.STOP_FILE}) : analysez puis supprimez ce fichier avant de relancer.")
        return 3
    args = sys.argv[1:]
    con = C.ouvrir_db()
    try:
        with C.Verrou():
            if "--altitudes" in args:
                return completer_altitudes(con, log)
            return construire(con, log, force="--force" in args)
    except C.Disjoncteur as e:
        utc, _ = C.maintenant()
        C.STOP_FILE.write_text(f"{C.iso(utc)} UTC\n{e}\n", encoding="utf-8")
        if e.contenu:
            C.sauver_html_gz(e.contenu, C.RAW_DIR / "blocked", f"{utc:%Y%m%dT%H%M%S}")
        log.critical(f"DISJONCTEUR : {e}")
        log.critical("Arrêt immédiat. Aucune collecte ne redémarrera tant que data/STOP_DISJONCTEUR.txt existe.")
        return 3
    except RuntimeError as e:
        log.error(str(e))
        return 1
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
