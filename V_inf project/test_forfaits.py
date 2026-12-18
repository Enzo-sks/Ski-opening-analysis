"""Étape 1 de l'extension « prix des forfaits » : TEST seulement.

- lit robots.txt et vérifie que les pages /<region>/<station>/forfaits-de-ski sont autorisées ;
- télécharge 3 pages forfait (FR, CH, AT), une requête à la fois, pause 4-6 s, en-tête From ;
- sauvegarde le HTML brut et le flux Next.js (flight) dans raw_test/ ;
- prend le verrou de collect.py : ne tourne jamais en même temps qu'un passage.

Aucune écriture dans panel.sqlite.
"""
import sys

import skiinfo_common as C

STATIONS = [
    ("FR", "alpes-du-nord/chamonix"),
    ("CH", "les-grisons/engadin-st-moritz"),
    ("AT", "tyrol/kitzbuehel"),
]
OUT = C.BASE_DIR / "raw_test"


def main():
    log = C.configurer_logs("test_forfaits")
    if C.STOP_FILE.exists():
        log.error("Disjoncteur actif (STOP_DISJONCTEUR.txt) : rien n'est lancé.")
        return 4
    OUT.mkdir(exist_ok=True)
    with C.Verrou():
        client = C.ClientPoli(log)
        pol = C.charger_robots(client)
        urls = [(p, f"{C.BASE_URL}/{slug}/forfaits-de-ski") for p, slug in STATIONS]
        for _, u in urls:
            ok, raison = pol.autorise(u)
            log.info(f"robots.txt : {u} -> {'AUTORISÉ' if ok else 'INTERDIT'} ({raison})")
            if not ok:
                log.error("Une page forfait est interdite par robots.txt : arrêt.")
                return 1
        try:
            for pays, u in urls:
                r, finale = client.get(u, pol)
                if r is None:
                    log.error(f"{pays} {u} : erreur réseau")
                    continue
                nom = "forfait__" + "__".join(C.urlsplit(finale).path.strip("/").split("/")[:2])
                (OUT / f"{nom}.html").write_bytes(r.content)
                flight = C.extraire_flight(r.content.decode("utf-8", errors="replace"))
                (OUT / f"flight_{nom}.txt").write_text(flight, encoding="utf-8")
                log.info(f"{pays} {finale} : HTTP {r.status_code}, {len(r.content)} octets, flight {len(flight)} car.")
        except C.Disjoncteur as e:
            C.STOP_FILE.write_text(f"{C.iso(C.maintenant()[0])} {e}\n", encoding="utf-8")
            log.error(f"DISJONCTEUR : {e}")
            return 5
    return 0


if __name__ == "__main__":
    sys.exit(main())
