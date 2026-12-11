# -*- coding: utf-8 -*-
"""
test_skiinfo.py : ÉTAPE 1 (TEST) du projet « ouverture des stations de ski ».

Ce script NE COLLECTE PAS le panel. Il vérifie seulement si la collecte est faisable
et éthiquement acceptable :
  a) lit robots.txt, affiche les règles utiles et vérifie chaque URL de test ;
  b) charge au maximum 5 pages de liste et affiche : code HTTP, taille, stations
     détectées (estimation), présence de « Ouverte », « Fermée », « Bulletin neige non communiqué » ;
  c) sauvegarde le HTML brut dans raw_test/ ;
  d) télécharge UNE SEULE page de station, pour voir ce qu'elle apporte en plus ;
  e) liste les URLs de pages région/pays trouvées dans les liens (sans paramètres, sans les visiter).

Nombre maximal de requêtes : 1 (robots.txt) + 5 (listes) + 1 (station), plus d'éventuelles
redirections, toutes vérifiées dans robots.txt.

Installation (PowerShell) :
    py -m pip install requests beautifulsoup4 tzdata
    (tzdata est nécessaire sous Windows pour le fuseau Europe/Paris)

Utilisation (PowerShell), depuis le dossier du projet :
    py test_skiinfo.py
    py test_skiinfo.py /suisse/bulletin-neige.html /autriche/bulletin-neige.html
    py test_skiinfo.py /suisse/bulletin-neige.html --station /alpes-du-nord/tignes/bulletin-neige.html

Les chemins passés en argument s'ajoutent aux 3 pages par défaut (5 pages au total au maximum).
Toute la sortie console est aussi copiée dans raw_test/console_output.txt.
"""

import csv
import hashlib
import json
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib import robotparser
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# CONFIGURATION : à remplir avant de lancer
# ---------------------------------------------------------------------------
CONTACT_EMAIL = "enzo.sakhinis@telecom-paris.fr"  # <-- METTRE ICI l'email de contact du groupe

BASE_URL = "https://www.skiinfo.fr"
NETLOC = urlsplit(BASE_URL).netloc

# Les 3 pages par défaut (les 2 autres viennent de la ligne de commande)
DEFAULT_LIST_PATHS = [
    "/france/bulletin-neige",
    "/alpes-du-nord/bulletin-neige.html",
    "/europe/bulletin-neige",
]
MAX_LIST_PAGES = 5

PAUSE_MIN, PAUSE_MAX = 4.0, 6.0  # secondes entre deux requêtes (aléatoire)
TIMEOUT = 30                     # secondes
PARSER_VERSION = "test-0.1"

RAW_DIR = Path(__file__).resolve().parent / "raw_test"

# Fuseau horaire de Paris (sous Windows, nécessite le paquet « tzdata »)
try:
    from zoneinfo import ZoneInfo
    TZ_PARIS = ZoneInfo("Europe/Paris")
except Exception:  # ZoneInfoNotFoundError si tzdata absent
    TZ_PARIS = None

# Motifs indiquant une détection d'activité automatisée (ou une page de défi anti-bot).
# Volontairement prudents : en cas de doute, on s'arrête et on regarde.
BLOCK_PATTERNS = [
    r"captcha", r"cf-chl", r"challenge-platform", r"just a moment\.\.\.",
    r"attention required", r"access denied", r"accès refusé", r"acces refuse",
    r"unusual traffic", r"trafic inhabituel", r"activité inhabituelle",
    r"automated (?:queries|requests|access|traffic)", r"requêtes automatisées",
    r"are you a robot", r"êtes-vous un robot", r"etes-vous un robot",
    r"datadome", r"perimeterx", r"px-captcha", r"incapsula", r"distil_r",
    r"bot detection", r"verify you are human", r"vérifiez que vous êtes humain",
]
BLOCK_RX = re.compile("|".join(BLOCK_PATTERNS), re.IGNORECASE)

