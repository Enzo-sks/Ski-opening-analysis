# -*- coding: utf-8 -*-
"""
export_panel.py : exporte le panel (snapshots + infos stations + infos passage) en CSV ou Parquet.

Utilisation (PowerShell) :
    py export_panel.py                 # exports/panel_AAAA-MM-JJ.csv
    py export_panel.py --parquet       # exports/panel_AAAA-MM-JJ.parquet (pip install pandas pyarrow)
    py export_panel.py --sans-json     # sans les colonnes raw_json / forecast_json (fichier plus léger)

Depuis Python :  from export_panel import exporter ; exporter("parquet")
"""

import csv
import sys

import skiinfo_common as C

REQUETE = """
SELECT s.*,
       st.nom, st.pays, st.pays_code, st.region_slug, st.region_page, st.zone, st.url AS station_url,
       st.cohort, st.date_inclusion, st.altitude_base_m, st.altitude_sommet_m, st.denivele_m,
       r.status AS run_status, r.started_utc AS run_started_utc
FROM snapshots s
JOIN stations st USING (station_id)
LEFT JOIN runs r USING (run_id)
ORDER BY s.station_id, s.scraped_at_utc
"""


def exporter(format_="csv", sans_json=False):
    C.EXPORT_DIR.mkdir(exist_ok=True)
    _, loc = C.maintenant()
    con = C.ouvrir_db()
    cur = con.execute(REQUETE)
    cols = [d[0] for d in cur.description]
    garder = [i for i, c in enumerate(cols) if not (sans_json and c in ("raw_json", "forecast_json"))]
    noms = [cols[i] for i in garder]

    if format_ == "parquet":
        try:
            import pandas as pd
        except ImportError:
            sys.exit("Parquet : installez d'abord  py -m pip install pandas pyarrow")
        df = pd.DataFrame([[row[i] for i in garder] for row in cur], columns=noms)
        chemin = C.EXPORT_DIR / f"panel_{loc:%Y-%m-%d}.parquet"
        df.to_parquet(chemin, index=False)
        n = len(df)
    else:
        chemin = C.EXPORT_DIR / f"panel_{loc:%Y-%m-%d}.csv"
        n = 0
        with open(chemin, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(noms)
            for row in cur:
                w.writerow([row[i] for i in garder])
                n += 1
    con.close()
    print(f"{n} lignes, {len(noms)} colonnes -> {chemin}")
    return chemin


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    exporter("parquet" if "--parquet" in sys.argv else "csv", sans_json="--sans-json" in sys.argv)
