# -*- coding: utf-8 -*-
"""
test_sitemap.py : ÉTAPE 1 bis (TEST) : liste des pages région « bulletin-neige » via sitemap.xml.

Réutilise les règles de test_skiinfo.py (robots.txt, User-Agent par défaut + From,
pause 4-6 s, disjoncteur, journal). Au maximum 1 (robots) + 1 (sitemap.xml)
+ MAX_SOUS_SITEMAPS requêtes. Aucune page région n'est visitée ici.

Utilisation (PowerShell) :
    py test_sitemap.py
    py test_sitemap.py https://www.skiinfo.fr/sitemap-xxx.xml   (pour lire un sous-sitemap précis)

Sortie : raw_test/sitemap_console.txt, raw_test/sitemap_regions.txt
"""

import gzip
import re
import sys
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

import test_skiinfo as T  # même configuration (CONTACT_EMAIL, pauses, disjoncteur...)

MAX_SOUS_SITEMAPS = 2
MOTS_PRIORITAIRES = ("region", "bulletin", "skireport", "snow", "report", "resort", "station")


def lire_xml(contenu):
    """Décompresse si besoin (.gz) puis renvoie (type, liste d'URLs)."""
    if contenu[:2] == b"\x1f\x8b":
        contenu = gzip.decompress(contenu)
    racine = ET.fromstring(contenu)
    ns = re.match(r"\{.*\}", racine.tag)
    ns = ns.group(0) if ns else ""
    locs = [e.text.strip() for e in racine.iter(f"{ns}loc") if e.text]
    return racine.tag.replace(ns, ""), locs


def main():
    T.RAW_DIR.mkdir(exist_ok=True)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sortie = open(T.RAW_DIR / "sitemap_console.txt", "w", encoding="utf-8")
    sys.stdout = T.Tee(sys.__stdout__, sortie)

    if "@" not in T.CONTACT_EMAIL or "exemple" in T.CONTACT_EMAIL:
        print("ERREUR : renseignez CONTACT_EMAIL dans test_skiinfo.py.")
        return 2

    client = T.ClientPoli()
    urls_region = set()
    try:
        T.titre("robots.txt")
        r, _ = client.get(T.BASE_URL + "/robots.txt", detecter=False)
        if r is None or r.status_code != 200:
            print("robots.txt illisible : arrêt par prudence.")
            return 1
        pol = T.PolitiqueRobots(r.content.decode("utf-8", errors="replace"), client.ua)
        client.crawl_delay = pol.crawl_delay
        sitemaps = pol.sitemaps or [T.BASE_URL + "/sitemap.xml"]
        print(f"Sitemaps déclarés : {sitemaps}")

        # Sitemap de départ : celui donné en argument, sinon le premier déclaré
        a_lire = [sys.argv[1]] if len(sys.argv) > 1 else sitemaps[:1]
        lus = 0
        while a_lire and lus < 1 + MAX_SOUS_SITEMAPS:
            url = a_lire.pop(0)
            ok, pourquoi = pol.autorise(url)
            T.titre(f"Sitemap : {url}")
            if not ok:
                print(f"   Non lu : {pourquoi}")
                continue
            r, finale = client.get(url, politique=pol)
            lus += 1
            if r is None or r.status_code != 200:
                print(f"   Échec : {getattr(r, 'status_code', 'réseau')}")
                continue
            (T.RAW_DIR / f"sitemap__{T.nom_fichier(finale)}.xml").write_bytes(r.content)
            try:
                type_, locs = lire_xml(r.content)
            except ET.ParseError as e:
                print(f"   XML illisible : {e}")
                continue
            print(f"   HTTP 200 | {len(r.content):,} octets | type : {type_} | {len(locs)} URL(s)")

            if type_ == "sitemapindex":
                print("   Sous-sitemaps :")
                for l in locs:
                    print(f"      {l}")
                # On choisit au plus MAX_SOUS_SITEMAPS sous-sitemaps, par mots-clés
                prio = [l for l in locs if any(m in l.lower() for m in MOTS_PRIORITAIRES)]
                choix = (prio or locs)[:MAX_SOUS_SITEMAPS]
                print(f"   -> lus ensuite (max {MAX_SOUS_SITEMAPS}) : {choix}")
                a_lire.extend(choix)
            else:
                for l in locs:
                    p = urlsplit(l)
                    if p.netloc == T.NETLOC and not p.query and T.RX_REGION.match(p.path):
                        urls_region.add(T.url_propre(l))
                print(f"   Pages région « /<x>/bulletin-neige » trouvées : {len(urls_region)} (cumul)")
                exemples = [l for l in locs if "bulletin-neige" in l][:5]
                print(f"   Exemples d'URLs contenant « bulletin-neige » : {exemples}")

    except T.Disjoncteur as e:
        T.titre("!!! DISJONCTEUR DÉCLENCHÉ : ARRÊT IMMÉDIAT !!!")
        print(str(e))
        (T.RAW_DIR / "DISJONCTEUR.txt").write_text(str(e), encoding="utf-8")
        return 3
    finally:
        # journal séparé pour ne pas écraser celui du test principal
        if client.journal:
            import csv
            with open(T.RAW_DIR / "requetes_log_sitemap.csv", "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=list(client.journal[0].keys()))
                w.writeheader()
                w.writerows(client.journal)

    T.titre(f"Pages région trouvées : {len(urls_region)}")
    for u in sorted(urls_region):
        print(f"   [{'autorisé' if pol.autorise(u)[0] else 'INTERDIT'}] {u}")
    (T.RAW_DIR / "sitemap_regions.txt").write_text("\n".join(sorted(urls_region)), encoding="utf-8")
    print(f"\nListe : {T.RAW_DIR / 'sitemap_regions.txt'}")
    return 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        sys.stdout.flush()
        sys.stdout = sys.__stdout__
    sys.exit(code)
