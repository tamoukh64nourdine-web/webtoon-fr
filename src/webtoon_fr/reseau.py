"""Couche réseau : empreinte TLS de navigateur, relais par navigateur, cookies partagés.

Trois étages, dans cet ordre :
1. requête directe avec l'empreinte TLS/JA3 et HTTP/2 de Chrome (curl_cffi) ;
2. navigateur réel (Chrome ou Edge déjà installé) avec patches anti-détection ;
3. FlareSolverr, si une adresse est configurée.

Après un passage par le navigateur, les cookies obtenus (cf_clearance, session) sont réinjectés dans
la session directe : les téléchargements d'images repartent en HTTP simple, avec la même empreinte.
Le User-Agent n'est jamais réécrit à la main : il vient du profil TLS, et le navigateur reçoit le même.
"""
from __future__ import annotations

import base64
import os
import random
import ssl
import time
from dataclasses import dataclass

from curl_cffi import requests as cffi

from .config import config

MARQUES = (
    b"just a moment", b"cf-chl", b"challenge-platform", b"_cf_chl_opt", b"attention required",
    b"checking your browser", b"ddos-guard", b"verify you are human", b"enable javascript and cookies",
    b"datadome", b"px-captcha", b"incapsula", b"sucuri",
)
MARQUES_TEXTE = tuple(m.decode() for m in MARQUES)

PROFILS = ("chrome", "chrome124", "chrome120", "safari17_0")

STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
window.chrome = {runtime: {}, loadTimes: () => {}, csi: () => {}, app: {isInstalled: false}};
Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3,4,5]});
Object.defineProperty(navigator, 'languages', {get: () => ['fr-FR','fr','en-US','en']});
Object.defineProperty(navigator, 'hardwareConcurrency', {get: () => 8});
Object.defineProperty(navigator, 'deviceMemory', {get: () => 8});
const _q = navigator.permissions.query.bind(navigator.permissions);
navigator.permissions.query = p => p.name === 'notifications'
    ? Promise.resolve({state: Notification.permission}) : _q(p);
