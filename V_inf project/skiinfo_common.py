# -*- coding: utf-8 -*-
"""
skiinfo_common.py : briques communes du projet (configuration, client HTTP poli,
robots.txt, disjoncteur, parsing du JSON embarqué, base SQLite).

Utilisé par : build_cohort.py, collect.py, daily_check.py, export_panel.py, derive_events.py.

Source des données : chaque page région de skiinfo.fr (ex. /tyrol/bulletin-neige) embarque
ses données dans des blocs « self.__next_f.push([1,"..."]) » (Next.js). On y trouve, par
groupe d'état, un objet {"pagination": {...}, "data": [stations...]}. On lit ce JSON plutôt
que les tableaux HTML : il distingue null (inconnu) de 0, et donne des dates ISO.
"""

import gzip
import json
import logging
import random
import re
import sqlite3
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from urllib import robotparser
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests

# ---------------------------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------------------------
CONTACT_EMAIL = "enzo.sakhinis@telecom-paris.fr"  # <-- email de contact du groupe (en-tête HTTP From)

BASE_URL = "https://www.skiinfo.fr"
NETLOC = urlsplit(BASE_URL).netloc
PARSER_VERSION = "1.0.0"

PAUSE_MIN, PAUSE_MAX = 4.0, 6.0  # secondes entre deux requêtes
TIMEOUT = 30                     # secondes
MAX_ESSAIS = 3                   # essais par page (erreur réseau ou 5xx seulement)
BACKOFF_S = (15, 45)             # attente avant le 2e puis le 3e essai (+ 0 à 5 s aléatoires)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "panel.sqlite"
LOG_DIR = BASE_DIR / "logs"
RAW_DIR = BASE_DIR / "raw"            # HTML brut : échecs + échantillon hebdomadaire (gzip)
BACKUP_DIR = BASE_DIR / "backups"
EXPORT_DIR = BASE_DIR / "exports"
STOP_FILE = DATA_DIR / "STOP_DISJONCTEUR.txt"  # tant qu'il existe, aucune collecte ne démarre
LOCK_FILE = DATA_DIR / "collect.lock"
REGIONS_CSV = BASE_DIR / "regions_alpes.csv"
COHORT_CSV = BASE_DIR / "cohort_frozen.csv"
SITEMAP_LOCAL = BASE_DIR / "raw_test" / "sitemap__sitemap_website__xml.xml"

# Si un groupe d'une page est tronqué (> 100 stations), on lit aussi ces sous-régions.
# Couverture vérifiée le 11/12/2026 : savoie + hautes-savoie + isere = 107/112 stations ;
# les 5 restantes sont probablement drômoises (Font d'Urle, Col de Rousset, Lus la Jarjatte...).
FALLBACK_SOUS_REGIONS = {"alpes-du-nord": ["savoie", "hautes-savoie", "isere", "drome"]}

# Groupes d'état du JSON (vérifiés le 11/12/2026 en croisant avec les titres des tableaux)
GROUPES = {
    "1": ("Ouverte", "OPEN"),
    "2": ("Fermée", "CLOSED"),
    "3": ("Fermée temporairement", "CLOSED_TEMP"),
    "4": ("Ouvert le weekend", "OPEN_WEEKEND"),
    "5": ("Bulletin neige non communiqué", "NOT_REPORTED"),
    "6": ("Fermée définitivement", "CLOSED_PERMANENT"),
}
FLAG_ATTENDU = {"1": 1, "2": 2, "3": 3, "4": 4, "6": 6}  # le groupe 5 contient des openFlag=1
# Si une station apparaît dans plusieurs groupes, on garde le plus informatif
PRIORITE_GROUPES = ["5", "3", "6", "4", "1", "2"]

try:
    from zoneinfo import ZoneInfo
    TZ_PARIS = ZoneInfo("Europe/Paris")
except Exception:
    sys.exit("ERREUR : fuseau Europe/Paris introuvable. Installez-le : py -m pip install tzdata")

BLOCK_RX = re.compile("|".join([
    r"captcha", r"cf-chl", r"challenge-platform", r"just a moment\.\.\.",
    r"attention required", r"access denied", r"accès refusé",
    r"unusual traffic", r"trafic inhabituel", r"activité inhabituelle",
    r"automated (?:queries|requests|access|traffic)", r"requêtes automatisées",
    r"are you a robot", r"êtes-vous un robot", r"datadome", r"perimeterx",
    r"incapsula", r"bot detection", r"verify you are human",
]), re.IGNORECASE)

