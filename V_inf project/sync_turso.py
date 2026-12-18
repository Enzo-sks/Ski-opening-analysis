# -*- coding: utf-8 -*-
"""
sync_turso.py : envoie vers Turso (base « panel ») les mises à jour de data/panel.sqlite.

Appelé automatiquement à la fin de chaque collect.py (le déclenchement des tâches ne change pas).
Peut aussi se lancer à la main :
    py sync_turso.py              # envoie tout ce qui n'a pas encore été envoyé (rattrapage compris)
    py sync_turso.py --verifier   # LECTURE SEULE : compare les schémas et liste ce qui serait envoyé
    py sync_turso.py --creer-schema  # UNE FOIS, sur décision explicite : crée sur Turso les tables/vues
                                     # ABSENTES (CREATE ... IF NOT EXISTS) ; ne supprime ni ne remplace rien

Principes :
  - Identifiants lus dans .env (TURSO_DATABASE_URL, TURSO_AUTH_TOKEN), jamais écrits dans les logs.
  - Chaque envoi = UNE requête HTTP contenant BEGIN ; upserts ; COMMIT, avec ROLLBACK automatique côté
    serveur si une étape échoue : Turso ne reste jamais à moitié mis à jour.
  - Unités atomiques : (1) stations + journal des requêtes, puis (2) un passage complet à la fois
    (runs + page_fetches + snapshots). Une unité échouée sera renvoyée au prochain appel.
  - Lignes ajoutées ou mises à jour par leur clé primaire (INSERT ... ON CONFLICT DO UPDATE).
    Aucune table n'est créée, vidée, supprimée ou remplacée. Si le schéma Turso ne correspond pas
    (table ou colonne manquante), RIEN n'est envoyé et l'erreur est journalisée.
  - Si Turso est injoignable : erreur journalisée, la base locale n'est pas touchée, rattrapage
    automatique au passage suivant.
  - L'état d'envoi est mémorisé dans la table locale « meta » (clés turso:*), jamais envoyée.
"""

import base64
import hashlib
import os
import re
import sys
from pathlib import Path

import requests

import skiinfo_common as C

# .env : d'abord à côté des scripts, sinon à la racine du dépôt (dossier parent)
ENV_FILE = next((d / ".env" for d in (C.BASE_DIR, C.BASE_DIR.parent) if (d / ".env").exists()),
                C.BASE_DIR / ".env")
TIMEOUT = 120
# Tables envoyées et leur clé primaire (doit exister sur Turso pour ON CONFLICT)
TABLES = {
    "stations": ["station_id"],
    "runs": ["run_id"],
    "page_fetches": ["run_id", "page_url"],
    "snapshots": ["station_id", "run_id"],
    "requests_log": ["id"],
    "prices": ["station_id", "run_id", "ticket_type", "category", "duration"],  # relevés de prix (collect_prices.py)
}
TAILLE_LOT = 1500  # instructions par requête HTTP pour les gros envois (relevé de prix ≈ 18 000 lignes)
VUES = ["v_historique", "v_changements", "v_resume_passages"]


class TursoErreur(Exception):
    pass


# ---------------------------------------------------------------------------
# Identifiants
# ---------------------------------------------------------------------------
def lire_env(chemin=ENV_FILE):
    """Lit KEY=VALUE dans .env (sans dépendance externe). Les variables d'environnement priment."""
    vals = {}
    if chemin.exists():
        for ligne in chemin.read_text(encoding="utf-8-sig").splitlines():
            ligne = ligne.strip()
            if not ligne or ligne.startswith("#") or "=" not in ligne:
                continue
            k, v = ligne.split("=", 1)
            k = k.strip().removeprefix("export ").strip()
            vals[k] = v.strip().strip('"').strip("'")
    for k in ("TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN"):
        if os.environ.get(k):
            vals[k] = os.environ[k]
    return vals