# Liens de type /<region>/bulletin-neige(.html) et /<region>/<station>/bulletin-neige(.html)
RX_REGION = re.compile(r"^/([a-z0-9-]+)/bulletin-neige(?:\.html)?/?$", re.IGNORECASE)
RX_STATION = re.compile(r"^/([a-z0-9-]+)/([a-z0-9-]+)/bulletin-neige(?:\.html)?/?$", re.IGNORECASE)

# Motifs « x/y » (pistes, remontées) : « 12/76 » ou « -/76 », mais pas les dates 12/12/2026
RX_RATIO = re.compile(r"(?<![\d/])(\d{1,3}|-)\s*/\s*(\d{1,3})(?![\d/])")
RX_DATE_TXT = re.compile(
    r"\b\d{1,2}(?:er)?\s+(?:janv|févr|fevr|mars|avr|mai|juin|juil|août|aout|sept|oct|nov|déc|dec)"
    r"[a-zéû]*\.?(?:\s+\d{4})?",
    re.IGNORECASE,
)
RX_DATE_NUM = re.compile(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b")
RX_PAGINATION = re.compile(r"afficher la suite|afficher plus|voir plus|charger plus|page suivante",
                           re.IGNORECASE)


class Disjoncteur(Exception):
    """Levée dès qu'un signal de blocage apparaît : le script s'arrête net."""


# ---------------------------------------------------------------------------
# Utilitaires
# ---------------------------------------------------------------------------
class Tee:
    """Écrit à la fois dans la console et dans un fichier (pour me renvoyer la sortie)."""

    def __init__(self, *streams):
        self.streams = streams

    def write(self, s):
        for st in self.streams:
            st.write(s)

    def flush(self):
        for st in self.streams:
            st.flush()


def maintenant():
    """Renvoie (heure UTC, heure de Paris ou None)."""
    utc = datetime.now(timezone.utc)
    return utc, (utc.astimezone(TZ_PARIS) if TZ_PARIS else None)


def nom_fichier(url, prefixe=""):
    """Transforme une URL en nom de fichier lisible : /france/bulletin-neige -> france__bulletin-neige."""
    chemin = urlsplit(url).path.strip("/")
    chemin = re.sub(r"\.html$", "", chemin)
    nom = re.sub(r"[^a-zA-Z0-9_-]+", "__", chemin) or "racine"
    return prefixe + nom


def url_propre(url):
    """Supprime paramètres et fragment."""
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path, "", ""))


def titre(txt):
    print()
    print("=" * 78)
    print(txt)
    print("=" * 78)


# ---------------------------------------------------------------------------
# robots.txt
# ---------------------------------------------------------------------------
def _pattern_vers_regex(motif):
    """Motif robots.txt (avec * et $ éventuels) -> regex, selon la RFC 9309."""
    ancre = motif.endswith("$")
    if ancre:
        motif = motif[:-1]
    rx = "".join(".*" if c == "*" else re.escape(c) for c in motif)
    return re.compile("^" + rx + ("$" if ancre else ""))