RX_PUSH = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', re.S)
RX_LIEN_STATION = re.compile(r'href="/([a-z0-9-]+/[a-z0-9-]+)/bulletin-neige"')


# ---------------------------------------------------------------------------
# Temps, logs, fichiers
# ---------------------------------------------------------------------------
def maintenant():
    """(heure UTC, heure de Paris), toutes deux avec fuseau."""
    utc = datetime.now(timezone.utc)
    return utc, utc.astimezone(TZ_PARIS)


def iso(dt):
    return dt.isoformat(timespec="seconds")


def configurer_logs(nom):
    """Journal texte quotidien dans logs/<nom>_AAAA-MM-JJ.log + affichage console."""
    LOG_DIR.mkdir(exist_ok=True)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    _, loc = maintenant()
    logger = logging.getLogger(nom)
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
        fh = logging.FileHandler(LOG_DIR / f"{nom}_{loc:%Y-%m-%d}.log", encoding="utf-8")
        fh.setFormatter(fmt)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(fh)
        logger.addHandler(sh)
    return logger


def verifier_config():
    if "@" not in CONTACT_EMAIL or "exemple" in CONTACT_EMAIL:
        sys.exit("ERREUR : renseignez CONTACT_EMAIL en haut de skiinfo_common.py")


def sauver_html_gz(contenu, dossier, nom):
    dossier.mkdir(parents=True, exist_ok=True)
    chemin = dossier / f"{nom}.html.gz"
    with gzip.open(chemin, "wb") as f:
        f.write(contenu)
    return chemin


def url_region(slug):
    return f"{BASE_URL}/{slug}/bulletin-neige"


def slug_page(url):
    return urlsplit(url).path.strip("/").split("/")[0]


def url_propre(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path, "", ""))