class Masqueur:
    """Retire URL et token de tout texte avant de le journaliser."""

    def __init__(self, *secrets):
        from urllib.parse import urlsplit
        self.secrets = [s for s in secrets if s]
        for s in list(self.secrets):  # masque aussi le nom d'hôte seul (ex. panel-xxx.turso.io)
            if "://" in s and urlsplit(s).netloc:
                self.secrets.append(urlsplit(s).netloc)

    def __call__(self, texte):
        texte = str(texte)
        for s in self.secrets:
            texte = texte.replace(s, "***")
        return texte[:500]


# ---------------------------------------------------------------------------
# Client HTTP Turso (protocole Hrana v2, endpoint /v2/pipeline)
# ---------------------------------------------------------------------------
def _valeur(v):
    if v is None:
        return {"type": "null"}
    if isinstance(v, bool):
        v = int(v)
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    if isinstance(v, float):
        return {"type": "float", "value": v}
    if isinstance(v, (bytes, bytearray)):
        return {"type": "blob", "base64": base64.b64encode(v).decode().rstrip("=")}
    return {"type": "text", "value": str(v)}


def _decoder(v):
    t = v.get("type")
    if t == "null":
        return None
    if t == "integer":
        return int(v["value"])
    if t == "float":
        return float(v["value"])
    if t == "blob":
        return base64.b64decode(v["base64"] + "=" * (-len(v["base64"]) % 4))
    return v.get("value")


def _stmt(sql, args=()):
    return {"sql": sql, "args": [_valeur(a) for a in args]}


class Turso:
    def __init__(self, url, token):
        url = url.strip()
        for schema in ("libsql://", "wss://", "ws://"):
            if url.startswith(schema):
                url = "https://" + url[len(schema):]
        self.base = url.rstrip("/")
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {token}"

    def _pipeline(self, reqs):
        """Requête sans état (baton nul) : le flux est fermé à la fin."""
        r = self.s.post(f"{self.base}/v2/pipeline", json={"baton": None, "requests": reqs + [{"type": "close"}]},
                        timeout=TIMEOUT)
        if r.status_code != 200:
            raise TursoErreur(f"HTTP {r.status_code} : {r.text[:300]}")
        resultats = r.json().get("results", [])
        for res in resultats:
            if res.get("type") == "error":
                raise TursoErreur(res.get("error", {}).get("message", "erreur inconnue"))
        return [res.get("response") for res in resultats[:-1]]

    def requete(self, sql, args=()):
        """Lecture : renvoie (noms de colonnes, lignes)."""
        rep = self._pipeline([{"type": "execute", "stmt": _stmt(sql, args)}])[0]["result"]
        cols = [c.get("name") for c in rep.get("cols", [])]
        return cols, [[_decoder(v) for v in row] for row in rep.get("rows", [])]

    def transaction(self, stmts):
        """
        Exécute stmts de façon ATOMIQUE en une seule requête HTTP :
        BEGIN ; s1 (si BEGIN ok) ; s2 (si s1 ok) ; ... ; COMMIT (si dernier ok) ; ROLLBACK (si COMMIT pas ok).
        Si la connexion tombe avant le COMMIT, le serveur abandonne la transaction.
        """
        steps = [{"stmt": _stmt("BEGIN")}]
        for s in stmts:
            steps.append({"stmt": s, "condition": {"type": "ok", "step": len(steps) - 1}})
        i_commit = len(steps)
        steps.append({"stmt": _stmt("COMMIT"), "condition": {"type": "ok", "step": i_commit - 1}})
        steps.append({"stmt": _stmt("ROLLBACK"),
                      "condition": {"type": "not", "cond": {"type": "ok", "step": i_commit}}})
        rep = self._pipeline([{"type": "batch", "batch": {"steps": steps}}])[0]["result"]
        erreurs = rep.get("step_errors", [])
        premiere = next((e for e in erreurs if e), None)
        commit_ok = (i_commit < len(rep.get("step_results", [])) and rep["step_results"][i_commit] is not None
                     and not (i_commit < len(erreurs) and erreurs[i_commit]))
        if not commit_ok:
            raise TursoErreur("transaction annulée (ROLLBACK) : "
                              + (premiere.get("message", "?") if premiere else "COMMIT non exécuté"))

    def _post_flux(self, base, baton, reqs):
        r = self.s.post(f"{base}/v2/pipeline", json={"baton": baton, "requests": reqs}, timeout=TIMEOUT)
        if r.status_code != 200:
            raise TursoErreur(f"HTTP {r.status_code} : {r.text[:300]}")
        j = r.json()
        for res in j.get("results", []):
            if res.get("type") == "error":
                raise TursoErreur(res.get("error", {}).get("message", "erreur inconnue"))
        return j.get("baton"), (j.get("base_url") or base).rstrip("/")

    def transaction_par_lots(self, stmts, taille=TAILLE_LOT):
        """
        Transaction ATOMIQUE trop grosse pour une seule requête : un flux Hrana (baton) garde la même
        connexion ; BEGIN dans la 1re requête, les instructions par lots, COMMIT dans la dernière.
        Toute erreur -> ROLLBACK explicite ; si la connexion tombe avant le COMMIT, le serveur abandonne
        la transaction à l'expiration du flux : rien n'est jamais validé à moitié.
        """
        base, baton = self.base, None
        ex = lambda s: {"type": "execute", "stmt": s}
        try:
            baton, base = self._post_flux(base, None, [ex(_stmt("BEGIN"))])
            for i in range(0, len(stmts), taille):
                baton, base = self._post_flux(base, baton, [ex(s) for s in stmts[i:i + taille]])
            self._post_flux(base, baton, [ex(_stmt("COMMIT")), {"type": "close"}])
        except Exception:
            if baton:
                try:
                    self._post_flux(base, baton, [ex(_stmt("ROLLBACK")), {"type": "close"}])
                except Exception:
                    pass
            raise