class PolitiqueRobots:
    """
    Double vérification :
      1) urllib.robotparser.can_fetch (exigé par le cahier des charges) ;
      2) un contrôle RFC 9309 maison (jokers * et $, règle la plus longue gagnante),
         car robotparser ignore les jokers comme « Disallow: /*? ».
    Une URL n'est autorisée que si LES DEUX disent oui, et si elle n'a aucun paramètre.
    """

    def __init__(self, texte, user_agent):
        self.texte = texte
        self.ua = user_agent
        self.token = user_agent.split("/")[0].lower()  # « python-requests »
        self.rp = robotparser.RobotFileParser()
        self.rp.parse(texte.splitlines())
        self.groupes, self.sitemaps = self._parser_groupes(texte)
        self.groupes_appliques = ([g for g in self.groupes if self.token in g["agents"]]
                                  or [g for g in self.groupes if "*" in g["agents"]])
        self.regles = [r for g in self.groupes_appliques for r in g["regles"]]
        cds = [g["crawl_delay"] for g in self.groupes_appliques if g["crawl_delay"]]
        try:
            self.crawl_delay = max(float(c) for c in cds) if cds else None
        except ValueError:
            self.crawl_delay = None

    @staticmethod
    def _parser_groupes(texte):
        groupes, sitemaps = [], []
        courant, dernier_etait_agent = None, False
        for brut in texte.splitlines():
            ligne = brut.split("#", 1)[0].strip()
            if ":" not in ligne:
                continue
            cle, val = ligne.split(":", 1)
            cle, val = cle.strip().lower(), val.strip()
            if cle == "user-agent":
                if courant is None or not dernier_etait_agent:
                    courant = {"agents": [], "regles": [], "crawl_delay": None, "lignes": []}
                    groupes.append(courant)
                courant["agents"].append(val.lower())
                courant["lignes"].append(brut.strip())
                dernier_etait_agent = True
                continue
            dernier_etait_agent = False
            if cle == "sitemap":
                sitemaps.append(val)
            elif courant is not None and cle in ("allow", "disallow"):
                courant["regles"].append((cle, val))
                courant["lignes"].append(brut.strip())
            elif courant is not None and cle == "crawl-delay":
                courant["crawl_delay"] = val
                courant["lignes"].append(brut.strip())
        return groupes, sitemaps

    def _rfc_autorise(self, chemin):
        meilleure_longueur, autorise = -1, True
        for type_, motif in self.regles:
            if motif == "":  # « Disallow: » vide = rien d'interdit
                continue
            if _pattern_vers_regex(motif).match(chemin):
                lg = len(motif)
                if lg > meilleure_longueur or (lg == meilleure_longueur and type_ == "allow"):
                    meilleure_longueur, autorise = lg, (type_ == "allow")
        return autorise

    def autorise(self, url):
        p = urlsplit(url)
        if p.netloc != NETLOC:
            return False, "hors domaine"
        if p.query or p.fragment:
            return False, "URL avec paramètres : refusée par nos propres règles"
        a = self.rp.can_fetch(self.ua, url)
        b = self._rfc_autorise(p.path or "/")
        return (a and b), f"can_fetch={a}, RFC9309={b}"

    def afficher(self):
        print(f"User-Agent utilisé : {self.ua}  (jeton : {self.token})")
        print(f"Nombre total de groupes User-agent dans robots.txt : {len(self.groupes)}")
        if not self.groupes_appliques:
            print("Aucun groupe « * » ni « python-requests » : aucune règle ne s'applique.")
        for g in self.groupes_appliques:
            print("-- Groupe qui s'applique à nous --")
            for l in g["lignes"]:
                print("   " + l)
        autres = [a for g in self.groupes if g not in self.groupes_appliques for a in g["agents"]]
        if autres:
            print(f"(Autres robots visés par des groupes spécifiques, non affichés : {', '.join(sorted(set(autres)))})")
        print(f"Crawl-delay applicable : {self.crawl_delay if self.crawl_delay else 'aucun'}")
        for s in self.sitemaps:
            print(f"Sitemap: {s}")


