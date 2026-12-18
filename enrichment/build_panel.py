# -*- coding: utf-8 -*-
"""
build_panel.py : build the ANALYSIS table = ski data (Turso) + school holidays.

Why: the scraper gives what resorts open (outcome) and snow / weather (controls),
fetch_holidays.py gives the holidays (main explanatory variable).
To analyse, we need them in ONE table: one row per station and per day.

Steps:
  1. Download the ski data from Turso, one run at a time, and save it in data/ (raw copy).
  2. Keep ONE observation per station and per day (the evening run when it exists).
  3. Add calendar variables: weekday, is_weekend.
  4. Add holidays: for the resort's own country, and for the main visitor countries.
  5. Add outcomes in %: share of lifts open, share of runs open.
  6. Save data/panel_analysis.csv and print checks.

Usage:  python enrichment/build_panel.py
data/ is in .gitignore: the data stays on your computer (Skiinfo's terms), only the code goes on GitHub.
"""

from pathlib import Path

import pandas as pd

from read_turso import query

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
HOLIDAYS_FILE = Path(__file__).resolve().parent / "holidays_daily.csv"
VISITOR_COUNTRIES = ["FR", "DE", "NL", "BE", "CH", "IT", "AT", "PL", "CZ"]

# Only the columns we need (raw_json is big and not useful for the analysis)
COLUMNS = """
    s.run_id, s.station_id, s.scrape_date, s.scrape_time_local, s.report_age_days,
    s.etat_norm, s.open_flag,
    s.lifts_open, s.lifts_total, s.runs_open, s.runs_total, s.km_open, s.km_total,
    s.snow_base_cm, s.snow_summit_cm, s.snow_24h_cm, s.snow_72h_cm, s.forecast_snow_3d_cm,
    s.opening_date, s.temp_base_max, s.temp_summit_max,
    st.nom, st.pays_code, st.zone, st.altitude_base_m, st.altitude_sommet_m
"""


# ---------- 1. Download, one run at a time ----------
def download():
    # One run = 765 rows: small requests are safer than one huge request
    runs = query("SELECT run_id FROM runs WHERE status = 'COMPLETE' ORDER BY run_id")["run_id"]
    # Keep only real runs (they start with a date, e.g. 2026-12-14_AM); test runs are excluded
    runs = [r for r in runs if r[:4].isdigit()]
    parts = []
    for run_id in runs:
        parts.append(query(f"""
            SELECT {COLUMNS}
            FROM snapshots s JOIN stations st USING (station_id)
            WHERE s.run_id = '{run_id}' AND s.fetch_status = 'OK'
        """))
        print(f"  {run_id}: {len(parts[-1])} rows")
    df = pd.concat(parts, ignore_index=True)
    DATA_DIR.mkdir(exist_ok=True)
    df.to_csv(DATA_DIR / "panel_raw.csv", index=False)   # raw copy: no need to ask Turso again
    return df


# ---------- 2. One row per station and per day ----------
def one_per_day(df):
    # Resorts update their report about once a day. The evening run (PM) shows the day's
    # final situation, so we keep PM and use AM only if PM is missing.
    df["slot"] = df["run_id"].str[-2:]                       # "AM" or "PM"
    df = df.sort_values(["station_id", "scrape_date", "slot"])   # AM before PM
    return df.drop_duplicates(["station_id", "scrape_date"], keep="last")


# ---------- 3 + 4. Calendar and holidays ----------
def add_calendar(df):
    df["date"] = pd.to_datetime(df["scrape_date"])
    df["weekday"] = df["date"].dt.day_name()
    df["is_weekend"] = df["date"].dt.day_of_week.isin([5, 6]).astype(int)   # Saturday, Sunday

    hol = pd.read_csv(HOLIDAYS_FILE, parse_dates=["date"])

    # 4a. Holiday in the resort's OWN country (share of its regions on holiday)
    own = hol.rename(columns={"country": "pays_code", "holiday_share": "holiday_home"})
    df = df.merge(own[["date", "pays_code", "holiday_home"]], on=["date", "pays_code"], how="left")

    # 4b. Holidays in VISITOR countries: one column per country (same value for all resorts that day)
    wide = (hol[hol["country"].isin(VISITOR_COUNTRIES)]
            .pivot(index="date", columns="country", values="holiday_share")
            .add_prefix("holiday_"))
    df = df.merge(wide, left_on="date", right_index=True, how="left")
    return df


# ---------- 5. Outcomes in % ----------
def add_outcomes(df):
    # A % lets us compare a small resort (5 lifts) with a big one (80 lifts)
    df["lifts_open_pct"] = 100 * df["lifts_open"] / df["lifts_total"]
    df["runs_open_pct"] = 100 * df["runs_open"] / df["runs_total"]
    # Plausibility: a % must be between 0 and 100; otherwise the data is wrong -> missing
    for col in ["lifts_open_pct", "runs_open_pct"]:
        df.loc[(df[col] < 0) | (df[col] > 100), col] = None
    return df


# ---------- 6. Run and check ----------
if __name__ == "__main__":
    print("1. Downloading from Turso...")
    raw = download()
    panel = one_per_day(raw)
    panel = add_calendar(panel)
    panel = add_outcomes(panel)
    panel = panel.drop(columns=["slot"])
    panel.to_csv(DATA_DIR / "panel_analysis.csv", index=False)

    print(f"\nRaw rows: {len(raw)}  ->  station-days: {len(panel)}")
    print(f"Stations: {panel['station_id'].nunique()}, days: {panel['scrape_date'].nunique()} "
          f"({panel['scrape_date'].min()} to {panel['scrape_date'].max()})")
    print("\nMissing holiday_home (should be 0):", panel["holiday_home"].isna().sum())
    print("\nStation-days per country:")
    print(panel["pays_code"].value_counts().to_string())
    print("\nAverage % of lifts open, by day (open resorts only):")
    print(panel[panel["open_flag"] == 1].groupby("scrape_date")["lifts_open_pct"].mean().round(1).to_string())
    print(f"\nSaved -> {DATA_DIR / 'panel_analysis.csv'}")