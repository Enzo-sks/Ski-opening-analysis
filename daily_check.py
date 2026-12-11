# -*- coding: utf-8 -*-
"""
daily_check.py : vérification quotidienne + sauvegarde de la base.

Contrôle :
  - disjoncteur actif ? verrou bloqué ?
  - passages des 3 derniers jours (statut, taux de succès), créneaux manquants ;
  - pages tronquées, échecs de parsing, nouvelles stations ;
  - espace disque libre, taille de la base et du dossier raw/.
Sauvegarde : copie cohérente de data/panel.sqlite (API backup de SQLite) dans
backups/panel_AAAA-MM-JJ.sqlite, contrôle d'intégrité, conservation des 14 dernières.

Utilisation (PowerShell) :
    py daily_check.py
    py daily_check.py --copie-vers "D:\\sauvegardes_ski"   (copie en plus vers clé USB / OneDrive)
Code de sortie : 0 si tout va bien, 1 si une alerte doit être regardée.
"""

import shutil
import sqlite3
import sys
from datetime import timedelta
from pathlib import Path

import skiinfo_common as C

GARDER_N_SAUVEGARDES = 14
SEUIL_SUCCES = 95.0
SEUIL_DISQUE_GO = 2.0


def taille_dossier(p):
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.exists() else 0