# ---------------------------------------------------------------------------
# Client HTTP poli (une requête à la fois, pauses, disjoncteur, journal)
# ---------------------------------------------------------------------------
class ClientPoli:
    def __init__(self):
        self.s = requests.Session()
        # On GARDE le User-Agent par défaut de requests et on ajoute seulement « From ».
        self.s.headers["From"] = CONTACT_EMAIL
        self.ua = self.s.headers.get("User-Agent", requests.utils.default_user_agent())
        self.dernier = None
        self.crawl_delay = None
        self.n400 = 0
        self.journal = []  # pas d'IP, pas de cookies

    def _pause(self):
        if self.dernier is None:
            return
        lo, hi = PAUSE_MIN, PAUSE_MAX
        if self.crawl_delay and self.crawl_delay > lo:
            lo, hi = self.crawl_delay, self.crawl_delay + 2
        cible = random.uniform(lo, hi)
        ecoule = time.monotonic() - self.dernier
        if ecoule < cible:
            time.sleep(cible - ecoule)

    def _noter(self, utc, loc, url, code, duree, octets, statut):
        self.journal.append({
            "timestamp_utc": utc.isoformat(timespec="seconds"),
            "heure_paris": loc.isoformat(timespec="seconds") if loc else "",
            "url": url,
            "http_code": code if code is not None else "",
            "duree_s": round(duree, 3),
            "octets": octets,
            "statut": statut,
        })

    def _get_une(self, url, detecter=True):
        p = urlsplit(url)
        if p.query or p.fragment:
            raise ValueError(f"URL avec paramètres interdite : {url}")
        self._pause()
        utc, loc = maintenant()
        t0 = time.monotonic()
        try:
            r = self.s.get(url, timeout=TIMEOUT, allow_redirects=False)
        except requests.RequestException as e:
            self.dernier = time.monotonic()
            self._noter(utc, loc, url, None, self.dernier - t0, 0, f"ERREUR_RESEAU:{type(e).__name__}")
            print(f"   !! Erreur réseau sur {url} : {type(e).__name__}")
            return None
        self.dernier = time.monotonic()
        duree, code = self.dernier - t0, r.status_code

        # --- Disjoncteur ---
        if code in (403, 429):
            self._noter(utc, loc, url, code, duree, len(r.content), "BLOCKED")
            raise Disjoncteur(f"HTTP {code} reçu sur {url}")
        if code == 400:
            self.n400 += 1
            if self.n400 >= 2:
                self._noter(utc, loc, url, code, duree, len(r.content), "BLOCKED")
                raise Disjoncteur(f"HTTP 400 répété ({self.n400} fois), dernier sur {url}")
        if detecter:
            texte = r.content.decode("utf-8", errors="ignore")
            m = BLOCK_RX.search(texte)
            if m:
                debut = max(0, m.start() - 100)
                extrait = texte[debut:m.end() + 100].replace("\n", " ")
                self._noter(utc, loc, url, code, duree, len(r.content), "BLOCKED")
                raise Disjoncteur(
                    f"Motif de détection d'automatisation « {m.group(0)} » trouvé sur {url}\n"
                    f"   Contexte : ...{extrait}...")

        self._noter(utc, loc, url, code, duree, len(r.content), "OK" if code == 200 else f"HTTP_{code}")
        return r

    def get(self, url, politique=None, detecter=True, max_redir=3):
        """GET sans redirection automatique : chaque redirection est vérifiée (domaine, paramètres, robots)."""
        courant = url
        for _ in range(max_redir + 1):
            r = self._get_une(courant, detecter=detecter)
            if r is None or r.status_code not in (301, 302, 303, 307, 308):
                return r, courant
            loc = r.headers.get("Location")
            if not loc:
                return r, courant
            cible = urljoin(courant, loc)
            p = urlsplit(cible)
            if p.netloc != NETLOC:
                print(f"   !! Redirection vers un autre domaine ({p.netloc}) : non suivie.")
                return r, courant
            if p.query:
                print(f"   !! Redirection vers une URL avec paramètres : non suivie ({cible}).")
                return r, courant
            cible = url_propre(cible)
            if politique is not None:
                ok, pourquoi = politique.autorise(cible)
                if not ok:
                    print(f"   !! Redirection vers {cible} interdite par robots.txt ({pourquoi}) : non suivie.")
                    return r, courant
            print(f"   -> redirection {r.status_code} vers {cible}")
            courant = cible
        print("   !! Trop de redirections.")
        return None, courant

    def sauver_journal(self):
        chemin = RAW_DIR / "requetes_log.csv"
        if not self.journal:
            return
        with open(chemin, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(self.journal[0].keys()))
            w.writeheader()
            w.writerows(self.journal)
        print(f"Journal des requêtes : {chemin}")