def lire_regions():
    import csv
    with open(REGIONS_CSV, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def run_id_creneau(loc):
    """Identifiant du passage = créneau : AAAA-MM-JJ_AM (avant 13 h) ou _PM. Sert à la reprise."""
    return f"{loc:%Y-%m-%d}_{'AM' if loc.hour < 13 else 'PM'}"


class Verrou:
    """Empêche deux collectes simultanées (ex. tâche planifiée + lancement manuel)."""

    def __enter__(self):
        DATA_DIR.mkdir(exist_ok=True)
        for _ in range(2):
            try:
                with open(LOCK_FILE, "x", encoding="utf-8") as f:
                    f.write(f"{iso(maintenant()[0])}\n")
                return self
            except FileExistsError:
                age = time.time() - LOCK_FILE.stat().st_mtime
                if age > 2 * 3600:  # verrou abandonné (plantage) : on le retire
                    LOCK_FILE.unlink(missing_ok=True)
                    continue
                raise RuntimeError("Un autre passage est en cours (data/collect.lock).")
        raise RuntimeError("Impossible de poser le verrou.")

    def __exit__(self, *exc):
        LOCK_FILE.unlink(missing_ok=True)
        return False


# ---------------------------------------------------------------------------
# robots.txt
# ---------------------------------------------------------------------------
def _motif_regex(motif):
    ancre = motif.endswith("$")
    if ancre:
        motif = motif[:-1]
    return re.compile("^" + "".join(".*" if c == "*" else re.escape(c) for c in motif) + ("$" if ancre else ""))


class PolitiqueRobots:
    """can_fetch (urllib.robotparser) ET contrôle RFC 9309 (jokers) ; aucune URL avec paramètres."""

    def __init__(self, texte, user_agent):
        self.ua = user_agent
        token = user_agent.split("/")[0].lower()
        self.rp = robotparser.RobotFileParser()
        self.rp.parse(texte.splitlines())
        groupes, courant, dernier_agent = [], None, False
        for brut in texte.splitlines():
            ligne = brut.split("#", 1)[0].strip()
            if ":" not in ligne:
                continue
            cle, val = (x.strip() for x in ligne.split(":", 1))
            cle = cle.lower()
            if cle == "user-agent":
                if courant is None or not dernier_agent:
                    courant = {"agents": [], "regles": [], "delay": None}
                    groupes.append(courant)
                courant["agents"].append(val.lower())
                dernier_agent = True
                continue
            dernier_agent = False
            if courant is not None and cle in ("allow", "disallow"):
                courant["regles"].append((cle, val))
            elif courant is not None and cle == "crawl-delay":
                courant["delay"] = val
        appl = [g for g in groupes if token in g["agents"]] or [g for g in groupes if "*" in g["agents"]]
        self.regles = [r for g in appl for r in g["regles"]]
        try:
            delais = [float(g["delay"]) for g in appl if g["delay"]]
            self.crawl_delay = max(delais) if delais else None
        except ValueError:
            self.crawl_delay = None

    def _rfc(self, chemin):
        lg, ok = -1, True
        for type_, motif in self.regles:
            if motif and _motif_regex(motif).match(chemin):
                if len(motif) > lg or (len(motif) == lg and type_ == "allow"):
                    lg, ok = len(motif), type_ == "allow"
        return ok

    def autorise(self, url):
        p = urlsplit(url)
        if p.netloc != NETLOC:
            return False, "hors domaine"
        if p.query or p.fragment:
            return False, "URL avec paramètres refusée"
        a, b = self.rp.can_fetch(self.ua, url), self._rfc(p.path or "/")
        return a and b, f"can_fetch={a}, RFC9309={b}"


# ---------------------------------------------------------------------------
# Client HTTP poli + disjoncteur
# ---------------------------------------------------------------------------
class Disjoncteur(Exception):
    def __init__(self, message, contenu=None):
        super().__init__(message)
        self.contenu = contenu


class ClientPoli:
    """Une requête à la fois, pause 4-6 s, User-Agent par défaut + From, disjoncteur, retry."""

    def __init__(self, log, journal=None):
        verifier_config()
        self.log = log
        self.s = requests.Session()
        self.s.headers["From"] = CONTACT_EMAIL
        self.ua = self.s.headers["User-Agent"]
        self.dernier = None
        self.crawl_delay = None
        self.n400 = 0
        self.journal = journal  # fonction(dict) -> id de ligne (journal par requête)
        self.essai = 1
        self.derniere_duree = None
        self.dernier_log_id = None

    def _pause(self):
        if self.dernier is None:
            return
        lo, hi = PAUSE_MIN, PAUSE_MAX
        if self.crawl_delay and self.crawl_delay > lo:
            lo, hi = self.crawl_delay, self.crawl_delay + 2
        reste = random.uniform(lo, hi) - (time.monotonic() - self.dernier)
        if reste > 0:
            time.sleep(reste)

    def _noter(self, url, code, duree, octets, statut):
        self.derniere_duree = round(duree, 3)
        if self.journal:
            utc, loc = maintenant()
            self.dernier_log_id = self.journal({
                "ts_utc": iso(utc), "ts_paris": iso(loc), "url": url, "attempt": self.essai,
                "http_code": code, "duree_s": round(duree, 3), "octets": octets, "statut": statut,
            })

    def _get_une(self, url, detecter=True):
        p = urlsplit(url)
        if p.query or p.fragment:
            raise ValueError(f"URL avec paramètres interdite : {url}")
        self._pause()
        t0 = time.monotonic()
        try:
            r = self.s.get(url, timeout=TIMEOUT, allow_redirects=False)
        except requests.RequestException as e:
            self.dernier = time.monotonic()
            self._noter(url, None, self.dernier - t0, 0, f"NETWORK_{type(e).__name__}")
            self.log.warning(f"Erreur réseau {type(e).__name__} sur {url}")
            return None
        self.dernier = time.monotonic()
        duree, code, n = self.dernier - t0, r.status_code, len(r.content)
        if code in (403, 429):
            self._noter(url, code, duree, n, "BLOCKED")
            raise Disjoncteur(f"HTTP {code} reçu sur {url}", r.content)
        if code == 400:
            self.n400 += 1
            if self.n400 >= 2:
                self._noter(url, code, duree, n, "BLOCKED")
                raise Disjoncteur(f"HTTP 400 répété ({self.n400} fois), dernier sur {url}", r.content)
        if detecter:
            texte = r.content.decode("utf-8", errors="ignore")
            m = BLOCK_RX.search(texte)
            if m:
                ctx = texte[max(0, m.start() - 100):m.end() + 100].replace("\n", " ")
                self._noter(url, code, duree, n, "BLOCKED")
                raise Disjoncteur(f"Motif « {m.group(0)} » trouvé sur {url}. Contexte : ...{ctx}...", r.content)
        self._noter(url, code, duree, n, "OK" if code == 200 else f"HTTP_{code}")
        return r

    def get(self, url, politique=None, detecter=True, max_redir=3):
        """GET sans redirection automatique : chaque redirection est vérifiée."""
        courant = url
        for _ in range(max_redir + 1):
            r = self._get_une(courant, detecter=detecter)
            if r is None or r.status_code not in (301, 302, 303, 307, 308):
                return r, courant
            cible = urljoin(courant, r.headers.get("Location", ""))
            p = urlsplit(cible)
            if p.netloc != NETLOC or p.query:
                self.log.warning(f"Redirection non suivie (domaine/paramètres) : {cible}")
                return r, courant
            cible = url_propre(cible)
            if politique is not None and not politique.autorise(cible)[0]:
                self.log.warning(f"Redirection interdite par robots.txt : {cible}")
                return r, courant
            self.log.info(f"Redirection {r.status_code} : {courant} -> {cible}")
            courant = cible
        return None, courant

    def get_avec_retry(self, url, politique):
        """3 essais au maximum, seulement pour erreur réseau / 5xx / 408. Renvoie (r, url_finale, n_essais)."""
        r, finale = None, url
        for essai in range(1, MAX_ESSAIS + 1):
            self.essai = essai
            r, finale = self.get(url, politique)
            if r is not None and r.status_code < 500 and r.status_code != 408:
                return r, finale, essai
            if essai < MAX_ESSAIS:
                attente = BACKOFF_S[essai - 1] + random.uniform(0, 5)
                code = r.status_code if r is not None else "réseau"
                self.log.warning(f"Échec ({code}) sur {url}, nouvel essai dans {attente:.0f} s")
                time.sleep(attente)
        return r, finale, MAX_ESSAIS


ATTENTES_RESEAU_S = (30, 60, 120, 180)  # au réveil d'une veille, le Wi-Fi peut mettre du temps à revenir


def charger_robots(client):
    r, _ = client.get(BASE_URL + "/robots.txt", detecter=False)
    for attente in ATTENTES_RESEAU_S:
        if r is not None:
            break
        client.log.warning(f"Réseau indisponible (réveil de veille ?) : nouvel essai de robots.txt dans {attente} s")
        time.sleep(attente)
        r, _ = client.get(BASE_URL + "/robots.txt", detecter=False)
    if r is None or r.status_code != 200:
        raise RuntimeError(f"robots.txt illisible ({getattr(r, 'status_code', 'réseau')}) : arrêt par prudence")
    pol = PolitiqueRobots(r.content.decode("utf-8", errors="replace"), client.ua)
    client.crawl_delay = pol.crawl_delay
    return pol


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------
def extraire_flight(html):
    """Concatène les blocs self.__next_f.push([1,"..."]) décodés. Lève ValueError si illisible."""
    morceaux = RX_PUSH.findall(html)
    if not morceaux:
        raise ValueError("aucun bloc self.__next_f trouvé")
    return "".join(json.loads('"' + m + '"') for m in morceaux)


def extraire_groupes(flight):
    """{clé_groupe: {"pagination": {...}, "data": [stations]}} ; ignore les doublons et les formes par référence."""
    dec = json.JSONDecoder()
    groupes = {}
    for m in re.finditer(r'"(\w+)":\{"pagination":', flight):
        try:
            obj, _ = dec.raw_decode(flight, m.end() - len('{"pagination":'))
        except ValueError:
            continue
        data = obj.get("data") if isinstance(obj, dict) else None
        if not isinstance(data, list):
            continue
        if not all(isinstance(d, dict) and isinstance(d.get("status"), dict) for d in data):
            continue
        cle = m.group(1)
        if cle not in GROUPES and not data:
            continue
        groupes.setdefault(cle, {"pagination": obj.get("pagination") or {}, "data": data})
    return groupes


def groupes_tronques(groupes):
    """Liste (clé, count, reçus) des groupes où count > nombre de stations reçues."""
    out = []
    for cle, g in groupes.items():
        count = g["pagination"].get("count")
        if isinstance(count, int) and count > len(g["data"]):
            out.append((cle, count, len(g["data"])))
    return out


def stations_par_priorite(groupes):
    """{station_id: (clé retenue, objet, [toutes les clés])} : une station = une ligne."""
    vues = {}
    for cle, g in groupes.items():
        for d in g["data"]:
            sid = station_id(d)
            if sid:
                vues.setdefault(sid, []).append((cle, d))
    out = {}
    for sid, lst in vues.items():
        lst.sort(key=lambda x: PRIORITE_GROUPES.index(x[0]) if x[0] in PRIORITE_GROUPES else 99)
        out[sid] = (lst[0][0], lst[0][1], [c for c, _ in lst])
    return out


def extraire_altitude(flight):
    """(base, sommet, dénivelé) depuis une page station, ou (None, None, None)."""
    dec = json.JSONDecoder()
    for m in re.finditer(r'"elevation":\{', flight):
        try:
            obj, _ = dec.raw_decode(flight, m.end() - 1)
        except ValueError:
            continue
        if isinstance(obj, dict) and ("base" in obj or "summit" in obj):
            return _nombre(obj.get("base")), _nombre(obj.get("summit")), _nombre(obj.get("verticalDrop"))
    m = re.search(r'"elevation":"\$([0-9a-f]+)"', flight)  # forme par référence
    if m:
        m2 = re.search(r"(?:^|\n)" + m.group(1) + r":(\{[^}]*\})", flight)
        if m2:
            obj = json.loads(m2.group(1))
            return _nombre(obj.get("base")), _nombre(obj.get("summit")), _nombre(obj.get("verticalDrop"))
    return None, None, None


def _nombre(x):
    if x is None or isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return x
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _dict(x):
    return x if isinstance(x, dict) else {}


def _date_iso(x):
    if not isinstance(x, str) or len(x) < 10:
        return None
    try:
        return date.fromisoformat(x[:10]).isoformat()
    except ValueError:
        return None


def station_id(d):
    r, s = d.get("region"), d.get("slug")
    return f"{r}/{s}" if isinstance(r, str) and isinstance(s, str) and r and s else None


def normaliser_station(d, cle, scraped_utc, scrape_date_local):
    """Objet JSON d'une station -> dict de colonnes. Jamais de 0 inventé : None si absent."""
    label, norm = GROUPES.get(cle, (f"groupe_{cle}", "UNKNOWN"))
    st, snow = _dict(d.get("status")), _dict(d.get("snow"))
    lifts, runs, km = _dict(d.get("lifts")), _dict(d.get("runs")), _dict(d.get("km"))
    cw = _dict(d.get("currentWeather"))
    flag = st.get("openFlag")
    attendu = FLAG_ATTENDU.get(cle)
    runs_open = _nombre(runs.get("open"))

    # Prévision : somme des 3 premiers jours à partir de la date météo du jour
    fc = d.get("forecast") if isinstance(d.get("forecast"), list) else []
    jour0 = _date_iso(cw.get("date")) or scrape_date_local.isoformat()
    vals = [_nombre(f.get("snow")) for f in fc
            if isinstance(f, dict) and (_date_iso(f.get("date")) or "") >= jour0][:3]
    vals = [v for v in vals if v is not None]
    prev3 = round(sum(vals), 2) if vals else None

    upd, age = d.get("updatedAt"), None
    try:
        age = round((scraped_utc - datetime.fromisoformat(upd)).total_seconds() / 86400, 2)
    except (TypeError, ValueError):
        pass

    def temp(zone, cle_t):
        return _nombre(_dict(cw.get(zone)).get(cle_t))

    return {
        "station_id": station_id(d),
        "uuid": d.get("uuid"),
        "nom": d.get("title"),
        "region_slug": d.get("region"),
        "pays_code": (d.get("country_code") or "")[:2] or None,
        "group_key": cle,
        "etat_brut": label,
        "etat_norm": norm,
        "open_flag": flag if isinstance(flag, int) else None,
        "flag_coherent": None if attendu is None else int(flag == attendu),
        "snow_base_cm": _nombre(snow.get("base")),
        "snow_mid_cm": _nombre(snow.get("middle")),
        "snow_summit_cm": _nombre(snow.get("summit")),
        "snow_24h_cm": _nombre(snow.get("last24")),
        "snow_48h_cm": _nombre(snow.get("last48")),
        "snow_72h_cm": _nombre(snow.get("last72")),
        "forecast_snow_3d_cm": prev3,
        "forecast_json": json.dumps(fc, ensure_ascii=False, separators=(",", ":")) if fc else None,
        "lifts_open": _nombre(lifts.get("open")),
        "lifts_total": _nombre(lifts.get("total")),
        "runs_open": runs_open,
        "runs_total": _nombre(runs.get("total")),
        # openPercent vaut 0 même quand « open » est inconnu : on le neutralise dans ce cas
        "runs_open_pct": _nombre(runs.get("openPercent")) if runs_open is not None else None,
        "km_open": _nombre(km.get("open")),
        "km_total": _nombre(km.get("total")),
        "opening_date_raw": st.get("openingDate"),
        "opening_date": _date_iso(st.get("openingDate")),
        "closing_date_raw": st.get("closingDate"),
        "closing_date": _date_iso(st.get("closingDate")),
        "updated_at_raw": upd,
        "report_age_days": age,
        "surface_type": d.get("surfaceType"),
        "temp_base_min": temp("base", "min"), "temp_base_max": temp("base", "max"),
        "temp_mid_min": temp("mid", "min"), "temp_mid_max": temp("mid", "max"),
        "temp_summit_min": temp("summit", "min"), "temp_summit_max": temp("summit", "max"),
        "wind": _nombre(cw.get("wind")),
        "weather_type": cw.get("type"),
        "weather_date": _date_iso(cw.get("date")),
        "raw_json": json.dumps(d, ensure_ascii=False, separators=(",", ":")),
    }


# ---------------------------------------------------------------------------
# Base SQLite
# ---------------------------------------------------------------------------
SNAP_COLS = [
    # technique
    "run_id", "station_id", "scraped_at_utc", "scrape_date", "scrape_time_local", "page_url",
    "http_code", "fetch_status", "parser_version", "page_hash",
    # état
    "group_key", "groups_all", "etat_brut", "etat_norm", "open_flag", "flag_coherent",
    # neige
    "snow_base_cm", "snow_mid_cm", "snow_summit_cm", "snow_24h_cm", "snow_48h_cm", "snow_72h_cm",
    "forecast_snow_3d_cm", "forecast_json",
    # ouverture
    "lifts_open", "lifts_total", "runs_open", "runs_total", "runs_open_pct", "km_open", "km_total",
    # dates
    "opening_date_raw", "opening_date", "closing_date_raw", "closing_date", "updated_at_raw", "report_age_days",
    # météo
    "surface_type", "temp_base_min", "temp_base_max", "temp_mid_min", "temp_mid_max",
    "temp_summit_min", "temp_summit_max", "wind", "weather_type", "weather_date",
    # brut
    "raw_json",
]

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS stations (
    station_id TEXT PRIMARY KEY,      -- <region>/<slug> (chemin de l'URL)
    uuid TEXT, nom TEXT, pays TEXT, pays_code TEXT, region_slug TEXT,
    region_page TEXT,                 -- page région lue pour cette station
    zone TEXT,                        -- alpin / bordure (variable de contrôle)
    url TEXT, cohort TEXT, date_inclusion TEXT,
    etat_inclusion TEXT,
    altitude_base_m REAL, altitude_sommet_m REAL, denivele_m REAL, altitude_fetched_utc TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, started_utc TEXT, ended_utc TEXT, status TEXT,
    n_pages INTEGER, n_pages_ok INTEGER, n_cohort INTEGER, n_ok INTEGER, n_added INTEGER,
    pct_success REAL, parser_version TEXT, notes TEXT
);
CREATE TABLE IF NOT EXISTS page_fetches (
    run_id TEXT, page_url TEXT, ts_utc TEXT, http_code INTEGER, fetch_status TEXT,
    n_attempts INTEGER, n_json_stations INTEGER, n_html_links INTEGER, truncated TEXT,
    page_hash TEXT, PRIMARY KEY (run_id, page_url)
);
CREATE TABLE IF NOT EXISTS requests_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, ts_utc TEXT, ts_paris TEXT, url TEXT,
    attempt INTEGER, http_code INTEGER, duree_s REAL, octets INTEGER, statut TEXT, parse_ok INTEGER
);
CREATE TABLE IF NOT EXISTS snapshots (
    {", ".join(SNAP_COLS)},
    PRIMARY KEY (station_id, run_id)
);
CREATE INDEX IF NOT EXISTS idx_snap_run ON snapshots(run_id);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- ===== VUES D'HISTORIQUE (calculées à la volée, rien n'est dupliqué) =====
-- Historique lisible : une ligne par station et par passage réussi
CREATE VIEW IF NOT EXISTS v_historique AS
SELECT s.run_id, s.scrape_date, s.scrape_time_local, st.pays, st.zone, st.nom, s.station_id,
       s.etat_norm, s.runs_open, s.runs_total, s.lifts_open, s.lifts_total,
       s.snow_base_cm, s.snow_summit_cm, s.snow_72h_cm, s.forecast_snow_3d_cm,
       s.opening_date, s.closing_date, s.report_age_days, s.temp_base_max, s.temp_summit_max