# ---------------------------------------------------------------------------
# Préparation des données
# ---------------------------------------------------------------------------
def colonnes_locales(con, table):
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]


def upserts(con, table, where="", args=()):
    cols = colonnes_locales(con, table)
    cle = TABLES[table]
    maj = ", ".join(f"{c}=excluded.{c}" for c in cols if c not in cle)
    sql = (f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
           f"ON CONFLICT ({', '.join(cle)}) DO UPDATE SET {maj}")
    return [_stmt(sql, tuple(row)) for row in con.execute(f"SELECT {', '.join(cols)} FROM {table} {where}", args)]


def meta_get(con, cle):
    r = con.execute("SELECT value FROM meta WHERE key=?", (cle,)).fetchone()
    return r[0] if r else None


def meta_set(con, cle, valeur):
    with con:
        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (cle, valeur))


def signature_run(r):
    return f"{r['status']}|{r['ended_utc']}|{r['n_ok']}|{r['n_cohort']}"


def empreinte_stations(con):
    h = hashlib.sha256()
    for row in con.execute("SELECT * FROM stations ORDER BY station_id"):
        h.update(repr(tuple(row)).encode("utf-8"))
    return h.hexdigest()


def a_envoyer(con):
    """Ce qui n'est pas encore sur Turso, d'après l'état mémorisé localement."""
    runs = [r for r in con.execute("SELECT * FROM runs ORDER BY run_id")
            if meta_get(con, f"turso:run:{r['run_id']}") != signature_run(r)]
    max_log = int(meta_get(con, "turso:requests_log_max_id") or 0)
    n_log = con.execute("SELECT COUNT(*) FROM requests_log WHERE id>?", (max_log,)).fetchone()[0]
    stations_changees = meta_get(con, "turso:stations") != empreinte_stations(con)
    return runs, max_log, n_log, stations_changees


