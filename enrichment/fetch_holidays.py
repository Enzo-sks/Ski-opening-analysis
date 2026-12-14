# -*- coding: utf-8 -*-
"""
fetch_holidays.py : build a daily school-holiday calendar for each country.

Why: our research question compares resort opening ON vs OFF school holidays.
The scraper does not collect holidays, so we add them from a free public API
(OpenHolidays, https://openholidaysapi.org) - no scraping, no key needed.

Output: enrichment/holidays_daily.csv, one row per (date, country):
    date, country, holiday_any, holiday_share
    - holiday_any   = 1 if at least part of the country is on school holiday that day
    - holiday_share = share of the country's regions on holiday (0 to 1)
      (useful for Germany / Switzerland, where each state / canton has its own dates)

Usage:  python enrichment/fetch_holidays.py
Run it ONCE (dates are fixed in advance). Re-run only if you change the period or countries.
"""

from datetime import date, timedelta
from pathlib import Path
import time

import pandas as pd
import requests

API = "https://openholidaysapi.org"
START = date(2026, 12, 1)    # a bit before our collection starts
END = date(2027, 1, 31)      # a bit after it ends

# Countries of our resorts + main visitor countries (people who travel to the Alps)
COUNTRIES = ["FR", "DE", "AT", "CH", "IT", "SI", "LI",   # resorts in the panel
             "NL", "BE", "PL", "CZ"]                     # visitors

OUT_FILE = Path(__file__).resolve().parent / "holidays_daily.csv"

# Countries where the API is wrong or empty: we type the official dates ourselves.
# (first day off school, last day off school), whole country.
#   FR: API adds overseas territories (La Reunion...) -> wrong. Official mainland dates:
#       classes stop Saturday 19 Dec, restart Monday 4 Jan (same for zones A, B, C).
#   IT: API has no data. Most regions: 23 Dec - 6 Jan (a few start 24 Dec).
#   SI: API has no data. "Novoletne pocitnice": 25 Dec - 1 Jan, back to school Monday 4 Jan.
MANUAL = {
    "FR": [("2026-12-19", "2027-01-03")],
    "IT": [("2026-12-23", "2027-01-06")],
    "SI": [("2026-12-25", "2027-01-03")],
}


# ---------- 1. Ask the API (one polite request at a time) ----------
def get_json(path, params):
    r = requests.get(f"{API}/{path}", params=params,
                     headers={"Accept": "application/json"}, timeout=30)
    r.raise_for_status()          # stop with a clear error if the API answers 4xx/5xx
    time.sleep(1)                 # be polite: 1 second between requests
    return r.json()


# ---------- 2. How many regions does a country have? (to compute holiday_share) ----------
def count_regions(country):
    try:
        regions = get_json("Subdivisions", {"countryIsoCode": country, "languageIsoCode": "EN"})
        return max(len(regions), 1)
    except requests.RequestException:
        return 1                  # no region list: treat the country as one block


# ---------- 3. Turn holiday periods into one row per day ----------
def manual_rows(country):
    """Same output as daily_rows, but from the dates typed in MANUAL."""
    off = set()
    for first, last in MANUAL[country]:
        d = date.fromisoformat(first)
        while d <= date.fromisoformat(last):
            off.add(d)
            d += timedelta(days=1)
    print(f"\n{country}: MANUAL dates {MANUAL[country]} (whole country)")
    rows = []
    d = START
    while d <= END:
        rows.append({"date": d.isoformat(), "country": country,
                     "holiday_any": int(d in off), "holiday_share": float(d in off)})
        d += timedelta(days=1)
    return rows


def daily_rows(country):
    if country in MANUAL:
        return manual_rows(country)
    periods = get_json("SchoolHolidays", {
        "countryIsoCode": country,
        "languageIsoCode": "EN",
        "validFrom": START.isoformat(),
        "validTo": END.isoformat(),
    })
    n_regions = count_regions(country)

    # For each day, remember which regions are on holiday ("ALL" = whole country)
    on_holiday = {}
    for p in periods:
        first = date.fromisoformat(p["startDate"])
        last = date.fromisoformat(p["endDate"])       # last day OFF school (included)
        if p.get("nationwide"):
            regions = {"ALL"}
        else:
            regions = {s["code"] for s in p.get("subdivisions", [])} or {"ALL"}
        d = first
        while d <= last:
            on_holiday.setdefault(d, set()).update(regions)
            d += timedelta(days=1)

    rows = []
    d = START
    while d <= END:
        regions = on_holiday.get(d, set())
        if "ALL" in regions:
            share = 1.0
        else:
            share = min(len(regions) / n_regions, 1.0)
        rows.append({"date": d.isoformat(), "country": country,
                     "holiday_any": int(len(regions) > 0), "holiday_share": round(share, 3)})
        d += timedelta(days=1)

    # Print the periods so a human can check them against official sources
    print(f"\n{country}: {len(periods)} holiday periods, {n_regions} regions")
    for p in periods:
        name = p["name"][0]["text"] if p.get("name") else "?"
        where = "whole country" if p.get("nationwide") else f"{len(p.get('subdivisions', []))} regions"
        print(f"   {p['startDate']} -> {p['endDate']}  {name}  ({where})")
    return rows


# ---------- 4. Run for all countries and save ----------
if __name__ == "__main__":
    all_rows = []
    for c in COUNTRIES:
        try:
            all_rows += daily_rows(c)
        except requests.RequestException as e:
            print(f"\n{c}: FAILED ({e}) - check this country by hand")

    df = pd.DataFrame(all_rows)
    df.to_csv(OUT_FILE, index=False)
    print(f"\nSaved {len(df)} rows -> {OUT_FILE}")

    # Quick check: days on holiday per country (FR should be 16 days: 19 Dec - 3 Jan)
    print(df.groupby("country")["holiday_any"].sum().rename("days_on_holiday").to_string())