FROM snapshots s JOIN stations st USING (station_id)
WHERE s.fetch_status = 'OK';

-- Changements entre deux observations réussies consécutives d'une même station
CREATE VIEW IF NOT EXISTS v_changements AS
WITH o AS (
  SELECT s.station_id, s.run_id, s.scrape_time_local, s.etat_norm, s.opening_date, s.runs_open,
         LAG(s.run_id)       OVER w AS run_id_avant,
         LAG(s.etat_norm)    OVER w AS etat_avant,
         LAG(s.opening_date) OVER w AS opening_date_avant,
         LAG(s.runs_open)    OVER w AS runs_open_avant
  FROM snapshots s WHERE s.fetch_status = 'OK'
  WINDOW w AS (PARTITION BY s.station_id ORDER BY s.scraped_at_utc)
)
SELECT o.scrape_time_local, o.run_id_avant, o.run_id, st.pays, st.nom, o.station_id,
       CASE WHEN o.etat_avant IS NOT o.etat_norm THEN 'ETAT'
            WHEN o.opening_date_avant IS NOT o.opening_date THEN 'DATE_PREVUE'
            ELSE 'PISTES' END AS type_changement,
       o.etat_avant, o.etat_norm AS etat_apres,
       o.opening_date_avant, o.opening_date AS opening_date_apres,
       o.runs_open_avant, o.runs_open AS runs_open_apres