# ---------------------------------------------------------------------------
# Analyse (heuristique, SANS sélecteurs : on ne connaît pas encore le HTML)
# ---------------------------------------------------------------------------
def extraire_liens(soup, page_url):
    regions, stations, avec_param = set(), set(), []
    for a in soup.find_all("a", href=True):
        absolu = urljoin(page_url, a["href"])
        p = urlsplit(absolu)
        if p.netloc != NETLOC:
            continue
        if p.query:
            avec_param.append(a["href"])
        propre = url_propre(absolu)
        if RX_REGION.match(p.path):
            regions.add(propre)
        elif RX_STATION.match(p.path):
            stations.add(propre)
    return regions, stations, avec_param


def analyser_next_data(soup, nom_base):
    """Beaucoup de sites récents embarquent leurs données en JSON (__NEXT_DATA__). On regarde."""
    tag = soup.find("script", id="__NEXT_DATA__")
    if not tag or not tag.string:
        print("   __NEXT_DATA__ (JSON embarqué) : absent")
        return False
    brut = tag.string
    print(f"   __NEXT_DATA__ (JSON embarqué) : PRÉSENT, {len(brut):,} caractères")
    try:
        data = json.loads(brut)
        (RAW_DIR / f"{nom_base}__next_data.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        pp = data.get("props", {}).get("pageProps", {})
        if isinstance(pp, dict):
            print(f"   Clés de props.pageProps : {list(pp.keys())[:25]}")
        cles = sorted(set(re.findall(r'"(\w*(?:open|Open|status|Status|date|Date|lift|Lift|run|Run|depth|Depth)\w*)"\s*:', brut)))
        print(f"   Clés JSON intéressantes (open/status/date/lift/run/depth) : {cles[:40]}")
        print(f"   -> sauvegardé dans raw_test/{nom_base}__next_data.json")
    except json.JSONDecodeError:
        print("   (JSON illisible)")
    return True


def analyser_page(contenu, page_url, nom_base, est_station=False):
    soup = BeautifulSoup(contenu, "html.parser")
    html_total = contenu.decode("utf-8", errors="ignore")
    visible = soup.get_text(" ", strip=True)

    def compte(rx, txt):
        return len(re.findall(rx, txt))

    res = {
        "ouverte_vis": compte(r"\bOuverte\b", visible),
        "fermee_vis": compte(r"\bFermée\b", visible),
        "fermee_temp_vis": compte(r"Fermée temporairement", visible),
        "fermee_def_vis": compte(r"Fermée définitivement", visible),
        "non_comm_vis": compte(r"Bulletin neige non communiqué", visible),
        "ouverte_html": compte(r"\bOuverte\b", html_total),
        "fermee_html": compte(r"\bFermée\b", html_total),
        "non_comm_html": compte(r"Bulletin neige non communiqué", html_total),
        "ratios_vis": len(RX_RATIO.findall(visible)),
        "dates_vis": len(RX_DATE_TXT.findall(visible)) + len(RX_DATE_NUM.findall(visible)),
        "prevue_vis": compte(r"(?i)prévue|ouverture prévue|date d'ouverture", visible),
        "pagination": bool(RX_PAGINATION.search(visible)),
    }
    regions, stations, avec_param = extraire_liens(soup, page_url)
    res["regions"], res["stations"] = regions, stations

    print(f"   Titre de la page : {soup.title.get_text(strip=True) if soup.title else '(aucun)'}")
    print(f"   Texte visible : {len(visible):,} caractères")
    print(f"   « Ouverte »                     : {res['ouverte_vis']:4d} (texte visible) | {res['ouverte_html']:4d} (HTML complet)")
    print(f"   « Fermée »                      : {res['fermee_vis']:4d} (texte visible) | {res['fermee_html']:4d} (HTML complet)")
    print(f"      dont « temporairement »      : {res['fermee_temp_vis']:4d} ; « définitivement » : {res['fermee_def_vis']}")
    print(f"   « Bulletin neige non communiqué »: {res['non_comm_vis']:4d} (texte visible) | {res['non_comm_html']:4d} (HTML complet)")
    print(f"   Motifs x/y (pistes/remontées)   : {res['ratios_vis']}  exemples : {RX_RATIO.findall(visible)[:6]}")
    print(f"   Dates repérées                  : {res['dates_vis']}  exemples : {(RX_DATE_TXT.findall(visible) + RX_DATE_NUM.findall(visible))[:5]}")
    print(f"   Mots « prévue / date d'ouverture » : {res['prevue_vis']}")
    print(f"   Bouton/texte de pagination (« afficher la suite »...) : {'OUI' if res['pagination'] else 'non trouvé'}")
    if not est_station:
        print(f"   Stations détectées (liens /<région>/<station>/bulletin-neige, estimation) : {len(stations)}")
        for u in sorted(stations)[:5]:
            print(f"      ex. {u}")
        print(f"   Liens région/pays (/<x>/bulletin-neige) sur cette page : {len(regions)}")
    else:
        n_alt = compte(r"\b\d{3,4}\s?m\b", visible)
        n_maj = compte(r"(?i)mis[e]? à jour", visible)
        print(f"   Altitudes (motifs « 1234 m ») : {n_alt}")
        print(f"   « mise à jour » : {n_maj}")
    if avec_param:
        print(f"   Liens AVEC paramètres sur la page : {len(avec_param)} (jamais suivis). Ex. : {avec_param[:3]}")
    analyser_next_data(soup, nom_base)
    nb_jsonld = len(soup.find_all("script", type="application/ld+json"))
    print(f"   Blocs JSON-LD : {nb_jsonld}")
    return res


# ---------------------------------------------------------------------------
# Programme principal
# ---------------------------------------------------------------------------
def lire_arguments(argv):
    chemins, station = [], None
    i = 0
    while i < len(argv):
        if argv[i] == "--station" and i + 1 < len(argv):
            station = argv[i + 1]
            i += 2
            continue
        chemins.append(argv[i])
        i += 1
    # Normalisation : on n'accepte que des chemins sans paramètres
    propres = []
    for c in chemins:
        if "?" in c or "#" in c:
            print(f"Chemin ignoré (contient des paramètres) : {c}")
            continue
        c = urlsplit(c).path if c.startswith("http") else c
        propres.append(c if c.startswith("/") else "/" + c)
    if station:
        station = urlsplit(station).path if station.startswith("http") else station
        station = station if station.startswith("/") else "/" + station
    return propres, station


def main():
    RAW_DIR.mkdir(exist_ok=True)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    fichier_console = open(RAW_DIR / "console_output.txt", "w", encoding="utf-8")
    sys.stdout = Tee(sys.__stdout__, fichier_console)

    if "@" not in CONTACT_EMAIL or "exemple" in CONTACT_EMAIL:
        print("ERREUR : renseignez CONTACT_EMAIL en haut du fichier avant de lancer le script.")
        return 2

    chemins_args, station_arg = lire_arguments(sys.argv[1:])
    chemins = list(dict.fromkeys(DEFAULT_LIST_PATHS + chemins_args))[:MAX_LIST_PAGES]
    if len(DEFAULT_LIST_PATHS) + len(chemins_args) > MAX_LIST_PAGES:
        print(f"Attention : seules les {MAX_LIST_PAGES} premières pages seront chargées.")

    utc, loc = maintenant()
    titre("TEST SKIINFO : étape 1")
    print(f"Démarrage : {utc.isoformat(timespec='seconds')} UTC"
          + (f" / {loc.isoformat(timespec='seconds')} Paris" if loc else " (installez tzdata pour l'heure de Paris)"))
    print(f"Version du parseur de test : {PARSER_VERSION} | Python {sys.version.split()[0]} | requests {requests.__version__}")
    print(f"Pause entre requêtes : {PAUSE_MIN}-{PAUSE_MAX} s | timeout {TIMEOUT} s")

    client = ClientPoli()
    print(f"En-têtes envoyés : User-Agent = {client.ua} ; From = {CONTACT_EMAIL}")

    resultats = []
    toutes_regions, urls_chargees = set(), []
    station_res, motifs_bloquants = None, False
    code_retour = 0

    try:
        # ---------------- a) robots.txt ----------------
        titre("a) robots.txt")
        url_robots = BASE_URL + "/robots.txt"
        r, _ = client.get(url_robots, politique=None, detecter=False)
        if r is None:
            print("Impossible de lire robots.txt (erreur réseau). Arrêt par prudence.")
            return 1
        print(f"HTTP {r.status_code} | {len(r.content):,} octets")
        if r.status_code != 200:
            print("robots.txt n'est pas lisible en 200. Par prudence, on ne va pas plus loin :")
            print("envoyez-moi cette sortie, on décidera ensemble.")
            return 1
        (RAW_DIR / "robots.txt").write_bytes(r.content)
        politique = PolitiqueRobots(r.content.decode("utf-8", errors="replace"), client.ua)
        politique.afficher()
        client.crawl_delay = politique.crawl_delay

        print("\nVérification des URLs de test :")
        urls_test = [BASE_URL + "/bulletin-neige.html"] + [BASE_URL + c for c in chemins]
        if station_arg:
            urls_test.append(BASE_URL + station_arg)
        # Quelques chemins « sensibles » pour information uniquement (jamais visités)
        for c in ["/api/", "/widget/", "/france/bulletin-neige?page=2"]:
            urls_test.append(BASE_URL + c)
        for u in urls_test:
            ok, pourquoi = politique.autorise(u)
            print(f"   [{'AUTORISÉ' if ok else 'INTERDIT'}] {u}   ({pourquoi})")

        # ---------------- b) + c) pages de liste ----------------
        for chemin in chemins:
            url = BASE_URL + chemin
            titre(f"b) Page de liste : {url}")
            ok, pourquoi = politique.autorise(url)
            if not ok:
                print(f"   Non chargée : interdite ({pourquoi}).")
                resultats.append({"url": url, "code": None, "autorise": False})
                continue
            r, url_finale = client.get(url, politique=politique)
            if r is None:
                resultats.append({"url": url, "code": None, "autorise": True})
                continue
            print(f"   HTTP {r.status_code} | {len(r.content):,} octets | URL finale : {url_finale}")
            print(f"   Content-Type : {r.headers.get('Content-Type')} | page_hash : {hashlib.sha256(r.content).hexdigest()[:16]}")
            entree = {"url": url, "url_finale": url_finale, "code": r.status_code, "autorise": True}
            if r.status_code == 200:
                nom = nom_fichier(url_finale)
                (RAW_DIR / f"{nom}.html").write_bytes(r.content)
                print(f"   HTML brut sauvegardé : raw_test/{nom}.html")
                entree.update(analyser_page(r.content, url_finale, nom))
                toutes_regions |= entree["regions"]
                urls_chargees.append(url_finale)
            resultats.append(entree)

        # ---------------- e) liens région/pays ----------------
        titre("e) Pages région/pays trouvées dans les liens (non visitées)")
        if not toutes_regions:
            print("   Aucune trouvée avec le motif /<x>/bulletin-neige(.html).")
            print("   Le menu est peut-être chargé en JavaScript : on regardera dans le HTML brut.")
        for u in sorted(toutes_regions):
            ok, _ = politique.autorise(u)
            print(f"   [{'autorisé' if ok else 'INTERDIT'}] {u}")
        (RAW_DIR / "regions_trouvees.txt").write_text("\n".join(sorted(toutes_regions)), encoding="utf-8")
        print(f"   Total : {len(toutes_regions)} (liste dans raw_test/regions_trouvees.txt)")

        # ---------------- d) UNE page de station ----------------
        titre("d) Une seule page de station (pour comparaison)")
        url_station = BASE_URL + station_arg if station_arg else None
        if url_station is None:
            for e in resultats:
                if e.get("stations"):
                    url_station = sorted(e["stations"])[0]
                    break
        if url_station is None:
            print("   Aucune URL de station détectée : relancez avec --station /<region>/<station>/bulletin-neige.html")
        else:
            ok, pourquoi = politique.autorise(url_station)
            print(f"   {url_station}  ({pourquoi})")
            if ok:
                r, url_finale = client.get(url_station, politique=politique)
                if r is not None:
                    print(f"   HTTP {r.status_code} | {len(r.content):,} octets | URL finale : {url_finale}")
                    if r.status_code == 200:
                        nom = nom_fichier(url_finale, prefixe="station__")
                        (RAW_DIR / f"{nom}.html").write_bytes(r.content)
                        print(f"   HTML brut sauvegardé : raw_test/{nom}.html")
                        station_res = analyser_page(r.content, url_finale, nom, est_station=True)
            else:
                print("   Interdite par robots.txt : non chargée.")

    except Disjoncteur as e:
        motifs_bloquants = True
        code_retour = 3
        titre("!!! DISJONCTEUR DÉCLENCHÉ : ARRÊT IMMÉDIAT !!!")
        print(str(e))
        print("Aucune autre requête ne sera envoyée. NE PAS relancer en boucle.")
        print("Envoyez-moi ce message : on décidera s'il s'agit d'un faux positif ou d'un vrai blocage.")
        utc, _ = maintenant()
        (RAW_DIR / "DISJONCTEUR.txt").write_text(
            f"{utc.isoformat(timespec='seconds')} UTC\n{e}\n", encoding="utf-8")
    finally:
        client.sauver_journal()

    # ---------------- Critère de décision ----------------
    titre("CRITÈRE DE DÉCISION (indicatif : à confirmer avec les extraits HTML)")
    listes = [e for e in resultats if e.get("autorise") is not None]
    c1 = bool(listes) and all(e.get("code") == 200 for e in listes)
    c2 = bool(listes) and all(e.get("autorise") for e in listes)
    ok200 = [e for e in listes if e.get("code") == 200]
    c3_ratio = bool(ok200) and all(e.get("ratios_vis", 0) > 0 for e in ok200)
    c3_etat = bool(ok200) and all((e.get("ouverte_vis", 0) + e.get("fermee_vis", 0) + e.get("non_comm_vis", 0)) > 0 for e in ok200)
    c3_date = any(e.get("dates_vis", 0) > 0 for e in ok200)
    c4 = not motifs_bloquants
    for lib, v in [
        ("C1 Toutes les pages de liste renvoient 200", c1),
        ("C2 robots.txt autorise toutes les URLs utilisées", c2),
        ("C3a Motifs x/y présents dans le HTML brut (texte visible)", c3_ratio),
        ("C3b États (Ouverte/Fermée/non communiqué) présents dans le HTML brut", c3_etat),
        ("C3c Dates présentes dans le HTML brut (au moins une page)", c3_date),
        ("C4 Aucune détection d'automatisation", c4),
    ]:
        print(f"   [{'OK ' if v else 'NON'}] {lib}")
    if all([c1, c2, c3_ratio, c3_etat, c3_date, c4]):
        print("\n   => GO provisoire : envoyez-moi les extraits HTML pour écrire le parseur.")
    elif not c4 or not c2:
        print("\n   => STOP : ne pas continuer sans en discuter (blocage ou interdiction robots.txt).")
    else:
        print("\n   => À VÉRIFIER : certaines données semblent absentes du HTML brut "
              "(chargées en JavaScript ?). Regardez aussi les fichiers *__next_data.json.")
    print(f"\nSortie console complète : {RAW_DIR / 'console_output.txt'}")
    return code_retour


if __name__ == "__main__":
    try:
        code = main()
    finally:
        sys.stdout.flush()
        sys.stdout = sys.__stdout__
    sys.exit(code)