def releves_prix(con):
    """Relevés de prix pas encore (ou plus) à jour sur Turso : [(run_id, signature)]."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prices'").fetchone():
        return []
    out = []
    for rid, n, fin, n_ok in con.execute(
            "SELECT run_id, COUNT(*), MAX(scraped_at_utc), SUM(fetch_status='OK') FROM prices GROUP BY run_id ORDER BY run_id"):
        sig = f"{n}|{fin}|{n_ok}"
        if meta_get(con, f"turso:prix:{rid}") != sig:
            out.append((rid, sig))
    return out


def verifier_schema(con, turso):
    """Compare tables, colonnes et clés locales avec Turso. Renvoie la liste des problèmes (vide = OK)."""
    problemes = []
    _, objets = turso.requete("SELECT name, type FROM sqlite_master WHERE type IN ('table','view')")
    presents = {nom: typ for nom, typ in objets}
    for table, cle in TABLES.items():
        if presents.get(table) != "table":
            problemes.append(f"table {table} absente sur Turso")
            continue
        _, info = turso.requete(f"SELECT name, pk FROM pragma_table_info('{table}')")
        distantes = {nom for nom, _ in info}
        pk = [nom for nom, p in sorted(info, key=lambda x: x[1]) if p]
        manquantes = [c for c in colonnes_locales(con, table) if c not in distantes]
        if manquantes:
            problemes.append(f"{table} : colonnes absentes sur Turso {manquantes}")
        if sorted(pk) != sorted(cle):
            problemes.append(f"{table} : clé primaire Turso {pk or 'aucune'} au lieu de {cle}")
    return problemes, [v for v in VUES if presents.get(v) != "view"]


# ---------------------------------------------------------------------------
# Synchronisation
# ---------------------------------------------------------------------------
def synchroniser(log=None, verifier_seulement=False):
    """Ne lève jamais d'exception : renvoie True si tout est à jour sur Turso, False sinon."""
    log = log or C.configurer_logs("sync_turso")
    env = lire_env()
    url, token = env.get("TURSO_DATABASE_URL"), env.get("TURSO_AUTH_TOKEN")
    masque = Masqueur(token, url)
    if not url or not token:
        log.warning("Turso : TURSO_DATABASE_URL ou TURSO_AUTH_TOKEN absent du .env, envoi ignoré.")
        return False

    con = C.ouvrir_db()
    try:
        turso = Turso(url, token)
        runs, max_log, n_log, stations_changees = a_envoyer(con)
        problemes, vues_absentes = verifier_schema(con, turso)
        if problemes:
            for p in problemes:
                log.error(f"Turso : schéma incompatible, {p}")
            log.error("Turso : AUCUN envoi (le schéma distant n'est jamais modifié automatiquement).")
            meta_set(con, "turso:last_error", "schéma incompatible : " + "; ".join(problemes))
            return False
        if vues_absentes:
            log.info(f"Turso : vues absentes côté Turso (non créées automatiquement) : {vues_absentes}")

        log.info(f"Turso : à envoyer : {len(runs)} passage(s), {n_log} ligne(s) de journal, "
                 f"stations {'modifiées' if stations_changees else 'inchangées'}, "
                 f"{len(releves_prix(con))} relevé(s) de prix")
        if verifier_seulement:
            for r in runs:
                n = con.execute("SELECT COUNT(*) FROM snapshots WHERE run_id=?", (r["run_id"],)).fetchone()[0]
                log.info(f"   passage {r['run_id']} ({r['status']}) : {n} lignes snapshots")
            return True

        # Unité 1 : stations + journal des requêtes (atomique)
        if stations_changees or n_log:
            nouveau_max = con.execute("SELECT MAX(id) FROM requests_log").fetchone()[0] or 0
            stmts = (upserts(con, "stations") if stations_changees else []) + \
                upserts(con, "requests_log", "WHERE id>? AND id<=?", (max_log, nouveau_max))
            empreinte = empreinte_stations(con)
            turso.transaction(stmts)
            meta_set(con, "turso:stations", empreinte)
            meta_set(con, "turso:requests_log_max_id", str(nouveau_max))
            log.info(f"Turso : stations/journal envoyés ({len(stmts)} lignes)")

        # Unité 2 : un passage complet à la fois (atomique)
        for r in runs:
            rid = r["run_id"]
            stmts = (upserts(con, "runs", "WHERE run_id=?", (rid,))
                     + upserts(con, "page_fetches", "WHERE run_id=?", (rid,))
                     + upserts(con, "snapshots", "WHERE run_id=?", (rid,)))
            turso.transaction(stmts)
            meta_set(con, f"turso:run:{rid}", signature_run(r))
            log.info(f"Turso : passage {rid} envoyé ({len(stmts)} lignes)")

        # Unité 3 : un relevé de prix complet à la fois (atomique, envoyé par lots dans une seule transaction)
        for rid, sig in releves_prix(con):
            stmts = upserts(con, "prices", "WHERE run_id=?", (rid,))
            turso.transaction_par_lots(stmts)
            meta_set(con, f"turso:prix:{rid}", sig)
            log.info(f"Turso : relevé de prix {rid} envoyé ({len(stmts)} lignes)")

        utc, _ = C.maintenant()
        meta_set(con, "turso:last_ok", C.iso(utc))
        meta_set(con, "turso:last_error", "")
        log.info("Turso : à jour.")
        return True
    except Exception as e:  # réseau, HTTP, rollback... : on journalise, la base locale reste intacte
        msg = masque(f"{type(e).__name__}: {e}")
        log.error(f"Turso : ÉCHEC de l'envoi, rien n'est à moitié appliqué ; nouvel essai au prochain passage. {msg}")
        try:
            meta_set(con, "turso:last_error", msg)
        except Exception:
            pass
        return False
    finally:
        con.close()