def main():
    log = C.configurer_logs("daily_check")
    alertes = []
    _, loc = C.maintenant()

    if C.STOP_FILE.exists():
        alertes.append(f"DISJONCTEUR ACTIF : {C.STOP_FILE.read_text(encoding='utf-8').strip()}")
    if C.LOCK_FILE.exists():
        log.info("Un verrou de collecte existe (passage en cours ou plantage récent).")
    if not C.DB_PATH.exists():
        log.error("Base absente : rien à vérifier.")
        return 1

    con = C.ouvrir_db()
    # --- Passages récents ---
    jours = [(loc.date() - timedelta(days=k)).isoformat() for k in range(2, -1, -1)]
    premier = con.execute("SELECT MIN(run_id) FROM runs WHERE run_id GLOB '[0-9][0-9][0-9][0-9]-*'").fetchone()[0]
    log.info("Passages des 3 derniers jours :")
    for j in jours:
        for creneau in ("AM", "PM"):
            rid = f"{j}_{creneau}"
            if premier is None or rid < premier:
                continue  # avant le tout premier passage : rien n'était attendu
            r = con.execute("SELECT * FROM runs WHERE run_id=?", (rid,)).fetchone()
            attendu = not (j == loc.date().isoformat() and (creneau == "PM" and loc.hour < 18 or loc.hour < 9))
            if r is None:
                if attendu:
                    alertes.append(f"Passage manquant : {rid}")
                    log.info(f"   {rid:<14} MANQUANT")
                continue
            log.info(f"   {rid:<14} {r['status']:<9} pages {r['n_pages_ok']}/{r['n_pages']}  "
                     f"stations {r['n_ok']}/{r['n_cohort']} ({r['pct_success']} %)")
            if r["status"] != "COMPLETE" or (r["pct_success"] or 0) < SEUIL_SUCCES:
                alertes.append(f"{rid} : statut {r['status']}, succès {r['pct_success']} %")

    # --- Qualité ---
    depuis = jours[0]
    n_tronq = con.execute("SELECT COUNT(*) FROM page_fetches WHERE truncated!='' AND run_id>=?", (depuis,)).fetchone()[0]
    n_fail = con.execute("SELECT COUNT(*) FROM page_fetches WHERE fetch_status='PARSE_FAIL' AND run_id>=?", (depuis,)).fetchone()[0]
    n_incoh = con.execute("SELECT COUNT(*) FROM snapshots WHERE flag_coherent=0 AND run_id>=?", (depuis,)).fetchone()[0]
    n_add = con.execute("SELECT COUNT(*) FROM stations WHERE cohort LIKE 'ADDED_%'").fetchone()[0]
    log.info(f"Pages tronquées (3 j) : {n_tronq} | PARSE_FAIL (3 j) : {n_fail} | "
             f"openFlag incohérent (3 j) : {n_incoh} | stations ajoutées depuis le début : {n_add}")
    if n_fail:
        alertes.append(f"{n_fail} PARSE_FAIL : structure du site changée ? Voir raw/fail/")
    if n_tronq:
        alertes.append(f"{n_tronq} page(s) tronquée(s) : vérifier que les sous-régions de secours couvrent tout")
    if n_incoh:
        alertes.append(f"{n_incoh} lignes où openFlag ne correspond pas au groupe : définition modifiée ?")
    # --- Changements des dernières 24 h (vue v_changements) ---
    hier = C.iso(loc - timedelta(days=1))
    chg = con.execute("SELECT type_changement, COUNT(*) FROM v_changements WHERE scrape_time_local >= ? GROUP BY 1",
                      (hier,)).fetchall()
    log.info("Changements des dernières 24 h : " + (", ".join(f"{t} {n}" for t, n in chg) or "aucun"))
    for r in con.execute("SELECT pays, nom, etat_avant, etat_apres, opening_date_avant, opening_date_apres "
                         "FROM v_changements WHERE scrape_time_local >= ? AND type_changement != 'PISTES' "
                         "ORDER BY pays, nom LIMIT 40", (hier,)):
        if r[2] != r[3]:
            log.info(f"   {r[0]:<13} {r[1]:<35} {r[2]} -> {r[3]}")
        else:
            log.info(f"   {r[0]:<13} {r[1]:<35} date prévue {r[4]} -> {r[5]}")

    tot = con.execute("SELECT COUNT(*), SUM(fetch_status='OK') FROM snapshots").fetchone()
    log.info(f"Total panel : {tot[0]} lignes, dont {tot[1] or 0} mesures OK")

    # --- Envoi vers Turso ---
    try:
        import sync_turso
        n_attente, err, dernier_ok = sync_turso.etat_local()
        log.info(f"Turso : dernier envoi réussi {dernier_ok or 'jamais'} ; passages en attente : {n_attente}")
        if n_attente or err:
            alertes.append(f"Turso : {n_attente} passage(s) non envoyé(s). Dernière erreur : {err or '-'}")
    except Exception as e:
        alertes.append(f"Turso : état illisible ({type(e).__name__})")

    # --- Disque ---
    libre = shutil.disk_usage(C.BASE_DIR).free / 1e9
    log.info(f"Disque libre : {libre:.1f} Go | base : {C.DB_PATH.stat().st_size / 1e6:.1f} Mo | "
             f"raw/ : {taille_dossier(C.RAW_DIR) / 1e6:.1f} Mo | backups/ : {taille_dossier(C.BACKUP_DIR) / 1e6:.1f} Mo")
    if libre < SEUIL_DISQUE_GO:
        alertes.append(f"Espace disque faible : {libre:.1f} Go")

    # --- Sauvegarde ---
    C.BACKUP_DIR.mkdir(exist_ok=True)
    dest = C.BACKUP_DIR / f"panel_{loc:%Y-%m-%d}.sqlite"
    dst = sqlite3.connect(dest)
    con.backup(dst)  # copie cohérente même si la base est en cours d'utilisation
    ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
    dst.close()
    con.close()
    log.info(f"Sauvegarde : {dest.name} (intégrité : {ok})")
    if ok != "ok":
        alertes.append(f"Sauvegarde corrompue : {dest}")
    anciennes = sorted(C.BACKUP_DIR.glob("panel_*.sqlite"))[:-GARDER_N_SAUVEGARDES]
    for f in anciennes:
        f.unlink()
    if "--copie-vers" in sys.argv:
        i = sys.argv.index("--copie-vers")
        cible = Path(sys.argv[i + 1])
        try:
            cible.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dest, cible / dest.name)
            log.info(f"Copie externe : {cible / dest.name}")
        except OSError as e:
            alertes.append(f"Copie externe impossible : {e}")

    # --- Bilan ---
    log.info("=" * 60)
    if alertes:
        for a in alertes:
            log.warning(f"ALERTE : {a}")
        return 1
    log.info("Tout est en ordre.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
