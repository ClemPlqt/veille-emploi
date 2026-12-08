#!/usr/bin/env python3
"""Collecte d'offres d'emploi pour la veille de Clément.

Sources : API France Travail (officielle), pages de résultats ProfilCulture et HelloWork.
Sorties : docs/offres.json, docs/index.html, docs/feed.xml (publiés par GitHub Pages).
État : data/seen.json (offres déjà vues, date de première détection).
Bibliothèque standard uniquement : aucune installation nécessaire.
"""
import html
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
SEEN_PATH = ROOT / "data" / "seen.json"
DOCS = ROOT / "docs"
NOW = datetime.now(timezone.utc)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
ERRORS = []


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def norm(text):
    """Minuscules sans accents, pour comparer les mots-clés."""
    text = (text or "").replace("œ", "oe").replace("Œ", "Oe").replace("æ", "ae")
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


def http(url, data=None, headers=None, retries=2):
    hdrs = {"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"}
    hdrs.update(headers or {})
    body = urllib.parse.urlencode(data).encode() if isinstance(data, dict) else data
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=body, headers=hdrs)
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read().decode("utf-8", "replace"), dict(r.headers)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            return e.code, e.read().decode("utf-8", "replace"), dict(e.headers or {})
        except Exception as e:  # réseau, timeout
            if attempt < retries:
                time.sleep(2)
                continue
            raise
    return 0, "", {}


