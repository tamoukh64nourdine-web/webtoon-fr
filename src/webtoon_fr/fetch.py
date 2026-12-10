"""1. Récupération des images d'un chapitre.

Sources : un ou plusieurs liens (un par ligne pour un chapitre réparti sur plusieurs pages), une page
enregistrée depuis le navigateur, ou des images importées.

La récupération par lien franchit les protections courantes :
- empreinte TLS de navigateur (curl_cffi), donc plus de 403 sur simple analyse de la signature ;
- si un challenge subsiste : navigateur réel, invisible puis visible, puis FlareSolverr si configuré ;
- les cookies obtenus sont réutilisés pour les images, avec le Referer de la page.

Extraction : adaptateurs par thème (Madara, MangaStream, MangaReader) puis générique ; attributs de
chargement différé, srcset, <picture>, <noscript>, fonds CSS, adresses dans les données JSON, shadow DOM,
et capture des lecteurs qui dessinent dans un <canvas>.

Ce qui reste : filtrage par largeur dominante, respect de Retry-After, reprise sans retélécharger,
arrêt avec la liste exacte des manquantes, rapport.json détaillé.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import shutil
import tempfile
import time
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

from bs4 import BeautifulSoup
from PIL import Image

from . import sites
from .config import config
from .reseau import Client

EXCLURE = re.compile(r"logo|avatar|banner|banniere|icon|favicon|sprite|emoji|badge|placeholder|loading|spinner|"
                     r"/ads?/|[_-]ads?[_./-]|advert|pixel|tracking|thumb(nail)?s?/", re.I)
EXT_IMAGE = re.compile(r"\.(jpe?g|png|webp|avif|gif|bmp)(\?|#|$)", re.I)
URL_TEXTE = re.compile(r"https?:(?:\\?/){2}[^\s\"'<>()]+?\.(?:jpe?g|png|webp|avif)(?:\?[^\s\"'<>()\\]*)?", re.I)
URL_CSS = re.compile(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)")
ATTRS_PRIORITAIRES = ["data-src", "data-lazy-src", "data-original", "data-url", "data-lazy", "data-echo",
                      "data-original-src", "data-hi-res", "data-full", "data-image", "data-img", "data-cfsrc",
                      "data-pagespeed-lazy-src"]
MARQUES_CONNEXION = ["/login", "/signin", "/sign-in", "/connexion", "/account/login", "/auth"]

ACCEPT_IMAGE = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"
ACCEPT_PAGE = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"


class ErreurRecuperation(Exception):
    def __init__(self, message: str, cause: str = "autre", rapport: dict | None = None):
        super().__init__(message)
        self.cause = cause
        self.rapport = rapport


MESSAGES = {
    "protection": ("Le site résiste même au navigateur intégré. Réessaie dans quelques minutes (les challenges "
                   "sont parfois aléatoires), ou enregistre la page depuis ton navigateur (Ctrl+S, « Page web "
                   "complète ») et importe-la avec « Page enregistrée »."),
    "connexion": ("La page demande une connexion. Connecte-toi dans ton navigateur, fais défiler le chapitre "
                  "jusqu'en bas, enregistre la page (Ctrl+S, « Page web complète ») et importe-la. "
                  "Un profil de navigateur persistant est conservé dans `.navigateur/` : y rester connecté aide aussi."),
    "canvas": ("Les pages sont dessinées dans un canvas et la capture a échoué. Importe tes fichiers d'origine "
               "avec « Images », ou enregistre la page depuis ton navigateur."),
    "navigateur": ("Le site charge ses images en JavaScript et aucun navigateur n'est disponible. "
                   "Installe Playwright (pip install playwright puis playwright install chromium), "
                   "ou installe Google Chrome ou Microsoft Edge, puis relance."),
}


@dataclass
class Candidat:
    url: str
    ordre: int
    origine: str
    page: int = 1
    contenu: bytes | None = None
    erreur: str | None = None
    infos: dict = field(default_factory=dict)


def _ressemble_image(v: str) -> bool:
    v = v.strip()
    if not v or v.startswith(("data:", "javascript:", "#")):
        return False
    return bool(EXT_IMAGE.search(v)) or "/image" in v.lower() or "img" in v.lower()


def _srcset_max(v: str) -> str | None:
    meilleur = None
    for part in v.split(","):
        bits = part.strip().split()
        if not bits:
            continue
        poids = 1.0
        if len(bits) > 1:
            m = re.match(r"([\d.]+)([wx])", bits[1])
            if m:
                poids = float(m.group(1)) * (1 if m.group(2) == "w" else 1000)
        if meilleur is None or poids > meilleur[0]:
            meilleur = (poids, bits[0])
    return meilleur[1] if meilleur else None


def _url_img(tag) -> str | None:
    for a in ATTRS_PRIORITAIRES:
        v = tag.get(a)
        if isinstance(v, str) and _ressemble_image(v):
            return v.strip()
    for a in ("data-srcset", "data-lazy-srcset", "srcset"):
        v = tag.get(a)
        if isinstance(v, str) and v.strip():
            u = _srcset_max(v)
            if u and not u.startswith("data:"):
                return u
    for a, v in tag.attrs.items():
        if a.startswith("data-") and isinstance(v, str) and EXT_IMAGE.search(v) and not v.startswith("data:"):
            return v.strip()
    v = tag.get("src")
    if isinstance(v, str) and not v.startswith("data:") and v.strip():
        return v.strip()
    return None


def _petite_declaree(tag) -> bool:
    for a in ("width", "height"):
        v = tag.get(a)
        if isinstance(v, str) and v.isdigit() and int(v) < 150:
            return True
    return False


def extraire_candidats(html: str, base: str, page: int = 1, theme: str = "") -> list[Candidat]:
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["header", "footer", "nav"]):
        t.decompose()
    selecteurs = sites.selecteurs_images(theme)
    zones = []
    for sel in selecteurs:
        zones = soup.select(sel)
        if zones:
            break
    vus, res = set(), []

    def ajouter(u: str | None, origine: str):
        if not u:
            return
        u = urljoin(base, u.strip())
        if u in vus or EXCLURE.search(u) or re.search(r"\.svg(\?|$)", u, re.I):
            return
        vus.add(u)
        res.append(Candidat(u, len(res), origine, page))

    racines = zones or [soup]
    for racine in racines:
        for el in racine.find_all(True):
            if el.name == "img":
                if not _petite_declaree(el):
                    ajouter(_url_img(el), "html")
            elif el.name == "source" and el.parent is not None and el.parent.name == "picture":
                v = el.get("data-srcset") or el.get("srcset")
                if isinstance(v, str):
                    ajouter(_srcset_max(v), "html")
            elif el.name == "noscript":
                interne = BeautifulSoup(el.decode_contents(), "html.parser")
                for img in interne.find_all("img"):
                    ajouter(_url_img(img), "noscript")
            style = el.get("style") if el.name != "img" else None
            if isinstance(style, str) and "url(" in style:
                for u in URL_CSS.findall(style):
                    if _ressemble_image(u):
                        ajouter(u, "fond")
    return res


def extraire_urls_scripts(html: str, base: str, page: int = 1) -> list[Candidat]:
    soup = BeautifulSoup(html, "html.parser")
    res, vus = [], set()
    for s in soup.find_all("script"):
        texte = s.string or s.get_text() or ""
        texte = re.sub(r"\\+/", "/", texte).replace("\\u002F", "/").replace("\\u002f", "/")
        # tableaux d'images encodés en base64 (une entrée par page)
        for m in re.finditer(r"\"([A-Za-z0-9+/]{60,}={0,2})\"", texte):
            try:
                d = base64.b64decode(m.group(1)).decode("utf8", "ignore")
            except Exception:
                continue
            if EXT_IMAGE.search(d):
                for u in URL_TEXTE.findall(d):
                    if u not in vus and not EXCLURE.search(u):
                        vus.add(u)
                        res.append(Candidat(urljoin(base, u), len(res), "script", page))
        for m in URL_TEXTE.finditer(texte):
            u = m.group(0)
            if u in vus or EXCLURE.search(u):
                continue
            vus.add(u)
            res.append(Candidat(urljoin(base, u), len(res), "script", page))
    return res


def diagnostiquer(statut: int, html: str, url_finale: str) -> str | None:
    bas = html[:60000].lower()
    if statut == 401 or any(m in urlparse(url_finale).path.lower() for m in MARQUES_CONNEXION):
        return "connexion"
    if 'type="password"' in bas and bas.count("<img") < 5:
        return "connexion"
    return None


def _cle_brut(url: str) -> str:
    return hashlib.sha1(url.encode()).hexdigest()[:16]


def _analyser(c: Candidat) -> None:
    try:
        ancienne = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = 1_000_000_000
        try:
            im = Image.open(io.BytesIO(c.contenu))
            im.load()
        finally:
            Image.MAX_IMAGE_PIXELS = ancienne
        c.infos.update(largeur=im.width, hauteur=im.height, format=(im.format or "").lower(),
                       hash=hashlib.sha256(c.contenu).hexdigest())
    except Exception as e:
        c.erreur = f"image illisible ou tronquée ({e.__class__.__name__})"
        c.contenu = None


def filtrer(candidats: list[Candidat]) -> list[dict]:
    cfg = config()["recuperation"]
    lisibles = [c for c in candidats if c.contenu is not None and c.infos.get("largeur")]
    larges = [c.infos["largeur"] for c in lisibles if c.infos["largeur"] >= cfg["largeur_min"] and c.infos["hauteur"] >= 40]
    ref = Counter(round(w / 10) * 10 for w in larges).most_common(1)[0][0] if larges else None
    if ref:
        ref = Counter(w for w in larges if abs(w - ref) <= 10).most_common(1)[0][0]
    vus: dict[str, int] = {}
    decisions = []
    for c in candidats:
        d = {"ordre": c.ordre, "page": c.page, "url": c.url, "origine": c.origine,
             "largeur": c.infos.get("largeur"), "hauteur": c.infos.get("hauteur"), "statut": "gardee", "raison": None}
        if c.contenu is None:
            d["statut"], d["raison"] = "echec", c.erreur or "non téléchargée"
        elif c.infos["largeur"] < cfg["largeur_min"] or c.infos["hauteur"] < 40:
            d["statut"], d["raison"] = "ecartee", f"trop petite ({c.infos['largeur']}×{c.infos['hauteur']} px) : icône ou image de remplacement"
        elif ref and abs(c.infos["largeur"] - ref) / ref > cfg["tolerance_largeur"]:
            d["statut"], d["raison"] = "ecartee", f"largeur {c.infos['largeur']} px au lieu de {ref} px : probablement une publicité ou une vignette"
        elif c.infos["hash"] in vus:
            d["statut"], d["raison"] = "ecartee", f"doublon de l'image {vus[c.infos['hash']] + 1}"
        else:
            vus[c.infos["hash"]] = len(decisions)
        decisions.append(d)
    gardees = [i for i, d in enumerate(decisions) if d["statut"] == "gardee"]
    if gardees:
        for i in range(gardees[0], gardees[-1] + 1):
            if decisions[i]["statut"] == "echec":
                decisions[i]["statut"] = "manquante"
    return decisions


def materialiser(dossier_source: Path, rapport: dict) -> list[Path]:
    brut = dossier_source / "brut"
    for f in dossier_source.iterdir():
        if f.is_file() and re.fullmatch(r"\d{3}\.\w+", f.name):
            f.unlink()
    sortie = []
    for d in rapport["images"]:
        if d["statut"] != "gardee" or not d.get("fichier"):
            continue
        src = brut / d["fichier"]
        ext = src.suffix if src.suffix else ".png"
        dst = dossier_source / f"{len(sortie) + 1:03d}{ext}"
        shutil.copy2(src, dst)
        sortie.append(dst)
    (dossier_source / "rapport.json").write_text(json.dumps(rapport, indent=2, ensure_ascii=False), "utf-8")
    return sortie


def _enregistrer_bruts(candidats: list[Candidat], brut: Path) -> None:
    brut.mkdir(parents=True, exist_ok=True)
    for c in candidats:
        if c.contenu is None:
            continue
        fmt = {"jpeg": ".jpg", "png": ".png", "webp": ".webp", "avif": ".avif", "gif": ".gif", "bmp": ".bmp"}
        nom = _cle_brut(c.url) + fmt.get(c.infos.get("format", ""), ".img")
        if not (brut / nom).exists():
            (brut / nom).write_bytes(c.contenu)
        c.infos["fichier"] = nom


def _depuis_brut(c: Candidat, brut: Path) -> bool:
    if not brut.exists():
        return False
    for f in brut.glob(_cle_brut(c.url) + ".*"):
        c.contenu = f.read_bytes()
        return True
    return False


def _conclure(candidats: list[Candidat], dossier_source: Path, rapport: dict, progres,
              autoriser_manques: bool) -> list[Path]:
    for c in candidats:
        if c.contenu is not None and not c.infos.get("largeur"):
            _analyser(c)
    _enregistrer_bruts(candidats, dossier_source / "brut")
    decisions = filtrer(candidats)
    for d, c in zip(decisions, candidats):
        d["fichier"] = c.infos.get("fichier")
    rapport["images"] = decisions
    n_g = sum(d["statut"] == "gardee" for d in decisions)
    manquantes = [d for d in decisions if d["statut"] == "manquante"]
    hauteur = sum(d["hauteur"] or 0 for d in decisions if d["statut"] == "gardee")
    rapport["resume"] = {"trouvees": len(decisions), "gardees": n_g, "hauteur_px": hauteur,
                         "ecartees": sum(d["statut"] == "ecartee" for d in decisions),
                         "manquantes": len(manquantes),
                         "echecs_hors_chapitre": sum(d["statut"] == "echec" for d in decisions)}
    avert = []
    cfg = config()["recuperation"]
    if n_g < cfg["images_min"] or hauteur < cfg["hauteur_min_bande"]:
        avert.append(f"Récupération probablement incomplète : {n_g} image(s), {hauteur} px de bande.")
    if manquantes:
        avert.append(f"{len(manquantes)} image(s) du chapitre n'ont pas pu être téléchargées : "
                     + ", ".join(f"n°{d['ordre'] + 1} ({d['raison']})" for d in manquantes[:6])
                     + ". Relance la récupération : seules celles-ci seront retéléchargées.")
    rapport["avertissements"] = avert
    fichiers = materialiser(dossier_source, rapport)
    if not n_g:
        raise ErreurRecuperation("Aucune image de chapitre trouvée sur la page.", "vide", rapport)
    if manquantes and not autoriser_manques:
        raise ErreurRecuperation(avert[-1], "manquantes", rapport)
    progres(f"{n_g} images gardées ({hauteur} px de bande), {rapport['resume']['ecartees']} écartée(s).")
    return fichiers


def _candidats_navigateur(images: list[dict], page: int) -> list[Candidat]:
    res = []
    for v in images:
        u = v["url"]
        if EXCLURE.search(u) or (0 < v.get("largeur_vue", 0) < 150):
            continue
        c = Candidat(u, len(res), v.get("origine", "navigateur"), page)
        c.contenu = v.get("contenu")
        if c.contenu is None and not u.startswith(("data:", "blob:")):
            c.erreur = "capture manquée"
        res.append(c)
    return res


def recuperer(urls: str | list[str], dossier_source: Path, progres=lambda *a: None,
              autoriser_manques: bool | None = None) -> list[Path]:
    if isinstance(urls, str):
        urls = [u for u in re.split(r"\s+", urls.strip()) if u]
    cfg = config()["recuperation"]
    if autoriser_manques is None:
        autoriser_manques = cfg["autoriser_manques"]
    dossier_source.mkdir(parents=True, exist_ok=True)
    marque = dossier_source / "source.txt"
    deja = [f for f in dossier_source.iterdir() if f.is_file() and re.fullmatch(r"\d{3}\.\w+", f.name)]
    rapport_existant = dossier_source / "rapport.json"
    if deja and marque.exists() and marque.read_text("utf-8").split() == urls and rapport_existant.exists():
        r = json.loads(rapport_existant.read_text("utf-8"))
        if not r.get("resume", {}).get("manquantes"):
            progres("Images déjà récupérées pour ce lien, rien à retélécharger.")
            return sorted(deja)

    debut = time.time()
    rapport = {"liens": urls, "methode": "html", "protection_franchie": False,
               "date": time.strftime("%Y-%m-%d %H:%M:%S"), "pages": []}
    brut = dossier_source / "brut"
    tous: list[Candidat] = []

    with Client(progres) as client:
        for n, url in enumerate(urls, start=1):
            progres(f"Lecture de la page {n}/{len(urls)}…")
            try:
                rep = client.obtenir(url, accept=ACCEPT_PAGE)
            except Exception as e:
                raise ErreurRecuperation(f"Page injoignable : {e}", "reseau") from e
            if rep.franchi:
                rapport["protection_franchie"] = True
            cause = diagnostiquer(rep.statut, rep.texte, rep.url_finale)
            if cause == "connexion":
                raise ErreurRecuperation(MESSAGES["connexion"], cause)
            if rep.statut >= 400 and "<img" not in rep.texte.lower()[:40000]:
                raise ErreurRecuperation(MESSAGES["protection"], "protection", rapport)
            theme = sites.detecter(rep.texte, rep.url_finale)
            cands = extraire_candidats(rep.texte, rep.url_finale, n, theme)
            methode = "html"
            if len(cands) < cfg["images_min"]:
                scripts = extraire_urls_scripts(rep.texte, rep.url_finale, n)
                if len(scripts) >= cfg["images_min"]:
                    cands, methode = scripts, "script"
            if len(cands) < cfg["images_min"]:
                progres("Peu d'images dans le HTML : ouverture dans un navigateur…")
                try:
                    _, url_finale, images = client.parcourir(url, referer=None)
                except Exception as e:
                    raise ErreurRecuperation(MESSAGES["navigateur"], "navigateur") from e
                cands = _candidats_navigateur(images, n)
                methode = "navigateur"
                if not cands:
                    html_nav = ""
                    raise ErreurRecuperation(MESSAGES["canvas"] if "canvas" in url_finale else
                                             MESSAGES["protection"], "canvas")
            rapport["pages"].append({"url": url, "methode": methode, "candidats": len(cands), "theme": theme})
            if methode != "html":
                rapport["methode"] = methode
            if len(cands) > cfg["images_max"]:
                raise ErreurRecuperation(f"{len(cands)} images sur la page : c'est plus qu'un chapitre "
                                         f"(limite {cfg['images_max']}). Vérifie le lien.", "trop")
            a_telecharger = [c for c in cands if c.contenu is None and not _depuis_brut(c, brut)]
            if a_telecharger:
                progres(f"Page {n} : {len(cands)} images trouvées, téléchargement de {len(a_telecharger)}…")
                faites = [0]

                def tache(c: Candidat):
                    c.contenu, c.erreur = client.image(c.url, url, cfg["essais"], cfg["pause_s"])
                    if c.contenu and len(c.contenu) > cfg["taille_max_mo"] * 1024 * 1024:
                        c.contenu, c.erreur = None, "fichier trop lourd"
                    faites[0] += 1
                    progres(f"Téléchargement : {faites[0]}/{len(a_telecharger)}", faites[0] / len(a_telecharger))

                with ThreadPoolExecutor(max_workers=cfg["requetes_paralleles"]) as ex:
                    list(ex.map(tache, a_telecharger))
            tous.extend(cands)

    for i, c in enumerate(tous):
        c.ordre = i
    marque.write_text("\n".join(urls), "utf-8")
    rapport["duree_s"] = round(time.time() - debut, 1)
    return _conclure(tous, dossier_source, rapport, progres, autoriser_manques)


def importer_page_enregistree(fichiers: list[Path], dossier_source: Path, progres=lambda *a: None) -> list[Path]:
    tmp = Path(tempfile.mkdtemp(prefix="webtoon-fr-page-"))
    try:
        for f in fichiers:
            if f.suffix.lower() == ".zip":
                with zipfile.ZipFile(f) as z:
                    for m in z.infolist():
                        cible = (tmp / m.filename).resolve()
                        if not str(cible).startswith(str(tmp.resolve())):
                            continue
                        if m.is_dir():
                            cible.mkdir(parents=True, exist_ok=True)
                        else:
                            cible.parent.mkdir(parents=True, exist_ok=True)
                            cible.write_bytes(z.read(m))
            else:
                rel = Path(*[p for p in Path(f.name).parts if p not in ("..", "/", "\\")])
                (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, tmp / rel)
        pages = sorted(tmp.rglob("*.htm*"), key=lambda p: p.stat().st_size, reverse=True)
        if not pages:
            raise ErreurRecuperation("Aucun fichier .html dans ce que tu as importé. Enregistre la page avec "
                                     "Ctrl+S (« Page web complète ») et importe le .html avec son dossier, ou un .zip des deux.",
                                     "page")
        html_f = pages[0]
        html = html_f.read_text("utf-8", errors="replace")
        base = html_f.parent
        theme = sites.detecter(html, "")
        cands = extraire_candidats(html, "http://page.locale/", 1, theme)
        index = {p.name: p for p in tmp.rglob("*") if p.is_file()}
        res = []
        racine = str(tmp.resolve())
        for c in cands:
            locale = c.url.startswith("http://page.locale/")
            chemin_rel = unquote(urlparse(c.url).path).lstrip("/")
            cible = (base / chemin_rel).resolve() if locale else None
            if cible is None or not cible.is_file() or not str(cible).startswith(racine):
                cible = index.get(Path(chemin_rel).name)
            n = Candidat(chemin_rel if locale else c.url, len(res), "page_enregistree", 1)
            if cible is not None and cible.is_file() and str(cible.resolve()).startswith(racine):
                n.contenu = cible.read_bytes()
            else:
                n.erreur = "image non enregistrée avec la page (fais défiler jusqu'en bas avant d'enregistrer)"
            res.append(n)
        if not res:
            raise ErreurRecuperation("La page enregistrée ne contient aucune image.", "vide")
        dossier_source.mkdir(parents=True, exist_ok=True)
        (dossier_source / "source.txt").write_text(f"page enregistrée : {html_f.name}", "utf-8")
        rapport = {"liens": [], "methode": "page_enregistree", "page": html_f.name, "protection_franchie": False,
                   "date": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "pages": [{"url": html_f.name, "methode": "page_enregistree", "candidats": len(res)}]}
        progres(f"{len(res)} images trouvées dans la page enregistrée.")
        return _conclure(res, dossier_source, rapport, progres, config()["recuperation"]["autoriser_manques"])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def lister_chapitres(url: str, progres=lambda *a: None) -> list[str]:
    """Liste les chapitres d'une page de série, du plus ancien au plus récent."""
    from urllib.parse import urljoin
    with Client(progres) as client:
        rep = client.obtenir(url, accept=ACCEPT_PAGE)
        theme = sites.detecter(rep.texte, rep.url_finale)
        liens = sites.chapitres(rep.texte, rep.url_finale, theme)
        if not liens and theme == "madara":
            pid = sites.id_serie(rep.texte)
            if pid:
                r = client.s.post(sites.ajax_chapitres(rep.url_finale),
                                  data={"action": "manga_get_chapters", "manga": pid},
                                  headers={"Referer": rep.url_finale, "X-Requested-With": "XMLHttpRequest"},
                                  timeout=40)
                liens = sites.chapitres(r.text, rep.url_finale, theme)
        return liens[::-1]


def lire_rapport(dossier_source: Path) -> dict | None:
    f = dossier_source / "rapport.json"
    return json.loads(f.read_text("utf-8")) if f.exists() else None


def modifier_selection(dossier_source: Path, garder: list[int], ecarter: list[int]) -> dict:
    rapport = lire_rapport(dossier_source)
    if not rapport:
        raise ErreurRecuperation("Aucune récupération à modifier pour ce chapitre.", "vide")
    for d in rapport["images"]:
        if d["ordre"] in garder and d.get("fichier"):
            d["statut"], d["raison"] = "gardee", None
            d["manuel"] = True
        elif d["ordre"] in ecarter and d["statut"] == "gardee":
            d["statut"], d["raison"] = "ecartee", "écartée à la main"
            d["manuel"] = True
    gardees = [d for d in rapport["images"] if d["statut"] == "gardee"]
    rapport["resume"]["gardees"] = len(gardees)
    rapport["resume"]["ecartees"] = sum(d["statut"] == "ecartee" for d in rapport["images"])
    rapport["resume"]["hauteur_px"] = sum(d["hauteur"] or 0 for d in gardees)
    materialiser(dossier_source, rapport)
    return rapport