FROM o JOIN stations st USING (station_id)
WHERE o.run_id_avant IS NOT NULL
  AND (o.etat_avant IS NOT o.etat_norm
       OR o.opening_date_avant IS NOT o.opening_date
       OR o.runs_open_avant IS NOT o.runs_open);

-- Résumé par passage et par pays
CREATE VIEW IF NOT EXISTS v_resume_passages AS
SELECT s.run_id, MIN(s.scrape_time_local) AS heure, st.pays,
       COUNT(*) AS n_stations,
       SUM(s.fetch_status = 'OK') AS n_ok,
       SUM(s.etat_norm IN ('OPEN','OPEN_WEEKEND')) AS ouvertes,
       SUM(s.etat_norm IN ('CLOSED','CLOSED_TEMP')) AS fermees,
       SUM(s.etat_norm = 'NOT_REPORTED') AS non_communique,
       ROUND(100.0 * SUM(s.etat_norm IN ('OPEN','OPEN_WEEKEND')) / NULLIF(SUM(s.fetch_status = 'OK'), 0), 1) AS pct_ouvertes,
       ROUND(AVG(s.snow_summit_cm), 1) AS neige_sommet_moy_cm
FROM snapshots s JOIN stations st USING (station_id)
GROUP BY s.run_id, st.pays;
"""


def ouvrir_db():
    DATA_DIR.mkdir(exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    return con


def journal_db(con, run_id):
    """Fonction de journalisation par requête (table requests_log)."""
    def ecrire(row):
        cur = con.execute(
            "INSERT INTO requests_log(run_id, ts_utc, ts_paris, url, attempt, http_code, duree_s, octets, statut)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, row["ts_utc"], row["ts_paris"], row["url"], row["attempt"], row["http_code"],
             row["duree_s"], row["octets"], row["statut"]))
        con.commit()
        return cur.lastrowid
    return ecrire


def marquer_parse(con, log_id, ok):
    if log_id:
        con.execute("UPDATE requests_log SET parse_ok=? WHERE id=?", (int(ok), log_id))
        con.commit()
