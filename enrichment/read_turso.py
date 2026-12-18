# -*- coding: utf-8 -*-
"""
read_turso.py : read the team database on Turso (read-only).

What it does:
  1. Reads the URL and the READ-ONLY token from the .env file (never from the code).
  2. Sends SQL queries to Turso over HTTP (same method as sync_turso.py).
  3. Returns the result as a pandas DataFrame.

Usage (in the repo folder, with the venv active):
    python enrichment/read_turso.py          # prints a health check of the collection
From a notebook:
    from read_turso import query
    df = query("SELECT * FROM v_historique LIMIT 5")
"""

from pathlib import Path
import base64
import os

import pandas as pd
import requests

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


# ---------- 1. Read the secrets from .env ----------
def read_env(path=ENV_FILE):
    """Read KEY=VALUE lines from .env into a dict. Lines starting with # are ignored."""
    values = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
    return values


ENV = read_env()
URL = ENV.get("TURSO_DATABASE_URL") or os.environ.get("TURSO_DATABASE_URL", "")
TOKEN = ENV.get("TURSO_AUTH_TOKEN_RO") or os.environ.get("TURSO_AUTH_TOKEN_RO", "")

# Turso gives a "libsql://" address; its HTTP API uses the same host with "https://".
BASE_URL = URL.replace("libsql://", "https://")


# ---------- 2. Turso sends each value as {"type": ..., "value": ...}: turn it into Python ----------
def decode(cell):
    t = cell.get("type")
    v = cell.get("value")
    if t == "null":
        return None
    if t == "integer":
        return int(v)          # integers arrive as text to avoid precision loss
    if t == "float":
        return float(v)
    if t == "blob":
        b = cell.get("base64", "")
        return base64.b64decode(b + "=" * (-len(b) % 4))
    return v                   # text


# ---------- 3. Send one SQL query, get a DataFrame ----------
def query(sql):
    if not BASE_URL or not TOKEN:
        raise SystemExit("Missing TURSO_DATABASE_URL or TURSO_AUTH_TOKEN_RO in .env")
    reponse = requests.post(
        f"{BASE_URL}/v2/pipeline",
        headers={"Authorization": f"Bearer {TOKEN}"},
        json={"baton": None,                         # Turso needs these two fields,
              "requests": [{"type": "execute", "stmt": {"sql": sql, "args": []}},  # even empty
                           {"type": "close"}]},
        timeout=60,
    )
    if reponse.status_code != 200:                   # show Turso's own message (401 = bad token)
        raise SystemExit(f"HTTP {reponse.status_code}: {reponse.text[:300]}")
    result = reponse.json()["results"][0]
    if result["type"] == "error":                    # SQL error (typo, unknown column...)
        raise RuntimeError(result["error"]["message"])
    data = result["response"]["result"]
    columns = [c["name"] for c in data["cols"]]
    rows = [[decode(cell) for cell in row] for row in data["rows"]]
    return pd.DataFrame(rows, columns=columns)


# ---------- 4. Health check: did the last runs work? ----------
if __name__ == "__main__":
    runs = query("""
        SELECT run_id, status, n_cohort, n_ok, pct_success
        FROM runs
        ORDER BY run_id DESC
        LIMIT 10
    """)
    print("Last 10 collection runs:")
    print(runs.to_string(index=False))

    size = query("SELECT COUNT(*) AS n_rows, COUNT(DISTINCT station_id) AS n_stations, "
                 "COUNT(DISTINCT scrape_date) AS n_days FROM snapshots WHERE fetch_status = 'OK'")
    print("\nValid observations so far:")
    print(size.to_string(index=False))