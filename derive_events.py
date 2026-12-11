# -*- coding: utf-8 -*-
"""
derive_events.py : ANALYSE (aucune requête web). Transforme le panel en événements par station.

Sorties dans exports/ :
  events_stations.csv : une ligne par station
      - première ouverture observée, intervalle dans lequel elle a eu lieu (censure par intervalle),
      - date d'ouverture prévue (1re annoncée, dernière annoncée avant ouverture, nb de révisions),
      - écart (jours) entre ouverture observée et prévue,
      - censure à gauche (déjà ouverte au 1er passage) et à droite (jamais vue ouverte),
      - variables de survie prêtes à l'emploi (surv_time_days, surv_event),
      - nombre et durée totale des fermetures après ouverture.
  closure_spells.csv : une ligne par épisode de fermeture après la première ouverture
      (début, fin, durée, censure à droite si toujours fermée au dernier passage).

Règles :
  - Seules les lignes fetch_status = 'OK' sont des observations. NOT_REPORTED et UNKNOWN sont
    traités comme MANQUANTS (ni ouverts ni fermés). Les échecs de collecte ne sont jamais des fermetures.
  - « Ouvert » = OPEN ou OPEN_WEEKEND ; « fermé » = CLOSED ou CLOSED_TEMP ;
    CLOSED_PERMANENT est traité à part (date de fermeture définitive).
  - Les instants d'événement sont ceux des passages : l'événement réel a eu lieu entre le
    dernier passage dans l'ancien état et le premier dans le nouvel état (colonnes *_lower / *_upper).

Utilisation :  py derive_events.py
"""

import csv
import sys
from datetime import date, datetime

import skiinfo_common as C

OUVERT = {"OPEN", "OPEN_WEEKEND"}
FERME = {"CLOSED", "CLOSED_TEMP"}


