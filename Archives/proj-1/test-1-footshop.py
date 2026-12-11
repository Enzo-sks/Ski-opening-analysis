"""py test-footshop.py sample        -> test_urls.txt (60 URL)
   py test-footshop.py fetch 30      -> products_test.csv, variants_test.csv, raw/"""
import csv, html, json, os, random, re, sys, time, logging
import requests

IDX = "https://sitemaps.footshop.fr/sitemaps/sitemap_7_index.xml"
PAUSE = (4, 7)
logging.basicConfig(filename="footshop_test.log", level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
S = requests.Session()
S.headers.update({"From": "prenom.nom@univ.fr", "Accept-Language": "fr-FR,fr;q=0.9"})

def locs(t): return re.findall(r"<loc>(.*?)</loc>", t)

def get(url, **kw):
    time.sleep(random.uniform(*PAUSE))
    r = S.get(url, timeout=40, **kw)
    logging.info("%s %s %s", r.status_code, url, len(r.content))
    return r

def sample(n_files=3, per_file=20, seed=42):
    random.seed(seed)
    r = get(IDX); print("index", r.status_code); r.raise_for_status()
    files = locs(r.text); print(len(files), "fichiers:", files[:10])
    urls = []
    for f in random.sample(files, min(n_files, len(files))):
        rr = get(f); u = [x for x in locs(rr.text) if x.endswith(".html")]
        print(f, rr.status_code, len(u), "URL .html")
        urls += random.sample(u, min(per_file, len(u)))
    open("test_urls.txt", "w").write("\n".join(urls))

def product_data(page):
    for m in re.finditer(r'<astro-island[^>]*component-export="ProductDetailPage"[^>]*props="([^"]*)"', page):
        return decode(json.loads(html.unescape(m.group(1))))
    return None

def decode(v):
    """Astro encode chaque valeur en [type, valeur] : 0=objet/scalaire, 1=liste."""
    if isinstance(v, list) and len(v) == 2 and v[0] in (0, 1):
        t, x = v
        if t == 1: return [decode(i) for i in x]
        return decode_obj(x) if isinstance(x, dict) else x
    return v

def decode_obj(d): return {k: decode(v) for k, v in d.items()}

def dig(d, *p, default=None):
    for k in p:
        if isinstance(d, dict): d = d.get(k)
        elif isinstance(d, list) and isinstance(k, int) and k < len(d): d = d[k]
        else: return default
        if d is None: return default
    return d

def parse(props):
    p = props["productData"]
    q = dig(p, "availability", "quantity")
    main = dict(product_id=p["id"], code=p.get("code"), title=p.get("title"),
        brand=dig(p, "manufacturer", "name"), category=dig(p, "main_category", "name"),
        price=dig(p, "price", "value"), list_price=dig(p, "price", "value_without_reduction"),
        sale_pct=dig(p, "price", "sale", "percents"), lowest30=dig(p, "price", "last_lowest_price_value"),
        promo_code=dig(p, "doubleDiscounts", "primary", "code"),
        promo_price=dig(p, "doubleDiscounts", "primary", "resultPrice", "amount"),
        stock_total=q, rating=p.get("rating"), n_ratings=p.get("ratingTotal"),
        delivery_home=dig(p, "availability", "delivery", "fastestHomeDeliveryDate"),
        badges=json.dumps([b.get("value") for b in p.get("badges", [])]))
    var = []
    for v in dig(p, "availability", "variants", default=[]):
        size = {s["name"]: s["value"] for s in v.get("sizes", [])}
        var.append(dict(product_id=p["id"], variant_id=v.get("id"), size_eur=size.get("eur"),
            qty_total=dig(v, "quantity", "total"), qty_online=dig(v, "quantity", "online"),
            qty_store=dig(v, "quantity", "inShopStores"),
            home_date=dig(v, "delivery", "homeDeliveryDate")))
    return main, var

def fetch(limit):
    urls = open("test_urls.txt").read().split()[:limit]
    os.makedirs("raw", exist_ok=True)
    pw = vw = None; fails = 0
    with open("products_test.csv", "w", newline="", encoding="utf-8") as pf, \
         open("variants_test.csv", "w", newline="", encoding="utf-8") as vf:
        for u in urls:
            try: r = get(u)
            except requests.RequestException as e:
                logging.warning("%s %s", u, e); fails += 1
                if fails >= 3: print("STOP: 3 echecs"); break
                continue
            if r.status_code != 200:
                print("STOP possible", r.status_code, u); fails += 1
                if fails >= 3: break
                continue
            fails = 0
            props = product_data(r.text)
            if not props: print("PARSE_FAIL", u); continue
            main, var = parse(props)
            if pw is None:
                pw = csv.DictWriter(pf, fieldnames=list(main) + ["url"]); pw.writeheader()
                vw = csv.DictWriter(vf, fieldnames=list(var[0]) if var else ["product_id"]); vw.writeheader()
            pw.writerow({**main, "url": u})
            for v in var: vw.writerow(v)

if __name__ == "__main__":
    sample() if sys.argv[1] == "sample" else fetch(int(sys.argv[2]) if len(sys.argv) > 2 else 30)