const _gl = WebGLRenderingContext.prototype.getParameter;
WebGLRenderingContext.prototype.getParameter = function (p) {
  if (p === 37445) return 'Intel Inc.';
  if (p === 37446) return 'Intel Iris OpenGL Engine';
  return _gl.call(this, p);
};
if (!window.__toile) {
  window.__toile = 1;
  const _tdu = HTMLCanvasElement.prototype.toDataURL;
  HTMLCanvasElement.prototype.toDataURL = function (...a) { try { return _tdu.apply(this, a); } catch (e) { return ''; } };
}
"""


class NavigateurIndisponible(Exception):
    pass


@dataclass
class Reponse:
    statut: int
    texte: str
    url_finale: str
    entetes: dict
    franchi: bool = False        # un étage de contournement a été nécessaire


def _cfg() -> dict:
    defauts = {"profil_tls": "chrome", "navigateur": "auto", "navigateur_visible": "si_echec",
               "delai_challenge_s": 45, "verifier_certificats": True, "flaresolverr_url": "",
               "captcha_cle": "", "profil_navigateur": ".navigateur", "delai_s": 40,
               "requetes_par_seconde": 2.0}
    defauts.update(config().get("reseau", {}))
    if not defauts["captcha_cle"]:
        defauts["captcha_cle"] = os.environ.get("TWOCAPTCHA_KEY", "")
    if not defauts["flaresolverr_url"]:
        defauts["flaresolverr_url"] = os.environ.get("FLARESOLVERR_URL", "")
    return defauts


def est_challenge(statut: int, contenu: bytes | str, entetes: dict) -> bool:
    if statut in (403, 429, 503):
        return True
    if "cf-mitigated" in str(entetes).lower():
        return True
    tete = (contenu[:24000] if isinstance(contenu, bytes) else contenu[:24000].encode("utf8", "ignore")).lower()
    if any(m in tete for m in MARQUES):
        return True
    return b"<img" not in tete and b"<body" in tete and len(tete) < 4000


def _cafile() -> str | None:
    for k in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        v = os.environ.get(k)
        if v and os.path.exists(v):
            return v
    for p in ssl.get_default_verify_paths():
        if p and os.path.exists(p):
            return p
    return None


class Client:
    """Session unique : empreinte TLS cohérente, cookies partagés avec le navigateur."""

    def __init__(self, progres=lambda *a: None):
        self.cfg = _cfg()
        self.progres = progres
        self.s = self._session()
        self.ua = self.s.headers.get("User-Agent") or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36")
        self.s.headers.update({
            "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
            "Upgrade-Insecure-Requests": "1",
        })
        self._dernier = 0.0
        self._profil = os.path.expanduser(self.cfg["profil_navigateur"])

    # --- session directe ---------------------------------------------------

    def _session(self):
        profils = [self.cfg["profil_tls"]] + [p for p in PROFILS if p != self.cfg["profil_tls"]]
        for p in profils:
            try:
                return cffi.Session(impersonate=p)
            except Exception:
                continue
        return cffi.Session()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        try:
            self.s.close()
        except Exception:
            pass

    def _pause(self):
        intervalle = 1.0 / max(0.2, float(self.cfg["requetes_par_seconde"]))
        attente = intervalle - (time.time() - self._dernier)
        if attente > 0:
            time.sleep(attente + random.uniform(0, intervalle / 3))
        self._dernier = time.time()

    def _get(self, url: str, entetes: dict, verify=True, timeout=None):
        self._pause()
        return self.s.get(url, headers=entetes, allow_redirects=True,
                          timeout=timeout or self.cfg["delai_s"], verify=verify)

    def _direct(self, url: str, referer: str | None, accept: str) -> Reponse:
        h = {"Accept": accept, "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
             "Sec-Fetch-Site": "same-origin" if referer else "none", "Sec-Fetch-User": "?1"}
        if referer:
            h["Referer"] = referer
        try:
            r = self._get(url, h)
        except Exception as e:
            if "ssl" in type(e).__name__.lower() and self.cfg["verifier_certificats"]:
                cafile = _cafile()
                try:
                    r = self._get(url, h, verify=cafile) if cafile else self._get(url, h, verify=False)
                except Exception:
                    r = self._get(url, h, verify=False)
            else:
                raise
        return Reponse(r.status_code, r.text, str(r.url), dict(r.headers))

    # --- navigateur -------------------------------------------------------

    def _lancer(self, p, visible: bool):
        args = ["--disable-blink-features=AutomationControlled", "--no-first-run",
                "--no-default-browser-check", "--disable-features=IsolateOrigins,site-per-process",
                "--disable-infobars"]
        commun = {"headless": not visible, "args": args, "locale": "fr-FR",
                  "timezone_id": "Europe/Paris", "viewport": {"width": 1440, "height": 900},
                  "user_agent": self.ua, "java_script_enabled": True,
                  "permissions": ["geolocation"]}
        try:
            ctx = p.chromium.launch_persistent_context(self._profil, channel="chrome", **commun)
        except Exception:
            try:
                ctx = p.chromium.launch_persistent_context(self._profil, channel="msedge", **commun)
            except Exception:
                try:
                    ctx = p.chromium.launch_persistent_context(self._profil, **commun)
                except Exception as e:
                    raise NavigateurIndisponible(str(e)) from e
        ctx.add_init_script(STEALTH_JS)
        return ctx

    def _humain(self, page):
        for _ in range(random.randint(2, 4)):
            page.mouse.move(random.randint(60, 1300), random.randint(60, 780))
            page.wait_for_timeout(random.randint(90, 300))
        page.mouse.wheel(0, random.randint(180, 620))

    def _attendre(self, page) -> bool:
        fin = time.time() + float(self.cfg["delai_challenge_s"])
        while time.time() < fin:
            try:
                html = page.content()
            except Exception:
                return False
            noms = {c["name"] for c in page.context.cookies()}
            if "cf_clearance" in noms and "just a moment" not in html[:20000].lower():
                return True
            if not any(m in html[:24000].lower() for m in MARQUES_TEXTE):
                return True
            page.wait_for_timeout(800)
        return False

    def _captcha(self, page) -> None:
        cle = self.cfg["captcha_cle"]
        if not cle:
            return
        html = page.content()
        sitekey = None
        for aiguille in ('data-sitekey="', "data-sitekey='"):
            if aiguille in html:
                sitekey = html.split(aiguille, 1)[1].split(aiguille[-1], 1)[0]
                break
        if not sitekey:
            return
        self.progres("Captcha détecté, résolution…")
        import httpx
        r = httpx.post("https://2captcha.com/in.php", data={
            "key": cle, "method": "turnstile", "sitekey": sitekey, "pageurl": page.url, "json": 1},
            timeout=30).json()
        rid = r.get("request")
        for _ in range(40):
            time.sleep(5)
            res = httpx.get("https://2captcha.com/res.php", params={
                "key": cle, "action": "get", "id": rid, "json": 1}, timeout=30).json()
            if res.get("status") == 1:
                page.evaluate("t => { for (const el of document.querySelectorAll("
                              "'[name=cf-turnstile-response],[name=g-recaptcha-response],"
                              "[name=h-captcha-response]')) el.value = t; }", res["request"])
                page.wait_for_timeout(1800)
                return

    def _harvest(self, ctx) -> None:
        for c in ctx.cookies():
            try:
                self.s.cookies.set(c["name"], c["value"], domain=c["domain"], path=c.get("path", "/"))
            except Exception:
                pass

    def _par_navigateur(self, url: str, referer: str | None, visible: bool, parcours: bool):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as e:
            raise NavigateurIndisponible("playwright non installé") from e
        captures: dict[str, bytes] = {}
        with sync_playwright() as p:
            ctx = self._lancer(p, visible)
            try:
                page = ctx.new_page()
                if referer:
                    page.set_extra_http_headers({"Referer": referer})

                def sur_reponse(rep):
                    try:
                        if rep.status == 200 and (rep.request.resource_type == "image"
                                                  or rep.headers.get("content-type", "").startswith("image/")):
                            captures[rep.url] = rep.body()
                    except Exception:
                        pass

                page.on("response", sur_reponse)
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(random.randint(900, 1800))
                self._humain(page)
                self._attendre(page)
                self._captcha(page)
                if parcours:
                    self._defiler(page)
                html = page.content()
                self._harvest(ctx)
                resultat = None
                if parcours:
                    resultat = (self._recolter(page, captures), page.url)
                return html, page.url, resultat, captures
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass

    def _defiler(self, page) -> None:
        stable, hauteur = 0, 0
        for _ in range(700):
            try:
                page.mouse.wheel(0, 900)
                page.wait_for_timeout(240)
                h = page.evaluate("document.documentElement.scrollHeight")
                bas = page.evaluate("window.scrollY + window.innerHeight")
            except Exception:
                break
            if bas >= h - 5:
                page.wait_for_timeout(1100)
                h2 = page.evaluate("document.documentElement.scrollHeight")
                stable = stable + 1 if h2 == h == hauteur else 0
                hauteur = h2
                if stable >= 2:
                    break
        try:
            page.wait_for_load_state("networkidle", timeout=12000)
        except Exception:
            pass

    JS_IMAGES = r"""() => {
      const tous = [];
      const collecter = (r) => { for (const el of r.querySelectorAll('*')) { tous.push(el); if (el.shadowRoot) collecter(el.shadowRoot); } };
      collecter(document);
      const out = [], vus = new Set();
      let canvas = 0;
      const add = (u, w, h, o) => { if (!u || vus.has(u)) return; vus.add(u); out.push({u, w, h, o}); };
      for (const el of tous) {
        if (el.tagName === 'IMG') { const u = el.currentSrc || el.src; if (u && !u.startsWith('data:')) add(u, el.naturalWidth, el.naturalHeight, 'navigateur'); continue; }
        if (el.tagName === 'CANVAS') {
          if (el.width >= 400 && el.height >= 300) { try { const d = el.toDataURL('image/jpeg', 0.92); if (d && d.length > 5000) { add(d, el.width, el.height, 'canvas'); canvas++; } } catch (e) {} }
          continue;
        }
        const bg = getComputedStyle(el).backgroundImage;
        if (bg && bg !== 'none') { const m = bg.match(/url\(["']?([^"')]+)["']?\)/); if (m && !m[1].startsWith('data:')) add(new URL(m[1], location.href).href, 0, 0, 'fond'); }
      }
      return {images: out, canvas};
    }"""

    def _recolter(self, page, captures: dict) -> list[dict]:
        res = []
        for cadre in page.frames:
            try:
                r = cadre.evaluate(self.JS_IMAGES)
            except Exception:
                continue
            for v in r.get("images", []):
                u = v["u"]
                c = {"url": u, "largeur_vue": v.get("w") or 0, "origine": v.get("o", "navigateur")}
                if u.startswith("data:image"):
                    try:
                        c["contenu"] = base64.b64decode(u.split(",", 1)[1])
                    except Exception:
                        continue
                else:
                    c["contenu"] = captures.get(u)
                res.append(c)
        return res

    # --- FlareSolverr -----------------------------------------------------

    def _flare(self, url: str) -> tuple[str, str] | None:
        adresse = self.cfg["flaresolverr_url"]
        if not adresse:
            return None
        import httpx
        try:
            r = httpx.post(adresse, json={"cmd": "request.get", "url": url, "maxTimeout": 60000}, timeout=90).json()
            sol = r.get("solution") or {}
            for c in sol.get("cookies", []):
                try:
                    self.s.cookies.set(c["name"], c["value"], domain=c["domain"], path=c.get("path", "/"))
                except Exception:
                    pass
            return sol.get("response", ""), sol.get("url", url)
        except Exception:
            return None

    # --- API --------------------------------------------------------------

    def obtenir(self, url: str, referer: str | None = None,
                accept: str = "text/html,application/xhtml+xml,*/*;q=0.8") -> Reponse:
        r = self._direct(url, referer, accept)
        if not est_challenge(r.statut, r.texte, r.entetes):
            return r
        if self.cfg["navigateur"] == "jamais":
            return r

        etages = []
        if self.cfg["navigateur_visible"] in ("si_echec", "toujours"):
            etages.append(False)
        etages.append(True)          # invisible
        if self.cfg["navigateur_visible"] == "si_echec":
            etages.append(False)     # visible en dernier recours

        for parcours, visible in ((v, v) for v in etages):
            self.progres("Protection détectée : passage par un navigateur "
                         f"({'visible' if visible else 'invisible'})…")
            try:
                html, url_finale, _, _ = self._par_navigateur(url, referer, visible, False)
            except NavigateurIndisponible as e:
                self.progres(f"Navigateur indisponible ({str(e)[:90]}).")
                break
            except Exception:
                continue
            if not est_challenge(200, html, {}):
                essai = self._direct(url_finale, referer, accept)
                if not est_challenge(essai.statut, essai.texte, essai.entetes):
                    essai.franchi = True
                    return essai
                return Reponse(200, html, url_finale, {}, True)

        flare = self._flare(url)
        if flare:
            essai = self._direct(url, referer, accept)
            if not est_challenge(essai.statut, essai.texte, essai.entetes):
                essai.franchi = True
                return essai
            return Reponse(200, flare[0], flare[1], {}, True)
        return r

    def parcourir(self, url: str, referer: str | None = None):
        """Ouvre la page dans un navigateur, la fait défiler et rend les images rencontrées."""
        visible = self.cfg["navigateur_visible"] == "toujours"
        html, url_finale, resultat, captures = self._par_navigateur(url, referer, visible, True)
        images = resultat or []
        return html, url_finale, images

    def image(self, url: str, referer: str, essais: int = 4, pause: float = 0.4):
        """Télécharge une image avec les cookies de la session et le Referer de la page."""
        entetes = {"Referer": referer, "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                   "Sec-Fetch-Dest": "image", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Site": "cross-site"}
        derniere = "échec inconnu"
        for essai in range(essais):
            time.sleep(pause)
            try:
                r = self._get(url, entetes)
            except Exception as e:
                derniere = f"erreur réseau : {type(e).__name__}"
                time.sleep(min(30, 2 ** essai))
                continue
            if r.status_code == 200:
                attendu = r.headers.get("content-length")
                if attendu and attendu.isdigit() and not r.headers.get("content-encoding") and int(attendu) != len(r.content):
                    derniere = f"téléchargement tronqué ({len(r.content)} octets sur {attendu})"
                    continue
                return r.content, None
            if r.status_code in (404, 410):
                return None, f"introuvable sur le serveur (HTTP {r.status_code})"
            if r.status_code in (401, 403):
                derniere = f"accès refusé par le serveur d'images (HTTP {r.status_code})"
                if essai >= 1:
                    return None, derniere
            elif r.status_code in (429, 503):
                derniere = f"le site demande de ralentir (HTTP {r.status_code})"
                time.sleep(_attente_retry_after(r.headers.get("retry-after"), 5 * (essai + 1)))
                continue
            else:
                derniere = f"HTTP {r.status_code}"
            time.sleep(min(30, 2 ** essai))
        return None, derniere


def _attente_retry_after(v: str | None, defaut: float) -> float:
    import email.utils
    if not v:
        return defaut
    try:
        return min(90.0, float(v))
    except ValueError:
        try:
            return max(1.0, min(90.0, email.utils.parsedate_to_datetime(v).timestamp() - time.time()))
        except Exception:
            return defaut