# ---------------------------------------------------------------- France Travail
def france_travail():
    cid = (os.environ.get("FT_CLIENT_ID") or "").strip()
    secret = (os.environ.get("FT_CLIENT_SECRET") or "").strip()
    if not cid or not secret:
        ERRORS.append("France Travail : identifiants absents (secrets FT_CLIENT_ID / FT_CLIENT_SECRET)")
        return []
    status, body, _ = http(
        "https://entreprise.francetravail.fr/connexion/oauth2/access_token?realm=%2Fpartenaire",
        data={"grant_type": "client_credentials", "client_id": cid,
              "client_secret": secret, "scope": "api_offresdemploiv2 o2dsoffre"},
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    if status != 200:
        ERRORS.append(f"France Travail : jeton refusé ({status}) {body[:200]}")
        return []
    token = json.loads(body)["access_token"]
    ft = CONFIG["france_travail"]
    since = (NOW - timedelta(days=ft["jours"])).strftime("%Y-%m-%dT%H:%M:%SZ")
    until = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
    offers = {}
    for kw in ft["mots_cles"]:
        for start in range(0, 1000, 150):
            params = {"motsCles": kw, "departement": ",".join(ft["departements"]),
                      "minCreationDate": since, "maxCreationDate": until,
                      "range": f"{start}-{start + 149}"}
            url = ("https://api.francetravail.io/partenaire/offresdemploi/v2/offres/search?"
                   + urllib.parse.urlencode(params))
            status, body, hdrs = http(url, headers={"Authorization": f"Bearer {token}",
                                                    "Accept": "application/json"})
            time.sleep(0.15)  # limite de débit de l'API
            if status == 204:
                break
            if status not in (200, 206):
                ERRORS.append(f"France Travail « {kw} » : HTTP {status} {body[:150]}")
                break
            results = json.loads(body).get("resultats", [])
            for o in results:
                offers[o["id"]] = ft_to_offer(o)
            total = re.search(r"/(\d+)", hdrs.get("Content-Range", "") or "")
            if len(results) < 150 or (total and start + 150 >= int(total.group(1))):
                break
    log(f"France Travail : {len(offers)} offres")
    return list(offers.values())


def ft_to_offer(o):
    lieu = (o.get("lieuTravail") or {}).get("libelle", "")
    sal = (o.get("salaire") or {})
    url = ((o.get("origineOffre") or {}).get("urlOrigine")
           or f"https://candidat.francetravail.fr/offres/recherche/detail/{o['id']}")
    return {
        "id": "ft-" + o["id"],
        "source": "France Travail",
        "titre": o.get("intitule", ""),
        "employeur": (o.get("entreprise") or {}).get("nom", "") or "",
        "lieu": lieu,
        "contrat": o.get("typeContratLibelle") or o.get("typeContrat", ""),
        "salaire": sal.get("libelle") or sal.get("commentaire") or "",
        "heures": o.get("dureeTravailLibelleConverti") or o.get("dureeTravailLibelle") or "",
        "publiee": (o.get("dateCreation") or "")[:10],
        "url": url,
        "texte": (o.get("description") or "")[:3000],
        "permis": ", ".join(p.get("libelle", "") for p in o.get("permis") or []),
    }


# ---------------------------------------------------------------- pages HTML
A_RE = re.compile(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S | re.I)
TAG_RE = re.compile(r"<[^>]+>")


def html_listing(name, urls, href_pattern, base):
    pat = re.compile(href_pattern)
    offers = {}
    for url in urls:
        try:
            status, body, _ = http(url, headers={"Accept": "text/html"})
        except Exception as e:
            ERRORS.append(f"{name} : {url} injoignable ({e})")
            continue
        if status != 200:
            ERRORS.append(f"{name} : {url} HTTP {status}")
            continue
        found = 0
        for href, inner in A_RE.findall(body):
            m = pat.search(href)
            if not m:
                continue
            title = html.unescape(TAG_RE.sub(" ", inner))
            title = re.sub(r"\s+", " ", title).strip()
            full = urllib.parse.urljoin(base, href.split("?")[0])
            oid = f"{name.lower()}-{m.group(1)}"
            if len(title) < 4:  # lien image ou icône : garder le titre déjà trouvé
                offers.setdefault(oid, {"titre": "", "url": full})
                continue
            prev = offers.get(oid)
            if not prev or len(title) > len(prev["titre"]):
                offers[oid] = {"titre": title[:300], "url": full}
            found += 1
        if found == 0:
            ERRORS.append(f"{name} : aucune offre reconnue sur {url} (structure de page changée ?)")
        time.sleep(1.5)
    out = []
    for oid, v in offers.items():
        if not v["titre"]:
            continue
        out.append({"id": oid, "source": name, "titre": v["titre"], "employeur": "", "lieu": "",
                    "contrat": "", "salaire": "", "heures": "", "publiee": "", "url": v["url"],
                    "texte": "", "permis": ""})
    log(f"{name} : {len(out)} offres")
    return out


def html_sources():
    out = []
    for src in CONFIG["pages_html"]:
        out += html_listing(src["nom"], src["urls"], src["motif_lien"], src["base"])
    return out


# ---------------------------------------------------------------- tri et score
def annual_salary(text):
    t = norm(text).replace(" ", "").replace(" ", "")
    nums = [float(n.replace(",", ".")) for n in re.findall(r"\d+(?:[.,]\d+)?", t)]
    nums = [n for n in nums if n >= 9]  # écarte « 12 mois », « 13 mois »
    if not nums:
        return None
    hi = max(n for n in nums if n not in (12, 13)) if any(n not in (12, 13) for n in nums) else None
    if hi is None:
        return None
    if "mensuel" in t or hi < 8000:
        months = 13 if "13mois" in t else 12
        return hi * months if hi > 500 else None
    if "horaire" in t or hi < 100:
        return hi * 151.67 * 12
    return hi


def score(o):
    s = CONFIG["score"]
    title = norm(o["titre"])
    body = norm(o["texte"])
    whole = f"{title} {norm(o['employeur'])} {body}"
    for bad in s["exclure_titre"]:
        if norm(bad) in title:
            return None, f"exclu : « {bad} »"
    pts, why = 0, []
    for kw, w in s["titre"].items():
        if norm(kw) in title:
            pts += w
            why.append(kw)
    for kw, w in s["texte"].items():
        if norm(kw) in whole:
            pts += w
            why.append(kw)
    if pts < s["seuil"]:
        return None, "hors cible"
    lieu = norm(o["lieu"])
    for dep, w in s["departements"].items():
        if lieu.startswith(dep) or f"({dep})" in lieu or f" {dep} " in f" {lieu} ":
            pts += w
            break
    sal = annual_salary(o["salaire"])
    if sal is not None:
        if sal < s["salaire_plancher"]:
            return None, f"salaire {int(sal)} €"
        if sal >= s["salaire_cible"]:
            pts += 2
    if o["permis"] or "permis b" in body:
        o["alerte_permis"] = True
    o["salaire_annuel_est"] = int(sal) if sal else None
    o["motifs"] = why[:6]
    return pts, ""


# ---------------------------------------------------------------- sorties
def write_outputs(current, seen):
    DOCS.mkdir(exist_ok=True)
    keep_days = CONFIG["affichage_jours"]
    cutoff = (NOW - timedelta(days=keep_days)).isoformat()
    rows = [o for o in current if o["premiere_detection"] >= cutoff]
    rows.sort(key=lambda o: (o["premiere_detection"][:13], o["score"]), reverse=True)
    payload = {"genere_le": NOW.isoformat(timespec="seconds"), "nb_offres": len(rows),
               "erreurs": ERRORS, "offres": rows}
    prev_file = DOCS / "offres.json"
    if prev_file.exists():
        try:
            old = json.loads(prev_file.read_text(encoding="utf-8"))
            if old.get("offres") == json.loads(json.dumps(rows)) and old.get("erreurs") == ERRORS:
                log("Aucun changement : fichiers publiés inchangés")
                return
        except Exception:
            pass
    (DOCS / "offres.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    def esc(x):
        return html.escape(str(x or ""))
    trs = "\n".join(
        f"<tr><td>{esc(o['premiere_detection'][:16].replace('T', ' '))}</td>"
        f"<td>{o['score']}</td><td><a href=\"{esc(o['url'])}\">{esc(o['titre'])}</a></td>"
        f"<td>{esc(o['employeur'])}</td><td>{esc(o['lieu'])}</td><td>{esc(o['contrat'])}</td>"
        f"<td>{esc(o['salaire'])}</td><td>{'⚠︎ permis' if o.get('alerte_permis') else ''}</td>"
        f"<td>{esc(o['source'])}</td></tr>" for o in rows)
    errs = "".join(f"<li>{esc(e)}</li>" for e in ERRORS) or "<li>Aucune</li>"
    (DOCS / "index.html").write_text(f"""<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Veille emploi</title>
<style>body{{font:14px system-ui,sans-serif;margin:16px;color:#1d1d1f;background:#fff}}
table{{border-collapse:collapse;width:100%}}th,td{{border-bottom:1px solid #ddd;padding:6px;text-align:left;vertical-align:top}}
th{{background:#f3f3f3;position:sticky;top:0}}a{{color:#1f4e8c}}.meta{{color:#666}}</style></head><body>
<h1>Veille emploi</h1><p class="meta">Mis à jour le {NOW.astimezone().strftime('%d/%m/%Y %H:%M')} UTC · {len(rows)} offres détectées sur {keep_days} jours · <a href="feed.xml">flux RSS</a> · <a href="offres.json">JSON</a></p>
<div style="overflow-x:auto"><table><thead><tr><th>Détectée</th><th>Score</th><th>Poste</th><th>Employeur</th><th>Lieu</th><th>Contrat</th><th>Salaire</th><th></th><th>Source</th></tr></thead>
<tbody>{trs}</tbody></table></div><h2>Erreurs de collecte</h2><ul>{errs}</ul></body></html>""", encoding="utf-8")

    items = "\n".join(
        f"<item><title>{esc(o['titre'])} — {esc(o['employeur'] or o['source'])}</title>"
        f"<link>{esc(o['url'])}</link><guid isPermaLink=\"false\">{esc(o['id'])}</guid>"
        f"<pubDate>{datetime.fromisoformat(o['premiere_detection']).strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate>"
        f"<description>{esc(' · '.join(x for x in [o['lieu'], o['contrat'], o['salaire']] if x))}</description></item>"
        for o in rows[:200])
    (DOCS / "feed.xml").write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Veille emploi</title><link>https://github.com/</link>
<description>Offres filtrées pour la veille</description>{items}</channel></rss>""", encoding="utf-8")


def notify(new_offers, first_run):
    """Notification téléphone via ntfy (secret NTFY_TOPIC). Rien n'est envoyé sans le secret."""
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return
    cfg = CONFIG.get("ntfy", {})
    page = cfg.get("page", "")

    def send(title, message, click="", prio=3, tags=None):
        body = json.dumps({"topic": topic, "title": title[:250], "message": message[:1000],
                           "click": click, "priority": prio, "tags": tags or []}).encode()
        try:
            st, txt, _ = http("https://ntfy.sh/", data=body, headers={"Content-Type": "application/json"})
            if st != 200:
                ERRORS.append(f"ntfy : HTTP {st} {txt[:100]}")
        except Exception as e:
            ERRORS.append(f"ntfy : {e}")

    if first_run:
        send("Veille emploi opérationnelle", f"Première collecte : {len(new_offers)} offres en mémoire. "
             "Les prochaines notifications ne signaleront que les nouveautés.", page, 2, ["white_check_mark"])
        return
    hot = sorted((o for o in new_offers if o["score"] >= cfg.get("seuil", 7)),
                 key=lambda o: o["score"], reverse=True)
    for o in hot[: cfg.get("max_par_collecte", 5)]:
        details = " · ".join(x for x in [o["employeur"], o["lieu"], o["contrat"], o.get("heures", ""),
                                          o["salaire"]] if x)
        if o.get("alerte_permis"):
            details += " · permis demandé"
        send(o["titre"], details or o["source"], o["url"], 4 if o["score"] >= cfg.get("seuil_fort", 12) else 3,
             ["briefcase"])
    if len(hot) > cfg.get("max_par_collecte", 5):
        send(f"+{len(hot) - cfg.get('max_par_collecte', 5)} autres offres", "Voir la page de veille.", page, 3, ["briefcase"])


def main():
    seen = json.loads(SEEN_PATH.read_text(encoding="utf-8")) if SEEN_PATH.exists() else {}
    first_run = not seen
    raw, new_offers = [], []
    for fn in (france_travail, html_sources):
        try:
            raw += fn()
        except Exception as e:
            ERRORS.append(f"{fn.__name__} : {type(e).__name__} {e}")
    current, new = [], 0
    for o in raw:
        pts, _ = score(o)
        if pts is None:
            continue
        o["score"] = pts
        first = seen.get(o["id"], {}).get("premiere_detection")
        if not first:
            first = NOW.isoformat(timespec="seconds")
            new += 1
            new_offers.append(o)
        o["premiere_detection"] = first
        seen[o["id"]] = {"premiere_detection": first, "titre": o["titre"]}
        current.append(o)
    # garder aussi les offres vues récemment mais absentes de cette collecte
    ids = {o["id"] for o in current}
    prev = DOCS / "offres.json"
    if prev.exists():
        try:
            for o in json.loads(prev.read_text(encoding="utf-8")).get("offres", []):
                if o["id"] not in ids:
                    current.append(o)
        except Exception:
            pass
    # purge de l'état au-delà de 120 jours
    limit = (NOW - timedelta(days=120)).isoformat()
    seen = {k: v for k, v in seen.items() if v["premiere_detection"] >= limit}
    SEEN_PATH.parent.mkdir(exist_ok=True)
    SEEN_PATH.write_text(json.dumps(seen, ensure_ascii=False, indent=0), encoding="utf-8")
    notify(new_offers, first_run)
    write_outputs(current, seen)
    log(f"Retenues : {len(current)} · nouvelles : {new} · erreurs : {len(ERRORS)}")
    for e in ERRORS:
        log("  - " + e)


if __name__ == "__main__":
    main()