def creer_schema(log=None):
    """Crée sur Turso les tables, index et vues absents, à l'identique du local. Jamais de DROP."""
    log = log or C.configurer_logs("sync_turso")
    env = lire_env()
    masque = Masqueur(env.get("TURSO_AUTH_TOKEN"), env.get("TURSO_DATABASE_URL"))
    con = C.ouvrir_db()
    try:
        turso = Turso(env["TURSO_DATABASE_URL"], env["TURSO_AUTH_TOKEN"])
        _, existants = turso.requete("SELECT name FROM sqlite_master")
        existants = {n for (n,) in existants}
        stmts, noms = [], []
        ordre = {"table": 0, "index": 1, "view": 2}
        objets = sorted(con.execute("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL "
                                    "AND name NOT LIKE 'sqlite_%'"), key=lambda r: ordre.get(r[0], 9))
        for typ, nom, sql in objets:
            if nom in existants or typ not in ordre or nom == "meta":  # meta = état local, jamais envoyé
                continue
            sql = re.sub(r"^CREATE (TABLE|INDEX|VIEW) (?!IF NOT EXISTS)", r"CREATE \1 IF NOT EXISTS ", sql.strip())
            stmts.append(_stmt(sql))
            noms.append(f"{typ} {nom}")
        if not stmts:
            log.info("Turso : schéma déjà complet, rien à créer.")
            return True
        turso.transaction(stmts)
        log.info(f"Turso : créés -> {', '.join(noms)}")
        return True
    except Exception as e:
        log.error(f"Turso : création du schéma annulée. {masque(f'{type(e).__name__}: {e}')}")
        return False
    finally:
        con.close()


def etat_local():
    """Pour daily_check : (nombre de passages non envoyés, dernière erreur, dernier succès)."""
    con = C.ouvrir_db()
    try:
        runs, _, n_log, _ = a_envoyer(con)
        return len(runs) + len(releves_prix(con)), meta_get(con, "turso:last_error") or "", meta_get(con, "turso:last_ok")
    finally:
        con.close()


if __name__ == "__main__":
    if "--creer-schema" in sys.argv:
        sys.exit(0 if creer_schema() else 1)
    ok = synchroniser(verifier_seulement="--verifier" in sys.argv)
    sys.exit(0 if ok else 1)