def heures(a, b):
    return round((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 3600, 2)


def jours_entre(d1, d2):
    """d2 - d1 en jours (dates ISO), ou None."""
    if not d1 or not d2:
        return None
    return (date.fromisoformat(d2[:10]) - date.fromisoformat(d1[:10])).days


def analyser_station(sid, obs, fin_panel_date, fin_panel_ts):
    """obs : lignes OK triées par temps. Renvoie (dict station, liste d'épisodes)."""
    res = {"station_id": sid, "n_obs_ok": len(obs)}
    valides = [o for o in obs if o["etat_norm"] in OUVERT | FERME | {"CLOSED_PERMANENT"}]
    res["n_obs_valides"] = len(valides)
    res["n_not_reported"] = sum(o["etat_norm"] == "NOT_REPORTED" for o in obs)
    if not valides:
        res["statut_analyse"] = "AUCUNE_OBS_VALIDE"
        return res, []

    res["first_obs_utc"] = valides[0]["scraped_at_utc"]
    res["last_obs_utc"] = valides[-1]["scraped_at_utc"]
    res["etat_premier_passage"] = valides[0]["etat_norm"]
    res["etat_dernier_passage"] = valides[-1]["etat_norm"]
    res["left_censored"] = int(valides[0]["etat_norm"] in OUVERT)

    i_open = next((i for i, o in enumerate(valides) if o["etat_norm"] in OUVERT), None)
    avant = valides[:i_open] if i_open is not None else valides

    # Dates d'ouverture annoncées avant l'ouverture observée (toutes obs OK, y compris NOT_REPORTED)
    limite = valides[i_open]["scraped_at_utc"] if i_open is not None else "9999"
    annonces = [o["opening_date"] for o in obs if o["opening_date"] and o["scraped_at_utc"] <= limite]
    res["planned_open_first"] = annonces[0] if annonces else None
    res["planned_open_last"] = annonces[-1] if annonces else None
    res["n_revisions_planned"] = sum(1 for a, b in zip(annonces, annonces[1:]) if a != b)
    clot = [o["closing_date"] for o in obs if o["closing_date"]]
    res["planned_close_last"] = clot[-1] if clot else None

    if i_open is not None:
        o = valides[i_open]
        res["first_open_utc"] = o["scraped_at_utc"]
        res["first_open_date"] = o["scrape_date"]
        res["first_open_upper_utc"] = o["scraped_at_utc"]
        res["first_open_lower_utc"] = avant[-1]["scraped_at_utc"] if avant else None
        res["right_censored_open"] = 0
    else:
        res["right_censored_open"] = 1

    # Écarts (jours) : positif = ouverture plus tard que prévu
    if not res["left_censored"] and res.get("planned_open_last"):
        if i_open is not None:
            res["delay_vs_last_days"] = jours_entre(res["planned_open_last"], res["first_open_date"])
            res["delay_vs_first_days"] = jours_entre(res["planned_open_first"], res["first_open_date"])
            res["surv_time_days"], res["surv_event"] = res["delay_vs_last_days"], 1
        else:
            # pas encore ouverte : on sait seulement que l'écart dépasse ce qui a été observé
            res["delay_lower_bound_days"] = jours_entre(res["planned_open_last"], fin_panel_date)
            res["surv_time_days"], res["surv_event"] = res["delay_lower_bound_days"], 0

    # Fermeture définitive
    perm = next((o for o in valides if o["etat_norm"] == "CLOSED_PERMANENT"), None)
    res["closed_permanent_utc"] = perm["scraped_at_utc"] if perm else None

    # Épisodes de fermeture après la première ouverture
    episodes = []
    if i_open is not None:
        courant = None
        for k in range(i_open + 1, len(valides)):
            o, prec = valides[k], valides[k - 1]
            if o["etat_norm"] in FERME and courant is None:
                courant = {"station_id": sid, "start_utc": o["scraped_at_utc"], "start_lower_utc": prec["scraped_at_utc"],
                           "types": {o["etat_norm"]}, "n_obs": 1}
            elif o["etat_norm"] in FERME:
                courant["types"].add(o["etat_norm"])
                courant["n_obs"] += 1
            elif o["etat_norm"] in OUVERT and courant is not None:
                courant["end_utc"] = o["scraped_at_utc"]
                courant["right_censored"] = 0
                episodes.append(courant)
                courant = None
            elif o["etat_norm"] == "CLOSED_PERMANENT" and courant is not None:
                courant["end_utc"], courant["right_censored"] = None, 1
                episodes.append(courant)
                courant = None
        if courant is not None:
            courant["end_utc"], courant["right_censored"] = None, 1
            episodes.append(courant)
        for e in episodes:
            e["type"] = "CLOSED_TEMP" if e.pop("types") == {"CLOSED_TEMP"} else "CLOSED_OR_MIXED"
            fin = e["end_utc"] or fin_panel_ts
            e["duration_hours_observed"] = heures(e["start_utc"], fin)
            e["duration_hours_max"] = heures(e["start_lower_utc"], fin)
    res["n_closures_after_open"] = len(episodes)
    res["closed_hours_total"] = round(sum(e["duration_hours_observed"] for e in episodes), 2) if episodes else 0
    res["statut_analyse"] = "OK"
    return res, episodes


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    con = C.ouvrir_db()
    fin = con.execute("SELECT MAX(scraped_at_utc), MAX(scrape_date) FROM snapshots WHERE fetch_status='OK'").fetchone()
    if not fin[0]:
        print("Aucune observation OK : rien à analyser.")
        return 1
    fin_ts, fin_date = fin
    stations = {r["station_id"]: dict(r) for r in con.execute(
        "SELECT station_id, nom, pays, zone, region_slug, cohort, altitude_sommet_m FROM stations")}
    obs = {}
    for r in con.execute("SELECT station_id, scraped_at_utc, scrape_date, etat_norm, opening_date, closing_date "
                         "FROM snapshots WHERE fetch_status='OK' ORDER BY station_id, scraped_at_utc"):
        obs.setdefault(r["station_id"], []).append(dict(r))
    n_lignes = dict(con.execute("SELECT station_id, COUNT(*) FROM snapshots GROUP BY 1").fetchall())
    con.close()

    lignes, tous_episodes = [], []
    for sid, info in sorted(stations.items()):
        res, eps = analyser_station(sid, obs.get(sid, []), fin_date, fin_ts)
        res.update({k: info[k] for k in ("nom", "pays", "zone", "region_slug", "cohort", "altitude_sommet_m")})
        res["n_lignes_panel"] = n_lignes.get(sid, 0)
        res["taux_obs_ok"] = round(res["n_obs_ok"] / res["n_lignes_panel"], 3) if res["n_lignes_panel"] else None
        lignes.append(res)
        tous_episodes.extend(eps)

    C.EXPORT_DIR.mkdir(exist_ok=True)
    cols = ["station_id", "nom", "pays", "zone", "region_slug", "cohort", "altitude_sommet_m",
            "n_lignes_panel", "n_obs_ok", "taux_obs_ok", "n_obs_valides", "n_not_reported", "statut_analyse",
            "first_obs_utc", "last_obs_utc", "etat_premier_passage", "etat_dernier_passage",
            "left_censored", "right_censored_open",
            "planned_open_first", "planned_open_last", "n_revisions_planned", "planned_close_last",
            "first_open_utc", "first_open_date", "first_open_lower_utc", "first_open_upper_utc",
            "delay_vs_last_days", "delay_vs_first_days", "delay_lower_bound_days",
            "surv_time_days", "surv_event",
            "n_closures_after_open", "closed_hours_total", "closed_permanent_utc"]
    p1 = C.EXPORT_DIR / "events_stations.csv"
    with open(p1, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(lignes)
    cols_e = ["station_id", "type", "start_lower_utc", "start_utc", "end_utc", "right_censored",
              "n_obs", "duration_hours_observed", "duration_hours_max"]
    p2 = C.EXPORT_DIR / "closure_spells.csv"
    with open(p2, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols_e)
        w.writeheader()
        w.writerows(tous_episodes)

    ok = [l for l in lignes if l.get("statut_analyse") == "OK"]
    print(f"Fin du panel : {fin_ts}")
    print(f"Stations analysées : {len(ok)}/{len(lignes)}")
    print(f"  censurées à gauche (déjà ouvertes au 1er passage) : {sum(l['left_censored'] for l in ok)}")
    print(f"  ouverture observée pendant la collecte           : "
          f"{sum(1 for l in ok if not l['left_censored'] and l['right_censored_open'] == 0)}")
    print(f"  jamais vues ouvertes (censure à droite)          : {sum(l['right_censored_open'] for l in ok)}")
    d = [l["delay_vs_last_days"] for l in ok if l.get("delay_vs_last_days") is not None]
    if d:
        d.sort()
        print(f"  écart ouverture observée - prévue (jours) : médiane {d[len(d) // 2]}, min {d[0]}, max {d[-1]}, n={len(d)}")
    print(f"Épisodes de fermeture après ouverture : {len(tous_episodes)} "
          f"(dont {sum(e['right_censored'] for e in tous_episodes)} en cours à la fin)")
    print(f"-> {p1}\n-> {p2}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
