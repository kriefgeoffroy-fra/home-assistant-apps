#!/usr/bin/env python3
"""Grenier.

Chaque nuit, l'app va chercher à l'adresse de chaque source ce qui a changé, et le range ici. Tout
arrive déjà chiffré, avec la clé publique de l'app : elle range des fichiers qu'elle ne sait pas
ouvrir. La clé qui les ouvre tient dans douze mots, montrés une fois à leur propriétaire et gardés
nulle part.

    sceau.py     la clé en douze mots, les fichiers scellés
    grenier.py   la collecte, le rangement, l'alerte, le capteur (ce fichier)
    page.py      la page de l'app : créer la clé, essayer l'ouverture, reprendre des fichiers
"""

from __future__ import annotations

import base64
import codecs
import collections
import gzip
import hashlib
import hmac
import http.client
import http.cookiejar
import io
import json
import logging
import os
import queue
import re
import secrets
import shutil
import signal
import sqlite3
import struct
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO, Callable, Iterable, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import sceau

VERSION = "1.0.0"

DATA = Path(os.environ.get("GRENIER_DATA", "/data"))
OPTIONS = DATA / "options.json"
ETAT, ETAT_DOUBLE, ETAT_ABIME = DATA / "etat.json", DATA / "etat-double.json", DATA / "etat-abime.json"
GRENIER = DATA / "grenier"                     # hors des sauvegardes de Home Assistant (config.yaml, backup_exclude)
HA_URL = os.environ.get("GRENIER_HA_URL", "http://supervisor/core/api")
SUPERVISOR_URL = os.environ.get("GRENIER_SUPERVISOR_URL", "http://supervisor")
ESSAI = os.environ.get("GRENIER_ESSAI") == "1"
TICK = float(os.environ.get("GRENIER_TICK", "10"))
PATIENCE = float(os.environ.get("GRENIER_PATIENCE", "1"))     # multiplie les attentes entre deux essais
PLACE_MIN = int(os.environ.get("GRENIER_PLACE_MIN", str(10 << 30)))   # jamais moins de 10 Go libres sur le disque

CAPTEUR = "sensor.grenier"
AGENT = f"Grenier/{VERSION}"
RETARD = timedelta(hours=36)                 # sans copie réussie depuis, le téléphone est prévenu
REPRISE = timedelta(minutes=30)              # après un échec, nouvel essai
ESSAIS_JOUR = 12
COPIES_MIN = 3                               # celles que l'âge n'efface pas (Magasin.protegees)
SOIN = 30                                    # chaque fichier rangé est relu une fois par tranche de 30 jours
LOT_FICHIERS, LOT_OCTETS = 300, 32 << 20
ABANDONS = 5                                 # fichiers qu'une copie peut laisser derrière elle avant de renoncer
FICHIERS_MAX = 2_000_000                     # un serveur qui en annonce plus se trompe, ou ment
LISTE_MAX = 1 << 30                          # la liste d'une copie, une fois ouverte
REPONSE_MAX = 8 << 20                        # une réponse courte du serveur
DELAI, DEBIT_MIN = 600, 50_000               # secondes pour une réponse, et une de plus par 50 Ko attendus : au-delà, elle traîne exprès
SEMAINE, MOIS = timedelta(days=7), timedelta(days=30)
BILAN = "BILAN-DE-LA-REPRISE.txt"             # dernier fichier d'une archive
TROUS_MAX = 1000                             # manques retenus d'une nuit à l'autre
COMPTE = 8099                                # l'app quitte root pour ce compte sans aucun droit, une fois son dossier à elle
DEFAUTS: dict = {"sources": [], "heure": "03:40", "garder_jours": 30, "essai_jours": 90}
ILLISIBLE = (OSError, EOFError, ValueError, KeyError, TypeError, zlib.error)       # ce que lève un fichier abîmé, coupé ou absent

RE_NOM = re.compile(r"^[a-z0-9][a-z0-9-]{0,29}\Z")
RE_ADRESSE = re.compile(r"^https://[a-z0-9.-]+\.[a-z]{2,}/[A-Za-z0-9/_.-]*[A-Za-z0-9_-]\Z")
RE_ADRESSE_ESSAI = re.compile(r"^http://127\.0\.0\.1:\d{2,5}/[A-Za-z0-9/_.-]*\Z")
RE_HEURE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)\Z")
RE_PHOTO = re.compile(r"^[0-9]{8}T[0-9]{6}-[0-9a-f]{6}\Z")                     # le nom d'une photo, donné par le serveur : il ne sert qu'à lui répondre
RE_COPIE = RE_PHOTO                                                      # le nom d'une copie a la même forme, mais c'est l'app qui le donne
RE_ID = re.compile(r"^[0-9a-f]{32}\Z")
RE_TROU = re.compile(r"^[0-9a-f]{16}\Z")
RE_COURT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}\Z")                # un nom de dossier ou de commande qu'on accepte d'afficher

# Le serveur envoie des codes, l'app écrit les phrases : s'il se fait pirater, il ne fait rien dire au téléphone ni à la page.
A_REVOIR = {"base-inconnue": "une base que les réglages ne connaissent pas", "base-deguisee": "une base sous un autre nom",
            "table-absente": "une table à purger n'existe pas", "purge-sans-base": "une purge ne trouve plus sa base"}
PANNES = {"travail": "son dossier de travail ne se crée pas", "plein": "son dossier de travail est plein", "cle": "la clé publique de ses réglages est mal écrite",
          "chiffre": "il n'arrive plus à chiffrer", "occupe": "une autre demande est en cours", "base": "une base ne se copie pas"}
ACCEPTABLES = {"memes", "commandes", "fonte"}                             # ce qui peut être voulu ; le reste se corrige sur le serveur

log = logging.getLogger("grenier")


class Echec(Exception):
    """Une collecte qui n'aboutit pas, avec une raison à montrer."""


class Perdue(Echec):
    """Le serveur a oublié la photo en cours : on recommence depuis le début."""


class Bancale(ValueError):
    """Une réponse qui ne va pas, dite avec les mots de l'app."""


# ---------------------------------------------------------------- outils

def utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime | None) -> str | None:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds") if moment else None


def lire_date(texte) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(texte).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def lire_json(chemin: Path, defaut):
    try:
        return json.loads(chemin.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return defaut


def ecrire(chemin: Path, octets: bytes) -> None:
    """Écrit d'un coup : une coupure de courant laisse l'ancien fichier ou le nouveau, jamais un morceau."""
    chemin.parent.mkdir(parents=True, exist_ok=True)
    provisoire = chemin.with_name(chemin.name + ".tmp")
    with open(provisoire, "wb") as f:
        f.write(octets)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(provisoire, 0o600)
    provisoire.replace(chemin)


def ecrire_json(chemin: Path, donnees) -> None:
    ecrire(chemin, json.dumps(donnees, ensure_ascii=False).encode())


def poids(octets: float) -> str:
    for unite in ("octets", "Ko", "Mo", "Go"):
        if octets < 1000 or unite == "Go":
            return f"{octets:.0f} {unite}" if unite in ("octets", "Ko") else f"{octets:.1f} {unite}".replace(".", ",")
        octets /= 1000
    return ""


# ---------------------------------------------------------------- Home Assistant

def appeler(methode: str, url: str, corps=None, delai: float = 20) -> tuple[int, dict | list]:
    """API de Home Assistant et du Supervisor. (0, {}) quand elle n'est pas là."""
    jeton = os.environ.get("SUPERVISOR_TOKEN")
    if not jeton:
        return 0, {}
    requete = urllib.request.Request(url, method=methode, data=json.dumps(corps).encode() if corps is not None else None,
                                     headers={"Authorization": f"Bearer {jeton}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(requete, timeout=delai) as reponse:
            return reponse.status, json.loads(reponse.read(8_000_000) or b"{}")
    except urllib.error.HTTPError as err:
        return err.code, {}
    except (OSError, ValueError, http.client.HTTPException):
        return 0, {}


class Telephone:
    """Prévient par l'appli Home Assistant du téléphone, à défaut dans Home Assistant même."""

    ETIQUETTE = "grenier"

    def _envoyer(self, corps: dict) -> bool:
        code, domaines = appeler("GET", f"{HA_URL}/services")
        if code != 200 or not isinstance(domaines, list):
            return False
        services = [s for d in domaines if d.get("domain") == "notify" for s in d.get("services", {}) if s.startswith("mobile_app_")]
        return any([appeler("POST", f"{HA_URL}/services/notify/{s}", corps)[0] == 200 for s in sorted(services)])

    def prevenir(self, message: str) -> bool:
        corps = {"title": "Grenier", "message": message, "data": {"tag": self.ETIQUETTE, "channel": "Grenier"}}
        if self._envoyer(corps):
            return True
        return appeler("POST", f"{HA_URL}/services/persistent_notification/create",
                       {"title": "Grenier", "message": message, "notification_id": self.ETIQUETTE})[0] == 200

    def lever(self) -> None:
        self._envoyer({"message": "clear_notification", "data": {"tag": self.ETIQUETTE}})
        appeler("POST", f"{HA_URL}/services/persistent_notification/dismiss", {"notification_id": self.ETIQUETTE})


# ---------------------------------------------------------------- réglages

def nettoyer(brut: dict) -> dict:
    r = dict(DEFAUTS)
    r.update({k: v for k, v in brut.items() if k in DEFAUTS and v is not None})
    sources = []
    for s in r["sources"] if isinstance(r["sources"], list) else []:
        if isinstance(s, dict):
            sources.append({"nom": str(s.get("nom") or "").strip().lower(), "adresse": str(s.get("adresse") or "").strip()})
    r["sources"] = sources
    r["heure"] = str(r["heure"]).strip()
    if not RE_HEURE.match(r["heure"]):
        r["heure"] = DEFAUTS["heure"]
    for cle, moins in (("garder_jours", 7), ("essai_jours", 0)):
        try:
            r[cle] = max(moins, min(400, int(r[cle])))
        except (TypeError, ValueError):
            r[cle] = DEFAUTS[cle]
    return r


def adresse_valide(adresse: str) -> bool:
    return bool(RE_ADRESSE.match(adresse) or (ESSAI and RE_ADRESSE_ESSAI.match(adresse)))


def problemes(r: dict) -> list[str]:
    defauts, noms = [], [s["nom"] for s in r["sources"]]
    for s in r["sources"]:
        if not RE_NOM.match(s["nom"]):
            defauts.append(f"nom de source à revoir : {s['nom'][:30] or 'vide'} (lettres sans accent, chiffres, tirets)")
        if not adresse_valide(s["adresse"]):
            defauts.append(f"adresse à revoir pour {s['nom'][:30] or 'une source'} (en https, jusqu'au nom du fichier)")
    if len(set(noms)) != len(noms):
        defauts.append("deux sources portent le même nom")
    return defauts


def lire_reglages() -> dict:
    code, donnees = appeler("GET", f"{SUPERVISOR_URL}/addons/self/info")
    options = (donnees.get("data") or {}).get("options") if code == 200 and isinstance(donnees, dict) else None
    if not isinstance(options, dict):
        try:
            options = lire_json(OPTIONS, {})
        except (OSError, ValueError):
            options = {}
    return nettoyer(options if isinstance(options, dict) else {})


def enregistrer_reglages(nouveaux: dict) -> None:
    """Range les réglages reçus par l'entrée standard (action hassio.app_stdin), puis les confie à Home Assistant."""
    connus = {k: v for k, v in nouveaux.items() if k in DEFAUTS}
    for cle in set(nouveaux) - set(connus) - {"commande", "source", "copie"}:
        log.warning("Réglage inconnu ignoré : %s", str(cle)[:40])
    if not connus:
        return
    reglages = nettoyer({**lire_reglages(), **connus})
    ecrire_json(OPTIONS, reglages)
    code, _ = appeler("POST", f"{SUPERVISOR_URL}/addons/self/options", {"options": reglages})
    log.info("Réglages reçus : %s%s.", ", ".join(sorted(connus)), "" if code in (0, 200) else f" (Home Assistant ne les a pas gardés, code {code})")


def ecouter_entree(file: queue.Queue) -> None:
    decodeur, analyseur, tampon = codecs.getincrementaldecoder("utf-8")("replace"), json.JSONDecoder(), ""
    while True:
        try:
            morceau = os.read(0, 65536)
        except OSError:
            return
        if not morceau:
            return
        tampon += decodeur.decode(morceau)
        while tampon := tampon.lstrip():
            try:
                objet, fin = analyseur.raw_decode(tampon)
            except json.JSONDecodeError:
                if len(tampon) > 200_000:
                    tampon = ""
                break
            tampon = tampon[fin:]
            if isinstance(objet, str):
                try:
                    objet = json.loads(objet)
                except json.JSONDecodeError:
                    continue
            if isinstance(objet, dict):
                file.put(objet)


# ---------------------------------------------------------------- le serveur d'une source

class MemeMaison(urllib.request.HTTPRedirectHandler):
    """Une redirection n'est suivie que vers le même serveur, en https : le jeton ne part nulle part ailleurs."""

    def redirect_request(self, requete, fp, code, msg, headers, nouvelle):
        avant, apres = urllib.parse.urlsplit(requete.full_url), urllib.parse.urlsplit(nouvelle)
        if (avant.scheme, avant.netloc) != (apres.scheme, apres.netloc):
            return None
        return super().redirect_request(requete, fp, code, msg, headers, nouvelle)


class Reponse:
    """Une réponse du serveur, avec une heure de fin : un octet de temps en temps ne la fait pas durer des jours."""

    def __init__(self, reponse, delai: float) -> None:
        self.reponse, self.headers, self.fin = reponse, reponse.headers, time.monotonic() + delai

    def read(self, n: int) -> bytes:
        """n octets, ou moins si la réponse s'arrête."""
        morceaux, reste = [], n
        while reste:
            if time.monotonic() > self.fin:
                raise TimeoutError("réponse trop lente")
            lu = self.reponse.read1(min(reste, 1 << 20))
            if not lu:
                break
            morceaux.append(lu)
            reste -= len(lu)
        return b"".join(morceaux)

    def __enter__(self) -> Reponse:
        return self

    def __exit__(self, *_) -> None:
        self.reponse.close()


def dire_a_revoir(code: str) -> str:
    quoi, _, ou = code.partition(":")
    phrase = A_REVOIR.get(quoi, "un réglage à revoir sur le serveur")
    return phrase + (" (à la racine du compte)" if ou == "." else f" ({'n° ' if ou.isdigit() else 'dans '}{ou})" if RE_COURT.match(ou) else "")


def dire_erreur(err: Exception) -> str:
    """Une erreur, avec son texte seulement s'il vient de l'app ou du système : celui d'un en-tête ou d'une page viendrait du serveur."""
    cause = getattr(err, "reason", err)
    texte = str(cause) if isinstance(cause, (Bancale, TimeoutError)) else str(cause.strerror or "") if isinstance(cause, OSError) else ""
    return f"{type(cause).__name__} {texte[:100]}".strip()


def entier(x) -> int:
    return min(max(0, x), 1 << 50) if isinstance(x, int) else 0


def dire_panne(code) -> str:
    interne = re.match(r"^interne-([0-9]{1,5})\Z", str(code))
    return f"erreur interne, ligne {interne[1]}" if interne else PANNES.get(str(code), "")


def bilan_propre(brut: dict) -> dict:
    """Ce que dit le serveur, réduit à ce qu'on attend de lui : des nombres, des codes et des noms courts, en quantité bornée."""
    try:
        textes = lambda cle, motif, combien: [x for x in (brut.get(cle) or [])[:combien] if isinstance(x, str) and motif(x)]  # noqa: E731
        moteur, dossiers = str(brut.get("moteur") or ""), collections.defaultdict(lambda: [0, 0])
        for d, (n, o) in list((brut.get("dossiers") or {}).items())[:60]:
            compte = dossiers[d if RE_COURT.match(d) else "à la racine" if d == "." else "autres"]
            compte[0] += entier(n)
            compte[1] += entier(o)
        return {
            "photo": brut["photo"], "cle": str(brut.get("cle") or "")[:16], "moteur": moteur if re.match(r"^[0-9][0-9.]{0,11}\Z", moteur) else None,
            **{k: entier(brut.get(k)) for k in ("fichiers", "octets", "manquants", "dossiers_illisibles", "bases")},
            "trous": textes("trous", RE_TROU.match, TROUS_MAX), "commandes_ratees": textes("commandes_ratees", RE_COURT.match, 20),
            "a_revoir": [x[:80] for x in textes("a_revoir", str, 10)], "dossiers": dict(dossiers),       # trop long, il perd son lieu, pas son sens
        }
    except (KeyError, TypeError, ValueError, AttributeError) as err:
        raise Echec("réponse inattendue du serveur") from err


class Serveur:
    """Le script d'une source. Il peut être occupé, redémarrer ou demander de revenir : on insiste, en espaçant."""

    ATTENTES = (5, 15, 30, 60, 120)
    PASSAGERS = (0, 409, 425, 429, 500, 502, 503, 504, 520, 522, 524)

    def __init__(self, adresse: str, jeton: str) -> None:
        self.adresse, self.jeton = adresse, jeton
        self.ouvreur = urllib.request.build_opener(MemeMaison, urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def ouvrir(self, delai: float = DELAI, **demande) -> Reponse:
        demande["s"] = secrets.token_hex(4)                   # une adresse neuve à chaque fois : aucun cache ne répond à sa place
        requete = urllib.request.Request(self.adresse + "?" + urllib.parse.urlencode(demande), headers={
            "X-Grenier": self.jeton, "User-Agent": AGENT, "Accept-Encoding": "identity", "Accept": "*/*"})
        return Reponse(self.ouvreur.open(requete, timeout=280), delai)

    def _essayer(self, geste: Callable, **demande):
        raison = ""
        for attente in (*self.ATTENTES, None):
            try:
                with self.ouvrir(**demande) as reponse:
                    return geste(reponse)
            except urllib.error.HTTPError as err:
                if err.code == 404:
                    raise Echec("le serveur ne reconnaît pas l'app (script absent, ou jeton à déclarer)") from err
                if err.code == 410:
                    raise Perdue("le serveur a oublié la photo en cours") from err
                try:
                    detail = dire_panne(json.loads(err.read(2000)).get("code"))
                except (ValueError, AttributeError, OSError, http.client.HTTPException):
                    detail = ""                               # une page de pare-feu, ou une réponse coupée
                raison = f"code {err.code}" + (f", {detail}" if detail else "")
                if err.code not in self.PASSAGERS:
                    raise Echec(f"le serveur refuse ({raison})") from err
            except (OSError, http.client.HTTPException, ValueError) as err:
                raison = dire_erreur(err)
            if attente is not None:
                time.sleep(attente * PATIENCE)
        raise Echec(f"le serveur ne répond pas ({raison})")

    def json(self, **demande) -> dict:
        def lire(reponse) -> dict:
            objet = json.loads(reponse.read(REPONSE_MAX))
            if not isinstance(objet, dict) or "etat" not in objet:
                raise Bancale("réponse inattendue")
            return objet
        return self._essayer(lire, **demande)

    def octets(self, limite: int = 256 << 20, **demande) -> bytes:
        def lire(reponse) -> bytes:
            attendu, lu = int(reponse.headers.get("Content-Length") or -1), reponse.read(limite)
            if attendu >= 0 and len(lu) != attendu:
                raise Bancale("réponse coupée")
            return lu
        return self._essayer(lire, **demande)


# ---------------------------------------------------------------- le rangement

class Magasin:
    """Les fichiers scellés d'une source et ses copies de chaque nuit. Un fichier qui ne change pas n'est rangé qu'une fois.

    scelles/ab/ab...     un fichier scellé, sous l'identifiant opaque que lui donne le serveur
    copies/<date>.sceau  la liste des noms d'une copie, scellée elle aussi
    copies/<date>.json.gz et .double.json.gz   la fiche de cette copie, en double : les identifiants dont elle a besoin
    index.sqlite         taille et empreinte de chaque fichier scellé, pour collecter et pour voir s'il s'abîme
    """

    def __init__(self, nom: str) -> None:
        self.nom, self.racine = nom, GRENIER / nom
        self.scelles, self.copies = self.racine / "scelles", self.racine / "copies"
        self.scelles.mkdir(parents=True, exist_ok=True)
        self.copies.mkdir(parents=True, exist_ok=True)
        self._index: sqlite3.Connection | None = None

    @property
    def index(self) -> sqlite3.Connection:
        """Ouvert seulement pour collecter et entretenir : une copie se lit sans lui. Abîmé, il se refait (adopter)."""
        while self._index is None:
            chemin = self.racine / "index.sqlite"
            base = sqlite3.connect(chemin, timeout=30, check_same_thread=False)
            try:
                base.execute("CREATE TABLE IF NOT EXISTS scelles (id TEXT PRIMARY KEY, taille INTEGER NOT NULL, sha TEXT NOT NULL) WITHOUT ROWID")
                if base.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError("index abîmé")
                base.commit()
                self._index = base
            except sqlite3.DatabaseError as err:
                base.close()
                if isinstance(err, sqlite3.OperationalError):          # verrou, disque plein : rien à refaire
                    raise
                log.error("%s : index abîmé, refait depuis le disque.", self.nom)
                chemin.replace(chemin.with_name("index-abime.sqlite"))
        return self._index

    def fermer(self) -> None:
        if self._index is not None:
            self._index.close()
            self._index = None

    def chemin(self, ident: str) -> Path:
        return self.scelles / ident[:2] / ident

    def adopter(self) -> None:
        """Remet dans l'index ce qui sert à une copie rangée et n'y est plus (index perdu ou refait). Un fichier rangé ne se redemande
        jamais tant qu'il est entier : le serveur, lui, a pu se faire pirater depuis."""
        connus, attendues = {i for (i,) in self.index.execute("SELECT id FROM scelles")}, {}
        for nom in self.noms():
            if fiche := self.fiche(nom):
                attendues.update((i, t) for i, t in zip(fiche["ids"], fiche["tailles"]) if i not in connus)
        for ident, attendue in attendues.items():
            try:
                with open(self.chemin(ident), "rb") as f:
                    if os.fstat(f.fileno()).st_size != attendue or f.read(4) != sceau.MAGIE:
                        continue
                    f.seek(0)
                    sha = hashlib.file_digest(f, "sha256").hexdigest()
                    taille = f.tell()
            except OSError:
                continue
            self.index.execute("INSERT OR REPLACE INTO scelles (id, taille, sha) VALUES (?, ?, ?)", (ident, taille, sha))
        self.index.commit()

    def connus(self) -> dict[str, int]:
        """Identifiant et taille de ceux qui sont dans l'index et vraiment sur le disque, à la bonne taille."""
        la = {}
        for ident, taille in self.index.execute("SELECT id, taille FROM scelles"):
            try:
                if self.chemin(ident).stat().st_size == taille:
                    la[ident] = taille
            except OSError:
                continue
        return la

    def ranger(self, ident: str, provisoire: Path, taille: int, sha: str) -> None:
        chemin = self.chemin(ident)
        chemin.parent.mkdir(exist_ok=True)
        provisoire.replace(chemin)
        chemin.with_name(ident + ".abime").unlink(missing_ok=True)
        self.index.execute("INSERT OR REPLACE INTO scelles (id, taille, sha) VALUES (?, ?, ?)", (ident, taille, sha))

    # -- les copies

    def noms(self) -> list[str]:
        return sorted({n for p in self.copies.glob("*.json.gz") if copie_valable(n := p.name.split(".")[0])})

    def fiche(self, nom: str) -> dict | None:
        """La fiche d'une copie, dans l'un de ses deux exemplaires. None si les deux sont abîmés."""
        for suffixe in (".json.gz", ".double.json.gz"):
            try:
                with gzip.open(self.copies / (nom + suffixe), "rt", encoding="utf-8") as f:
                    fiche = json.load(f)
                if all(isinstance(fiche[k], genre) for k, genre in (("ids", list), ("tailles", list), ("cle", str), ("le", str), ("fichiers", int), ("octets", int), ("incomplet", dict))) \
                        and len(fiche["ids"]) == len(fiche["tailles"]):
                    return fiche
            except ILLISIBLE:
                continue
        return None

    def nom_neuf(self, maintenant: datetime) -> str:
        """Le nom de la prochaine copie : sa date, à l'horloge de cet appareil. Le serveur n'y est pour rien."""
        date, noms = maintenant.replace(microsecond=0, tzinfo=None), self.noms()
        if noms:                                               # deux copies dans la même seconde, ou une horloge qui a reculé : après la dernière
            date = max(date, date_de(noms[-1]) + timedelta(seconds=1))
        return f"{date:%Y%m%dT%H%M%S}-{secrets.token_hex(3)}"

    def ajouter_copie(self, nom: str, fiche: dict, manifeste: bytes) -> None:
        os.sync()                                              # les fichiers d'abord : une copie notée est une copie entière
        ecrire(self.copies / f"{nom}.sceau", manifeste)
        texte = gzip.compress(json.dumps({**fiche, "sceau": hashlib.sha256(manifeste).hexdigest()}).encode(), 6)
        ecrire(self.copies / f"{nom}.double.json.gz", texte)
        ecrire(self.copies / f"{nom}.json.gz", texte)

    def effacer_copie(self, nom: str) -> None:
        for suffixe in (".json.gz", ".double.json.gz", ".sceau"):
            (self.copies / (nom + suffixe)).unlink(missing_ok=True)

    def protegees(self, minimum: int = COPIES_MIN) -> set[str]:
        """Les copies que l'âge n'efface pas : les dernières et, pour chaque chose qui manque à la toute dernière, les dernières où elle ne
        manquait pas. Tant qu'un défaut dure, ce qu'on avait avant lui reste, même si un autre défaut dure depuis toujours. Quand c'est le
        contenu qui a fondu, toutes les bonnes restent : s'il est parti un peu chaque nuit, les dernières sont déjà entamées."""
        noms = self.noms()
        fiches = {n: (f["incomplet"], f.get("repere")) for n in noms if (f := self.fiche(n))}
        gardees = set(noms[-minimum:])
        if fiches:
            manques, repere = fiches[max(fiches)]
            for sorte in manques:
                sans = [n for n in noms if n in fiches and sorte not in fiches[n][0]]
                gardees |= set(sans if sorte == "fonte" else sans[-minimum:])
            gardees |= {repere} & set(noms)
        return gardees

    def tourner(self, garder: timedelta, maintenant: datetime, gardees: set[str] | None = None) -> tuple[int, int]:
        """Efface les copies trop vieilles, sauf celles à garder (par défaut, protegees), puis les fichiers dont plus aucune copie ne se sert."""
        noms = self.noms()
        gardees = self.protegees() if gardees is None else gardees
        vieilles = [n for n in noms if n not in gardees and maintenant.replace(tzinfo=None) - date_de(n) > garder]
        for nom in vieilles:
            self.effacer_copie(nom)
        utiles: set[str] = set()
        for nom in noms:
            if nom in vieilles:
                continue
            if not (fiche := self.fiche(nom)):
                log.error("%s : la fiche d'une copie ne se lit plus. Aucun fichier ne s'efface tant qu'elle est là.", self.nom)
                return len(vieilles), 0
            utiles.update(fiche["ids"])
        partis = [i for (i,) in self.index.execute("SELECT id FROM scelles") if i not in utiles]
        self.index.executemany("DELETE FROM scelles WHERE id = ?", ((i,) for i in partis))
        self.index.commit()
        for fichier in self.scelles.glob("*/*"):                # les copies gardées font foi, pas l'index
            if fichier.name.removesuffix(".abime") not in utiles:
                fichier.unlink(missing_ok=True)
        return len(vieilles), len(partis)

    def soigner(self, jour: int) -> dict:
        """Relit une part des fichiers rangés, et toutes les listes de noms. Un fichier abîmé ou illisible se redemande à la collecte
        suivante, s'il est encore en ligne. D'ici là rien ne s'efface : l'abîmé s'écarte, l'illisible reste en place, l'erreur peut passer."""
        relus = abimes = illisibles = 0
        for ident, taille, sha in self.index.execute("SELECT id, taille, sha FROM scelles").fetchall():
            if int(ident[:4], 16) % SOIN != jour % SOIN:
                continue
            relus += 1
            chemin = self.chemin(ident)
            etat = relire(chemin, sha)
            if etat == "illisible":                            # sa taille s'oublie, son empreinte non : il se redemande, et se relira
                illisibles += 1
                self.index.execute("UPDATE scelles SET taille = -1 WHERE id = ?", (ident,))
            elif etat:
                abimes += 1
                self.index.execute("DELETE FROM scelles WHERE id = ?", (ident,))
                if etat == "abimé":
                    chemin.replace(chemin.with_name(ident + ".abime"))
            elif taille < 0:                                   # l'erreur est passée
                self.index.execute("UPDATE scelles SET taille = ? WHERE id = ?", (chemin.stat().st_size, ident))
        self.index.commit()
        copies = []
        for nom in self.noms():
            fiche = self.fiche(nom)
            if not fiche or relire(self.copies / f"{nom}.sceau", fiche.get("sceau")):
                copies.append(nom)
        return {"relus": relus, "abimes": abimes, "illisibles": illisibles, "copies": copies}

    def poids(self) -> int:
        return int(self.index.execute("SELECT COALESCE(SUM(MAX(taille, 0)), 0) FROM scelles").fetchone()[0])


def relire(chemin: Path, sha: str | None) -> str | None:
    """None si l'empreinte est la bonne. Deux lectures avant de dire un fichier abîmé."""
    for _ in range(2):
        try:
            with open(chemin, "rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() == sha:
                    return None
        except FileNotFoundError:
            return "absent"
        except OSError:
            return "illisible"
    return "abimé"


def date_de(copie: str) -> datetime:
    return datetime.strptime(copie[:15], "%Y%m%dT%H%M%S")


def copie_valable(nom: str) -> bool:
    try:
        return bool(RE_COPIE.match(nom) and date_de(nom))
    except ValueError:
        return False


# ---------------------------------------------------------------- lecture d'une copie, avec les douze mots

class Lecteur(io.RawIOBase):
    """Un fichier scellé, lu comme un fichier ordinaire."""

    def __init__(self, morceaux: Iterator[bytes]) -> None:
        self.morceaux, self.reste = morceaux, b""

    def readable(self) -> bool:
        return True

    def readinto(self, tampon) -> int:
        while not self.reste:
            suivant = next(self.morceaux, None)
            if suivant is None:
                return 0
            self.reste = suivant
        n = min(len(tampon), len(self.reste))
        tampon[:n], self.reste = self.reste[:n], self.reste[n:]
        return n


def lire_manifeste(magasin: Magasin, nom: str, privee) -> list[dict]:
    """Le nom, la date et l'empreinte de chaque fichier d'une copie."""
    with open(magasin.copies / f"{nom}.sceau", "rb") as f:
        scelle = b"".join(sceau.ouvrir(f, privee))
    detendu = zlib.decompressobj(31)
    clair = detendu.decompress(scelle, LISTE_MAX)
    if not detendu.eof:
        raise sceau.SceauFaux("la liste des fichiers est coupée, ou démesurée")
    lignes = [json.loads(x) for x in clair.split(b"\n") if x]            # une ligne finit par un saut de ligne, et par rien d'autre
    if len(lignes) < 2 or "v" not in lignes[0] or not lignes[-1].get("fin"):
        raise sceau.SceauFaux("la liste des fichiers est coupée")
    for x in lignes[1:-1]:
        x["c"] = os.fsencode(x["c"]) if "c" in x else base64.b64decode(x["c64"])
        if not x["c"] or x["c"].startswith(b"/") or b".." in x["c"].split(b"/"):
            raise sceau.SceauFaux("un nom de fichier sort du compte")       # un serveur piraté ne choisit pas où ses fichiers se rangent
    return lignes[1:-1]


def base_saine(contenu: bytes) -> bool:
    base = sqlite3.connect(":memory:")
    try:
        base.deserialize(contenu)
        return base.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    except sqlite3.Error:
        return False
    finally:
        base.close()


def verifier(magasin: Magasin, x: dict, privee, base: bool = False) -> bool:
    """Ouvre un fichier d'un bout à l'autre et compare son contenu à l'empreinte prise sur le serveur."""
    somme, octets, garde = hashlib.sha256(), 0, []
    try:
        with open(magasin.chemin(x["i"]), "rb") as f:
            for morceau in sceau.ouvrir(f, privee):
                somme.update(morceau)
                octets += len(morceau)
                if base:
                    garde.append(morceau)
    except ILLISIBLE:                                          # absent, abîmé, ou un disque qui ne lit plus
        return False
    return somme.hexdigest() == x["h"] and octets == x["t"] and (not base or base_saine(b"".join(garde)))


def controler(magasin: Magasin, nom: str, privee, avancer: Callable[[int, int], None]) -> dict:
    """Ouvre chaque fichier d'une copie, sans rien écrire sur le disque. Le bilan n'a que des nombres : aucun nom de fichier n'en sort."""
    lignes = lire_manifeste(magasin, nom, privee)
    fichiers = [x for x in lignes if "i" in x]
    absents = set((magasin.fiche(nom) or {}).get("absents") or [])
    bilan = {"copie": nom, "fichiers": 0, "octets": 0, "bases": 0, "erreurs": 0,
             "manquants": sum(x["g"] in "xz" for x in lignes) + sum(x["i"] in absents for x in fichiers)}
    vus: dict[str, bool] = {}
    for rang, x in enumerate(fichiers, 1):
        avancer(rang, len(fichiers))
        if x["i"] in absents:
            continue
        if x["i"] not in vus:
            vus[x["i"]] = verifier(magasin, x, privee, base=x["g"] == "b")
        if vus[x["i"]]:
            bilan["fichiers"] += 1
            bilan["octets"] += x["t"]
            bilan["bases"] += x["g"] == "b"
        else:
            bilan["erreurs"] += 1
    return bilan


def extraire(magasin: Magasin, lignes: list[dict], privee, dossier: bytes, sortie: BinaryIO) -> tuple[int, int]:
    """Une archive .tar.gz d'une copie, ou d'un de ses dossiers. Un fichier qui ne se lit pas n'arrête rien : il est nommé dans le
    bilan, toujours le dernier fichier de l'archive. Une archive sans ce bilan a été coupée."""
    repris, rates = 0, []
    with tarfile.open(fileobj=sortie, mode="w|gz", format=tarfile.PAX_FORMAT, compresslevel=1) as archive:
        for x in lignes:
            if dossier and x["c"] != dossier and not x["c"].startswith(dossier + b"/"):
                continue
            fiche = tarfile.TarInfo(os.fsdecode(x["c"]))
            fiche.mode, fiche.mtime = x["o"], x["m"]
            if x["g"] == "d":
                fiche.type = tarfile.DIRTYPE
                archive.addfile(fiche)
            elif x["g"] == "l":
                fiche.type, fiche.linkname = tarfile.SYMTYPE, os.fsdecode(base64.b64decode(x["l64"]))
                archive.addfile(fiche)
            elif "i" in x and verifier(magasin, x, privee):     # une lecture pour vérifier, une pour écrire
                with open(magasin.chemin(x["i"]), "rb") as f:
                    fiche.size = x["t"]
                    archive.addfile(fiche, io.BufferedReader(Lecteur(sceau.ouvrir(f, privee)), 1 << 20))
                repris += 1
            else:
                rates.append(x["c"])
        texte = f"Fichiers repris : {repris}\nFichiers manquants : {len(rates)}\n".encode() + b"".join(b"\n" + n for n in rates) + b"\n"
        fiche = tarfile.TarInfo(BILAN)
        fiche.size, fiche.mtime = len(texte), int(time.time())
        archive.addfile(fiche, io.BytesIO(texte))
    return repris, len(rates)


# ---------------------------------------------------------------- l'app

class Memoire(logging.Handler):
    """Garde les dernières lignes du journal, pour le capteur et pour la page."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lignes: collections.deque[str] = collections.deque(maxlen=40)
        self.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%d/%m %H:%M"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lignes.append(self.format(record)[:220])


class Grenier:
    def __init__(self, memoire: Memoire | None = None, horloge: Callable[[], datetime] = utc) -> None:
        self.memoire, self.horloge = memoire or Memoire(), horloge
        self.telephone = Telephone()
        self.occupe = threading.Lock()                        # une collecte, un contrôle ou une extraction à la fois
        self.sauver_verrou = threading.Lock()
        self.travail: dict | None = None                      # ce qui se fait en ce moment, pour la page et le capteur
        self.file: queue.Queue = queue.Queue()
        self.d: dict = {"secret": None, "cle": None, "sources": {}, "controle": None, "alerte": None, "soin": None}
        self.lire_etat()
        if not self.d["secret"]:
            self.d["secret"] = secrets.token_hex(32)
            self.sauver()
        self.reglages, self.reglages_lus = lire_reglages(), self.horloge()
        self.fuseau, self.fuseau_lu = None, None
        self.publie: tuple | None = None

    def lire_etat(self) -> None:
        """Deux exemplaires : si l'un s'abîme, l'autre a tout. Un fichier qui ne se lit pas un instant n'est pas un fichier abîmé : la clé et
        le mot de passe de l'app sont dedans, on insiste, et on s'arrête plutôt que d'en refaire."""
        for reste in range(5, -1, -1):
            muet = None
            for chemin in (ETAT, ETAT_DOUBLE):
                try:
                    lu = json.loads(chemin.read_text(encoding="utf-8"))
                    self.d.update({k: v for k, v in lu.items() if k in self.d})
                    return
                except FileNotFoundError:
                    continue
                except (ValueError, AttributeError):
                    log.error("L'état de l'app est abîmé dans %s.", chemin.name)
                    chemin.replace(ETAT_ABIME)
                except OSError as err:
                    muet = err
            if muet is None:
                return
            log.error("Le disque de l'appareil ne rend pas l'état de l'app (%s).", type(muet).__name__)
            if reste:
                time.sleep(5 * PATIENCE)
        self.telephone.prevenir("L'app n'arrive plus à relire son état. Elle s'est arrêtée sans rien changer : plus rien ne se copie.")
        raise SystemExit("État illisible : l'app s'arrête sans rien changer.")

    def sauver(self) -> None:
        with self.sauver_verrou:
            ecrire_json(ETAT_DOUBLE, self.d)
            ecrire_json(ETAT, self.d)

    def cle_perdue(self) -> bool:
        """Plus de clé alors que des copies sont là : l'app ne copie plus rien, et ne doit pas se taire. Les douze mots la redonnent."""
        return not self.d["cle"] and (ETAT_ABIME.exists() or any(GRENIER.glob("*/copies/*.json.gz")))

    # -- la clé et les jetons

    @property
    def publique(self) -> bytes | None:
        return base64.urlsafe_b64decode(self.d["cle"]["publique"] + "=") if self.d["cle"] else None

    def garder_cle(self, publique: bytes) -> None:
        self.d["cle"] = {"publique": base64.urlsafe_b64encode(publique).decode().rstrip("="),
                         "empreinte": sceau.empreinte(publique), "creee": iso(self.horloge())}
        self.d["controle"] = None
        for e in list(self.d["sources"].values()):             # rien n'a encore été fermé, ni ouvert, avec cette clé-là
            e.pop("premiere", None), e.pop("ouverte", None)
        self.sauver()
        ETAT_ABIME.unlink(missing_ok=True)
        log.info("Clé en place. L'app ne garde que sa moitié publique.")

    def jeton(self, adresse: str) -> str:
        """Le mot de passe de l'app auprès d'un serveur, qui n'en connaît que l'empreinte (attribut du capteur)."""
        secret = hmac.new(bytes.fromhex(self.d["secret"]), b"jeton " + adresse.encode(), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(secret).decode().rstrip("=")

    def empreinte_jeton(self, adresse: str) -> str:
        return hashlib.sha256(self.jeton(adresse).encode()).hexdigest()

    # -- temps

    def heure_locale(self, maintenant: datetime) -> datetime:
        if self.fuseau is None or self.fuseau_lu is None or maintenant - self.fuseau_lu > timedelta(hours=6):
            code, config = appeler("GET", f"{HA_URL}/config")
            nom = (config.get("time_zone") if code == 200 and isinstance(config, dict) else None) or os.environ.get("TZ")
            if nom:
                try:
                    self.fuseau, self.fuseau_lu = ZoneInfo(nom), maintenant
                except (ZoneInfoNotFoundError, ValueError):
                    log.error("Fuseau horaire inconnu : %s", nom)
        return maintenant.astimezone(self.fuseau or timezone.utc)

    def relire_reglages(self, force: bool = False) -> None:
        maintenant = self.horloge()
        if force or maintenant - self.reglages_lus > timedelta(seconds=60):
            self.reglages, self.reglages_lus = lire_reglages(), maintenant

    # -- collecte

    def source(self, nom: str) -> dict:
        return self.d["sources"].setdefault(nom, {"depuis": iso(self.horloge()), "reussite": None, "erreur": None, "essai": None, "essais": 0})

    def photographier(self, serveur: Serveur) -> dict:
        bilan = serveur.json(quoi="ouvrir")
        tours = 0
        while bilan["etat"] == "encours":
            tours += 1
            if tours > 400:
                raise Echec("le serveur n'en finit pas de lire ses fichiers")
            self.dire(etape="lecture sur le serveur", reste=entier(bilan.get("reste")))
            bilan = serveur.json(quoi="avancer", photo=bilan["photo"])
        if bilan["etat"] != "pret" or not RE_PHOTO.match(str(bilan.get("photo"))):
            raise Echec("réponse inattendue du serveur")
        return bilan_propre(bilan)

    @staticmethod
    def eprouver(serveur: Serveur) -> None:
        """Le serveur chiffre un texte connu pour une clé d'un instant, et l'app l'ouvre : une mise à jour qui changerait
        le chiffrement se voit la nuit même, sans les douze mots."""
        privee = sceau.cle_d_un_instant()
        scelle = serveur.octets(limite=4 << 20, quoi="essai", cle=base64.urlsafe_b64encode(sceau.point(privee)).decode().rstrip("="))
        try:
            clair = b"".join(sceau.ouvrir(io.BytesIO(scelle), privee))
        except ILLISIBLE:
            clair = b""
        if clair != (b"grenier" * (sceau.MORCEAU // 7 + 1))[:sceau.MORCEAU + 3]:
            raise Echec("ce que le serveur chiffre ne s'ouvre plus")

    def liste(self, serveur: Serveur, photo: str, attendus: int) -> list[tuple[int, str, int]]:
        if not 0 < attendus <= FICHIERS_MAX:
            raise Echec(f"le serveur annonce {attendus} fichiers")
        lignes: list[tuple[int, str, int]] = []
        while len(lignes) < attendus:
            page = serveur.json(quoi="liste", photo=photo, apres=lignes[-1][0] if lignes else 0)["lignes"]
            if not page:
                break
            for n, ident, taille in page:
                if not isinstance(n, int) or not RE_ID.match(str(ident)) or not isinstance(taille, int) or not 85 <= taille < 1 << 45 \
                        or n <= (lignes[-1][0] if lignes else 0) or len(lignes) == attendus:
                    raise Echec("liste mal formée")
                lignes.append((n, ident, taille))
        if len(lignes) != attendus:
            raise Echec(f"liste incomplète ({len(lignes)} fichiers sur {attendus})")
        return lignes

    def prendre(self, serveur: Serveur, photo: str, manquants: dict[str, tuple[list[int], int]], magasin: Magasin) -> set[str]:
        """Télécharge ce qui manque, par lots. manquants : pour chaque contenu, les numéros des fichiers qui le portent, et sa taille.
        Rend les contenus que le serveur ne peut plus donner tels quels (changés entre-temps)."""
        absents: set[str] = set()
        derniere_chance: set[str] = set()
        total, fait, echecs, abandons, large = sum(t for _, t in manquants.values()), 0, 0, 0, LOT_FICHIERS
        while manquants:
            lot: dict[int, tuple[str, int]] = {}
            octets = 0
            for ident, (numeros, taille) in manquants.items():
                if lot and (len(lot) >= large or octets + taille > LOT_OCTETS):
                    break
                lot[numeros[0]] = (ident, taille)
                octets += taille
            avance, raison = False, "réponse coupée"
            try:
                with serveur.ouvrir(DELAI + octets / DEBIT_MIN, quoi="lot", photo=photo, n=en_plages(sorted(lot))) as reponse:
                    if not reponse.headers.get("Content-Type", "").startswith("application/octet-stream"):
                        raise Bancale("ce n'est pas un lot")
                    while tete := sceau.lire_exact(reponse, 16):
                        if len(tete) < 16:
                            break
                        n, statut, taille = struct.unpack(">IIQ", tete)
                        if n not in lot or (statut == 0 and taille != lot[n][1]):
                            raise Bancale("cadre inattendu")
                        if statut == 0:
                            bon = self.recevoir(reponse, lot[n][0], taille, magasin)
                        else:
                            bon = False
                            sceau.lire_exact(reponse, 1)
                        ident, taille = lot.pop(n)
                        avance = True
                        numeros = manquants[ident][0]
                        if bon or len(numeros) == 1:
                            del manquants[ident]
                            fait += taille
                            if not bon:
                                absents.add(ident)
                        else:
                            numeros.pop(0)                     # celui-là a bougé : un autre fichier porte peut-être encore ce contenu
                        self.dire(etape="téléchargement", fait=fait, total=total)
            except urllib.error.HTTPError as err:
                raison = f"code {err.code}"
                if err.code == 410:
                    raise Perdue("le serveur a oublié la photo en cours") from err
            except (OSError, http.client.HTTPException, ValueError) as err:
                raison = dire_erreur(err)
            finally:
                magasin.index.commit()
            if avance:
                echecs, large = 0, min(LOT_FICHIERS, large * 2)
                continue
            # Rien n'est passé : on attend, puis on redemande moins à la fois, jusqu'à isoler le fichier qui bloque.
            echecs, large = echecs + 1, max(1, large // 8)
            if echecs <= len(Serveur.ATTENTES):
                time.sleep(Serveur.ATTENTES[echecs - 1] * PATIENCE)
                continue
            serveur.json(quoi="avancer", photo=photo)          # en panne, il arrête tout ici ; debout, c'est ce fichier-là qui ne passe pas
            ident, taille = next(iter(lot.values()))
            if ident not in derniere_chance:                   # sauf si le réseau vient de revenir : un essai de plus pour en être sûr
                derniere_chance.add(ident)
                echecs = len(Serveur.ATTENTES)
                continue
            abandons, echecs = abandons + 1, 0
            if abandons > ABANDONS:
                raise Echec(f"téléchargement arrêté ({raison})")
            absents.add(ident)
            del manquants[ident]
            fait += taille
            log.warning("Un fichier de %s ne passe pas (%s) : il manquera à cette copie.", poids(taille), raison)
        return absents

    @staticmethod
    def recevoir(reponse, ident: str, taille: int, magasin: Magasin) -> bool:
        """Un fichier scellé, écrit à côté puis mis en place quand il est entier. Faux si le serveur dit que son contenu a bougé."""
        provisoire = magasin.chemin(ident).with_suffix(".tmp")
        provisoire.parent.mkdir(exist_ok=True)
        somme, reste, debut = hashlib.sha256(), taille, b""
        with open(provisoire, "wb") as f:
            while reste:
                lu = reponse.read(min(1 << 20, reste))
                if not lu:
                    raise Bancale("fichier coupé en route")
                debut = debut or lu[:4]
                somme.update(lu)
                f.write(lu)
                reste -= len(lu)
        if debut != sceau.MAGIE:
            raise Bancale("fichier non scellé")            # jamais de contenu en clair ici, même par erreur du serveur
        fin = sceau.lire_exact(reponse, 1)
        if len(fin) != 1:
            raise Bancale("fichier coupé en route")
        if fin != b"\1":
            provisoire.unlink(missing_ok=True)
            return False
        magasin.ranger(ident, provisoire, taille, somme.hexdigest())
        return True

    def collecter(self, nom: str, adresse: str) -> dict:
        debut = time.monotonic()
        serveur, magasin = Serveur(adresse, self.jeton(adresse)), Magasin(nom)
        try:
            bilan = self.photographier(serveur)
            photo = bilan["photo"]
            if bilan.get("cle") != self.d["cle"]["empreinte"]:
                raise Echec("le serveur chiffre avec une autre clé que celle de l'app")
            self.eprouver(serveur)
            lignes = self.liste(serveur, photo, bilan["fichiers"])
            noms = magasin.noms()
            derniere = next((f for n in reversed(noms) if (f := magasin.fiche(n))), None)
            magasin.adopter()
            connus, manquants = magasin.connus(), {}
            for n, ident, taille in lignes:
                if ident not in connus:                        # et rien d'autre : ce qui est rangé et entier ne se remplace pas, quoi que dise le serveur
                    manquants.setdefault(ident, ([], taille))[0].append(n)
            a_venir = sum(t for _, t in manquants.values())
            libre = shutil.disk_usage(GRENIER).free
            if libre - a_venir < PLACE_MIN:
                raise Echec(f"plus assez de place : {poids(libre)} libres, {poids(a_venir)} à recevoir")
            neufs = len(manquants)
            absents = self.prendre(serveur, photo, manquants, magasin)
            manifeste = serveur.octets(quoi="manifeste", photo=photo)
            if manifeste[:4] != sceau.MAGIE:
                raise Echec("liste des fichiers non scellée")
            perdus = sum(i in absents for _, i, _ in lignes)   # des fichiers, pas des contenus : dix photos identiques en font dix
            presents = magasin.connus()                        # tailles prises sur le disque : celles qu'annonce le serveur n'engagent que lui
            ids = sorted({i for _, i, _ in lignes if i in presents} - absents)
            fiche = {"le": iso(self.horloge()), "cle": bilan["cle"], "fichiers": len(lignes) - perdus, "octets": bilan["octets"],
                     "neufs": neufs, "absents": sorted(absents), "manquants": perdus + bilan["manquants"], "bases": bilan["bases"],
                     "trous": sorted({*bilan["trous"], *absents})[:TROUS_MAX], "commandes_ratees": bilan["commandes_ratees"],
                     "ids": ids, "tailles": [presents[i] for i in ids]}
            fiche["incomplet"] = self.manques(nom, bilan, fiche, magasin, derniere)
            copie = magasin.nom_neuf(self.horloge())
            magasin.ajouter_copie(copie, fiche, manifeste)
            try:
                serveur.json(quoi="fermer", photo=photo)
            except Echec:
                pass                                          # la copie est rangée ; le serveur fera son ménage à la prochaine
            fiche.update(copie=copie, recu=a_venir, duree=round(time.monotonic() - debut), dossiers=bilan["dossiers"], moteur=bilan["moteur"])
            return fiche
        finally:
            magasin.fermer()

    def manques(self, nom: str, bilan: dict, fiche: dict, magasin: Magasin, derniere: dict | None) -> dict[str, str]:
        """Pourquoi cette copie ne vaut pas une bonne : une sorte et une phrase par raison, rien si tout va. Un fichier occupé une nuit
        n'en fait pas partie : ce qui compte, c'est ce qui manque à chaque fois, ce qu'on ne sait pas compter, et ce qui a fondu."""
        accepte, avant = self.source(nom).get("accepte") or {}, derniere or {}
        raisons = {phrase: phrase for phrase in map(dire_a_revoir, bilan["a_revoir"])}
        if n := bilan["dossiers_illisibles"]:
            raisons["dossiers"] = f"{n} dossiers du serveur ne se lisent pas" if n > 1 else "un dossier du serveur ne se lit pas"
        if n := len(set(fiche["trous"]) & set(avant.get("trous") or []) - set(accepte.get("trous") or [])):
            raisons["memes"] = f"{n} fichiers manquent à chaque copie" if n > 1 else "un même fichier manque à chaque copie"
        if set(fiche["commandes_ratees"]) & set(avant.get("commandes_ratees") or []) - set(accepte.get("commandes") or []):
            raisons["commandes"] = "des réglages du compte ne se relèvent pas"
        if fondu := self.fondu(fiche, magasin, accepte, avant.get("repere")):
            raisons["fonte"], fiche["repere"] = fondu
        return raisons

    def fondu(self, fiche: dict, magasin: Magasin, accepte: dict, tenu: str | None) -> tuple[str, str] | None:
        """Ce qui a fondu, et la copie qui le montre. Deux repères : la dernière bonne, pour ce qui part d'un coup, et la plus ancienne bonne
        du mois, pour ce qui part un peu chaque nuit. Une fois que c'est dit, un seul : la copie qui l'a montré, tant que ce n'est ni revenu
        ni dit normal. Rien d'antérieur à la copie qu'on a dite normale ne compte plus."""
        voulue, mois = str(accepte.get("copie") or ""), self.horloge().replace(tzinfo=None) - MOIS
        noms = [n for n in magasin.noms() if n >= voulue]

        def bonne(ordre: Iterable[str]) -> str | None:
            return next((n for n in ordre if (f := magasin.fiche(n)) and (n == voulue or "fonte" not in f["incomplet"])), None)

        def depuis(nom: str | None, seuil: float) -> tuple[str, str] | None:
            quoi = nom and self.fonte(fiche, magasin.fiche(nom), seuil, f"le {self.heure_locale(date_de(nom).replace(tzinfo=timezone.utc)):%d/%m}")
            return (quoi, nom) if quoi else None

        if tenu in noms and magasin.fiche(tenu):               # les copies d'après sont entamées : elles diraient fondu ce qui vient de revenir
            return depuis(tenu, 1 / 2)
        return depuis(bonne(reversed(noms)), 1 / 2) or depuis(bonne(n for n in noms if date_de(n) > mois), 4 / 5)

    @staticmethod
    def fonte(fiche: dict, reference: dict | None, seuil: float, quand: str) -> str | None:
        """Plus d'un tiers des fichiers partis, ou trop de contenus remplacés, même si aucun ne manque."""
        if not reference:
            return None
        attendu, contenus = reference["fichiers"], set(reference["ids"])
        changes = len(contenus - set(fiche["ids"])) if reference["cle"] == fiche["cle"] else 0     # une autre clé donne d'autres noms à tout
        if fiche["fichiers"] < attendu * 2 / 3 and attendu - fiche["fichiers"] >= 10:
            return f"{fiche['fichiers']} fichiers, contre {attendu} {quand}"
        if changes > len(contenus) * (seuil if len(contenus) >= 60 else 0.9) and changes >= 5:    # une petite source refaite presque à neuf n'a rien d'anormal
            return f"{changes} fichiers sur {len(contenus)} ont changé ou disparu depuis {quand}"
        return None

    def accepter(self, nom: str, copie: str) -> bool:
        """« C'est normal » : la copie qu'on a sous les yeux, et elle seule, devient la référence. Les anciennes que la garde retenait
        restent encore un tour entier (retenir) : un clic de trop se rattrape. Un dossier illisible ne s'accepte pas, il se corrige."""
        e, magasin = self.source(nom), Magasin(nom)
        noms = magasin.noms()
        fiche = magasin.fiche(copie) if noms and noms[-1] == copie else None
        if not fiche:
            return False
        e["accepte"] = {"copie": copie, "trous": fiche["trous"], "commandes": fiche["commandes_ratees"]}
        self.sauver()
        log.info("%s : les manques de la dernière copie sont acceptés.", nom)
        return True

    def retenir(self, nom: str, magasin: Magasin, maintenant: datetime) -> set[str]:
        """Les copies que l'âge n'efface pas cette nuit. Celles qu'un défaut retenait restent encore un tour entier quand il cesse, par un
        clic ou de lui-même : une réparation à moitié faite, ou un pirate qui en remet juste assez, n'efface rien aussitôt."""
        e, gardees, reste = self.source(nom), magasin.protegees(), iso(maintenant + timedelta(days=self.reglages["garder_jours"]))
        e["retenues"] = {n: fin for n, fin in (e.get("retenues") or {}).items() if fin > iso(maintenant)} \
            | {n: reste for n in gardees - set(magasin.noms()[-COPIES_MIN:])}
        return gardees | set(e["retenues"]) | self.prouvee(nom, maintenant)

    def prouvee(self, nom: str, maintenant: datetime) -> set[str]:
        """La dernière copie ouverte pour de bon par un essai. Elle reste jusqu'au suivant, ou jusqu'à ce que le rappel soit passé depuis
        longtemps : si le serveur s'est mis à envoyer n'importe quoi sans que rien ne le montre, celle-là s'ouvre encore."""
        copie = str((self.source(nom).get("ouverte") or {}).get("copie"))
        duree = timedelta(days=self.reglages["essai_jours"] + self.reglages["garder_jours"])
        return {copie} if copie_valable(copie) and maintenant.replace(tzinfo=None) - date_de(copie) < duree else set()

    def dire(self, **quoi) -> None:
        if self.travail is not None:
            self.travail = {**self.travail, **quoi}

    def passer(self, noms: list[str] | None = None) -> None:
        """Collecte les sources demandées (toutes par défaut), puis fait tourner et relit une part du grenier."""
        with self.occupe:
            for s in self.reglages["sources"]:
                if (noms is not None and s["nom"] not in noms) or not RE_NOM.match(s["nom"]) or not adresse_valide(s["adresse"]):
                    continue
                e = self.source(s["nom"])
                maintenant = self.horloge()
                jour = self.heure_locale(maintenant).date().isoformat()
                e["essais"] = e["essais"] + 1 if e.get("jour_essai") == jour else 1
                e["jour_essai"], e["essai"] = jour, iso(maintenant)
                self.travail = {"quoi": "collecte", "source": s["nom"], "depuis": iso(maintenant)}
                try:
                    try:
                        fiche = self.collecter(s["nom"], s["adresse"])
                    except Perdue:
                        fiche = self.collecter(s["nom"], s["adresse"])
                    e.update(reussite=fiche["le"], copie=fiche["copie"], essais=0, incomplet=fiche["incomplet"], premiere=e.get("premiere") or fiche["le"],
                             derniere={k: v for k, v in fiche.items() if k not in ("ids", "tailles", "absents", "trous", "incomplet", "copie", "repere")})
                    log.info("%s : copie faite, %d fichiers (%s), %d nouveaux (%s reçus) en %d s%s.", s["nom"], fiche["fichiers"],
                             poids(fiche["octets"]), fiche["neufs"], poids(fiche["recu"]), fiche["duree"],
                             f", {fiche['manquants']} manquent" if fiche["manquants"] else "")
                    if fiche["incomplet"]:
                        log.error("%s : copie incomplète, %s.", s["nom"], " ; ".join(fiche["incomplet"].values()))
                    self.entretenir(s["nom"], maintenant)
                    e.update(erreur=None, erreur_depuis=None)
                except Echec as err:
                    e["erreur"] = str(err)
                    log.error("%s : pas de copie, %s.", s["nom"], err)
                except Exception as err:  # noqa: BLE001 - une source en panne n'arrête ni les autres ni l'app
                    e["erreur"] = f"défaut de l'app ({type(err).__name__})"
                    log.exception("%s : pas de copie", s["nom"])
                finally:
                    if e["erreur"] and not e.get("erreur_depuis"):
                        e["erreur_depuis"] = iso(maintenant)
                    self.travail = None
                    self.sauver()
            if noms is None:
                self.menage()

    def entretenir(self, nom: str, maintenant: datetime) -> None:
        magasin, e = Magasin(nom), self.d["sources"][nom]
        try:
            magasin.tourner(timedelta(days=self.reglages["garder_jours"]), maintenant, self.retenir(nom, magasin, maintenant))
            soin = magasin.soigner(maintenant.toordinal())
            nouvelles = set(soin["copies"]) - set(e.get("copies_abimees") or [])
            e.update(copies=len(magasin.noms()), poids=magasin.poids(), copies_abimees=soin["copies"])
        finally:
            magasin.fermer()
        if soin["abimes"] or soin["illisibles"] or nouvelles:
            quoi = [f"{n} {un if n == 1 else des}" for n, un, des in (
                (soin["abimes"], "fichier abîmé", "fichiers abîmés"), (soin["illisibles"], "fichier illisible", "fichiers illisibles"),
                (len(nouvelles), "liste de fichiers abîmée", "listes de fichiers abîmées")) if n]
            self.d["soin"] = {"le": iso(maintenant), "quoi": f"{nom} : {', '.join(quoi)}"}
            log.error("Disque de l'appareil, %s. La prochaine copie reprend ce qui est encore en ligne.", self.d["soin"]["quoi"])
        elif self.d["soin"] and maintenant - lire_date(self.d["soin"]["le"]) > timedelta(days=SOIN):
            self.d["soin"] = None                              # tout a été relu depuis, sans rien trouver d'autre

    def menage(self) -> None:
        """Une source retirée des réglages vieillit comme les autres, puis disparaît tout entière."""
        noms = {s["nom"] for s in self.reglages["sources"]}
        for dossier in GRENIER.iterdir() if GRENIER.is_dir() else []:
            if not dossier.is_dir() or dossier.name in noms or not RE_NOM.match(dossier.name):
                continue
            magasin = Magasin(dossier.name)
            try:
                magasin.tourner(timedelta(days=self.reglages["garder_jours"]), self.horloge(), set())
                vide = not magasin.noms()
            finally:
                magasin.fermer()
            if vide:
                shutil.rmtree(dossier, ignore_errors=True)
                self.d["sources"].pop(dossier.name, None)
                log.info("%s : source retirée des réglages, ses dernières copies sont effacées.", dossier.name)
                self.sauver()

    def inventaire(self) -> None:
        """Demande à chaque serveur ce qu'il a, sans rien télécharger : de quoi régler ce qu'il doit laisser de côté."""
        with self.occupe:
            for s in self.reglages["sources"]:
                if not adresse_valide(s["adresse"]):
                    continue
                self.travail = {"quoi": "inventaire", "source": s["nom"], "depuis": iso(self.horloge())}
                try:
                    serveur = Serveur(s["adresse"], self.jeton(s["adresse"]))
                    bilan = self.photographier(serveur)
                    serveur.json(quoi="fermer", photo=bilan["photo"])
                    self.source(s["nom"])["inventaire"] = {k: bilan[k] for k in ("fichiers", "octets", "manquants", "dossiers_illisibles", "bases", "dossiers", "commandes_ratees", "moteur", "cle")} | {
                        "a_revoir": [dire_a_revoir(x) for x in bilan["a_revoir"]], "le": iso(self.horloge())}
                    log.info("%s : inventaire fait, %d fichiers (%s).", s["nom"], bilan["fichiers"], poids(bilan["octets"]))
                except Echec as err:
                    self.source(s["nom"])["erreur"] = str(err)
                    log.error("%s : pas d'inventaire, %s.", s["nom"], err)
                finally:
                    self.travail = None
                    self.sauver()

    def controler(self, privee) -> None:
        """Ouvre pour de bon la dernière copie de chaque source. La clé ne vit que le temps de cet appel."""
        with self.occupe:
            empreinte = sceau.empreinte(sceau.point(privee))
            bilans = []
            for nom in sorted(p.name for p in GRENIER.iterdir() if p.is_dir()) if GRENIER.is_dir() else []:
                self.travail = {"quoi": "essai d'ouverture", "source": nom, "depuis": iso(self.horloge())}
                try:
                    magasin = Magasin(nom)
                    noms = magasin.noms()
                    miennes = [n for n in noms if (f := magasin.fiche(n)) and f["cle"] == empreinte]
                    if not miennes:
                        continue
                    bilan = {"source": nom, **controler(magasin, miennes[-1], privee, lambda fait, total: self.dire(fait=fait, total=total))}
                    if not magasin.fiche(noms[-1]):            # la toute dernière ne se lit plus : l'avant-dernière ne la remplace pas
                        bilan["erreurs"] += 1
                    bilans.append(bilan)
                    if not bilan["erreurs"] and nom in self.d["sources"]:
                        self.d["sources"][nom]["ouverte"] = {"le": iso(self.horloge()), "copie": bilan["copie"]}
                except Exception as err:  # noqa: BLE001 - quoi qu'il arrive, un verdict : jamais l'ancien à sa place
                    log.error("%s : copie illisible (%s).", nom, type(err).__name__)
                    bilans.append({"source": nom, "erreurs": 1})
                finally:
                    self.travail = None
            erreurs, manquants = (sum(b.get(k, 0) for b in bilans) for k in ("erreurs", "manquants"))
            self.d["controle"] = {"le": iso(self.horloge()), "sources": bilans, "reussi": bool(bilans) and not erreurs}
            self.sauver()
            log.info("Essai d'ouverture : %s.", "rien à ouvrir pour l'instant" if not bilans else
                     f"{sum(b.get('fichiers', 0) for b in bilans)} fichiers ouverts et vérifiés, {erreurs} en défaut, {manquants} manquants")

    # -- alerte et état

    def en_retard(self, maintenant: datetime) -> list[str]:
        if not self.d["cle"]:
            return []
        retards = []
        for s in self.reglages["sources"]:
            e = self.source(s["nom"])
            repere = max(filter(None, (lire_date(e.get("reussite") or ""), lire_date(e.get("depuis") or ""), lire_date(self.d["cle"]["creee"]))))
            if maintenant - repere > RETARD:
                retards.append(s["nom"])
        return retards

    def copies_sur_disque(self) -> dict[str, int | None]:
        """Combien de copies de chaque source, comptées sur le disque : lui seul fait foi. None quand il ne répond pas."""
        try:
            noms = {n for n in os.listdir(GRENIER) if RE_NOM.match(n)}
        except OSError:
            noms = set()
        compte: dict[str, int | None] = {}
        for nom in noms | {s["nom"] for s in self.reglages["sources"]}:
            try:
                compte[nom] = len({f.split(".")[0] for f in os.listdir(GRENIER / nom / "copies") if f.endswith(".json.gz")})
            except FileNotFoundError:
                compte[nom] = 0
            except OSError:
                compte[nom] = None
        return compte

    def relever_pertes(self) -> None:
        """Restaurer l'app depuis une sauvegarde de Home Assistant ramène son état, pas les copies : elle le voit, le dit, et recommence."""
        disque = self.copies_sur_disque()
        for s in self.reglages["sources"]:
            if self.source(s["nom"]).get("reussite") and disque[s["nom"]] == 0 and not self.occupe.locked() \
                    and self.copies_sur_disque()[s["nom"]] == 0:       # recompté : une première copie a pu finir à l'instant
                log.error("%s : les copies ne sont plus sur le disque.", s["nom"])
                maintenant = iso(self.horloge())
                self.d["sources"][s["nom"]] = {"depuis": maintenant, "reussite": None, "erreur": None, "essai": None, "essais": 0, "perdues": maintenant}
                self.d["controle"] = None
                self.sauver()

    def perdues(self, nom: str, maintenant: datetime) -> str | None:
        """Quand les copies de cette source ont disparu du disque. Cela se dit pendant une semaine, même si l'app en a refait une la nuit même."""
        le = lire_date(self.source(nom).get("perdues"))
        return iso(le) if le and maintenant - le < SEMAINE else None

    def motifs(self, maintenant: datetime) -> dict[str, str]:
        """Ce qui mérite de prévenir quelqu'un, chaque motif une seule fois."""
        if self.cle_perdue():
            return {"cle": "L'app a perdu sa clé et ne fait plus de copie. Ouvrir sa page et redonner les douze mots."}
        if not self.d["cle"]:
            return {}
        disque, noms = self.copies_sur_disque(), [s["nom"] for s in self.reglages["sources"]]
        en_retard = self.en_retard(maintenant)
        motifs = {f"retard {n}": f"{n} : pas de copie depuis plus d'un jour ({self.source(n).get('erreur') or 'aucun essai'})." for n in en_retard}
        for nom in noms:
            e = self.source(nom)
            if le := self.perdues(nom, maintenant):
                motifs[f"perdues {nom} {le}"] = f"{nom} : les copies d'avant ont disparu du disque de l'appareil. L'app repart de zéro."
            depuis = lire_date(e.get("erreur_depuis"))
            if nom not in en_retard and e.get("erreur") and depuis and maintenant - depuis > RETARD:
                motifs[f"erreur {nom}"] = f"{nom} : en erreur depuis plus d'un jour ({e['erreur']})."
            for sorte, raison in (e.get("incomplet") or {}).items():
                motifs[f"incomplet {nom} {sorte}"] = f"{nom} : copie incomplète, {raison}."
        for nom in sorted(n for n, combien in disque.items() if combien and n not in noms):
            motifs[f"retiree {nom}"] = f"{nom} n'est plus dans les réglages de l'app : ses copies s'arrêtent, et les anciennes s'effacent peu à peu."
        if self.d["soin"]:
            motifs[f"disque {self.d['soin']['le']}"] = f"Le disque de l'appareil a un défaut. {self.d['soin']['quoi']}."
        c = self.d["controle"]
        if c and c["sources"] and not c["reussi"]:
            motifs[f"rate {c['le']}"] = "Le dernier essai d'ouverture a trouvé des fichiers qui ne s'ouvrent pas. Le détail est sur la page de l'app."
        jamais, vieux = [], []
        for nom in (n for n in noms if disque.get(n) and self.reglages["essai_jours"]):
            premiere, bon = lire_date(self.source(nom).get("premiere")), lire_date((self.source(nom).get("ouverte") or {}).get("le"))
            if not bon and premiere and maintenant - premiere > SEMAINE:
                jamais.append(nom)
            elif bon and maintenant - bon > timedelta(days=self.reglages["essai_jours"]):
                vieux.append(nom)
        if jamais:
            motifs[f"premier essai {' '.join(jamais)}"] = f"{', '.join(jamais)} : les copies n'ont encore jamais été ouvertes. Un essai d'ouverture, sur la page de l'app, dit si elles sont bonnes."
        if vieux:
            motifs["essai"] = "Un essai d'ouverture est à refaire : lui seul dit si les copies s'ouvrent encore."
        return motifs

    def surveiller(self, maintenant: datetime) -> None:
        """Une alerte par motif, en journée ; elle s'efface du téléphone quand tout est revenu."""
        motifs = self.motifs(maintenant)
        dits = set((self.d["alerte"] or {}).get("motifs") or [])
        if set(motifs) - dits and 8 <= self.heure_locale(maintenant).hour < 21:
            if self.telephone.prevenir("\n".join(motifs.values())):
                self.d["alerte"] = {"le": iso(maintenant), "motifs": sorted(motifs)}
                self.sauver()
        elif not motifs and dits:
            self.telephone.lever()
            self.d["alerte"] = None
            self.sauver()
        elif dits - set(motifs):                               # un motif réglé peut revenir, et se redire
            self.d["alerte"]["motifs"] = sorted(dits & set(motifs))
            self.sauver()

    def situation(self, maintenant: datetime) -> str:
        if not self.d["cle"]:
            return "clé à redonner" if self.cle_perdue() else "clé à créer"
        if not self.reglages["sources"] or problemes(self.reglages):
            return "à régler"
        if self.en_retard(maintenant):
            return "en retard"
        if self.travail:
            return "au travail"
        sources = [self.source(s["nom"]) for s in self.reglages["sources"]]
        if any(e.get("erreur") for e in sources):
            return "dernier essai raté"
        if any(e.get("incomplet") for e in sources):
            return "copie incomplète"
        if any(not e.get("reussite") for e in sources):
            return "première copie à venir"
        return "à jour"

    def tableau(self) -> dict:
        maintenant, copies = self.horloge(), self.copies_sur_disque()
        disque = shutil.disk_usage(DATA)
        return {
            "version": VERSION, "situation": self.situation(maintenant), "cle": self.d["cle"], "heure": self.reglages["heure"],
            "garder_jours": self.reglages["garder_jours"], "essai_jours": self.reglages["essai_jours"], "problemes": problemes(self.reglages),
            "sources": [{"nom": s["nom"], "adresse": s["adresse"], "empreinte_jeton": self.empreinte_jeton(s["adresse"]),
                         **(e := self.source(s["nom"])), "copies": copies.get(s["nom"], 0), "incomplet": list((e.get("incomplet") or {}).values()),
                         "acceptable": bool(ACCEPTABLES & set(e.get("incomplet") or {})), "perdues": self.perdues(s["nom"], maintenant)} for s in self.reglages["sources"]],
            "place_libre": disque.free, "place_totale": disque.total, "controle": self.d["controle"], "travail": self.travail,
            "alerte": self.d["alerte"], "soin": self.d["soin"], "journal": list(self.memoire.lignes),
        }

    def publier(self) -> None:
        t = self.tableau()
        attributs = {**t, "sources": [resumer(s) for s in t["sources"]], "journal": t["journal"][-12:], "vu_le": iso(self.horloge().replace(minute=0, second=0)),
                     "place_libre": poids(t["place_libre"]), "place_totale": poids(t["place_totale"]),
                     "travail": {k: v for k, v in t["travail"].items() if k in ("quoi", "source", "depuis")} if t["travail"] else None,
                     "friendly_name": "Grenier", "icon": "mdi:home-roof"}
        empreinte = (t["situation"], json.dumps(attributs, sort_keys=True, ensure_ascii=False, default=str))
        if self.publie and empreinte == self.publie[0] and time.monotonic() - self.publie[1] < 600:
            return
        if appeler("POST", f"{HA_URL}/states/{CAPTEUR}", {"state": t["situation"], "attributes": attributs})[0] in (200, 201):
            self.publie = (empreinte, time.monotonic())

    # -- le rythme

    def dues(self, maintenant: datetime) -> list[str]:
        """Les sources à collecter maintenant : pas encore réussies depuis l'heure du jour, et pas essayées à l'instant."""
        if not self.d["cle"] or problemes(self.reglages):
            return []
        local = self.heure_locale(maintenant)
        heure, minute = (int(x) for x in self.reglages["heure"].split(":"))
        rendez_vous = local.replace(hour=heure, minute=minute, second=0, microsecond=0, fold=0).astimezone(timezone.utc)    # la nuit du changement d'heure aussi, une fois et une seule
        dues = []
        for s in self.reglages["sources"]:
            e = self.source(s["nom"])
            reussite, essai = lire_date(e.get("reussite") or ""), lire_date(e.get("essai") or "")
            presse = bool(e.get("perdues")) and not reussite   # ses copies viennent de disparaître : elle n'attend pas l'heure
            if reussite and reussite >= rendez_vous:
                continue
            if maintenant < rendez_vous and not presse:
                continue
            aujourd_hui = e.get("jour_essai") == local.date().isoformat() and essai and (essai >= rendez_vous or presse)
            if aujourd_hui and (maintenant - essai < REPRISE or e["essais"] >= ESSAIS_JOUR):
                continue
            dues.append(s["nom"])
        return dues

    def tour(self) -> None:
        while not self.file.empty():
            objet = self.file.get()
            enregistrer_reglages(objet)
            self.relire_reglages(force=True)
            commande = objet.get("commande")
            if commande == "collecter" and self.d["cle"]:
                self.passer([s["nom"] for s in self.reglages["sources"]])
            elif commande == "inventaire":
                self.inventaire()
            elif commande == "accepter" and objet.get("source") in {s["nom"] for s in self.reglages["sources"]} and self.accepter(objet["source"], str(objet.get("copie"))):
                self.passer([objet["source"]])
            elif commande is not None:
                log.warning("Commande sans effet : %s", str(commande)[:40])
        self.relire_reglages()
        self.relever_pertes()
        dues = self.dues(self.horloge())
        if dues:
            self.passer(None if len(dues) == len(self.reglages["sources"]) else dues)


def resumer(s: dict) -> dict:
    """Une source pour le capteur : Home Assistant ne garde pas plus de 16 Ko d'attributs."""
    s = {k: v for k, v in s.items() if k not in ("accepte", "retenues")}
    if s.get("derniere"):
        s["derniere"] = {**s["derniere"], "dossiers": dict(list(s["derniere"].get("dossiers", {}).items())[:12])}
    if s.get("inventaire") and (s.get("reussite") or "") > s["inventaire"]["le"]:
        del s["inventaire"]                                   # la copie faite depuis en dit autant
    elif s.get("inventaire"):
        s["inventaire"] = {**s["inventaire"], "dossiers": dict(list((s["inventaire"].get("dossiers") or {}).items())[:40])}
    return s


def en_plages(numeros: list[int]) -> str:
    """[1, 2, 3, 7] devient « 1-3,7 »."""
    plages: list[list[int]] = []
    for n in numeros:
        if plages and n == plages[-1][1] + 1:
            plages[-1][1] = n
        else:
            plages.append([n, n])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in plages)


def quitter_root() -> None:
    """Le dossier de l'app passe à un compte ordinaire, puis l'app aussi, sans retour possible. Un défaut trouvé un jour dans ce
    code ou dans Python ne donnerait alors aucun droit de plus que lire et écrire ici."""
    if os.geteuid() != 0:
        return
    try:
        if DATA.stat().st_uid != COMPTE:                       # la première fois ; le dossier lui-même en dernier, au cas où cela s'arrêterait en route
            for dossier, sous, noms in os.walk(DATA, topdown=False):
                for nom in (*sous, *noms):
                    os.chown(os.path.join(dossier, nom), COMPTE, COMPTE, follow_symlinks=False)
            os.chown(DATA, COMPTE, COMPTE)
        for fichier in (OPTIONS, ETAT, ETAT_DOUBLE):            # Home Assistant réécrit le premier à son nom à chaque démarrage ; les autres, si on les remet à la main
            if fichier.exists():
                os.chown(fichier, COMPTE, COMPTE, follow_symlinks=False)
        os.setgroups([])
        os.setgid(COMPTE)
        os.setuid(COMPTE)
    except OSError as err:
        log.warning("L'app reste sous le compte root (%s).", err)


def principal() -> None:
    os.umask(0o077)
    memoire = Memoire()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    logging.getLogger().addHandler(memoire)
    quitter_root()
    GRENIER.mkdir(parents=True, exist_ok=True)
    grenier = Grenier(memoire)
    log.info("Grenier %s : %s.", VERSION, grenier.situation(utc()))
    for probleme in problemes(grenier.reglages):
        log.warning("Réglage : %s.", probleme)

    import page                                               # noqa: PLC0415 - la page a besoin de ce module
    page.servir(grenier)
    arret = threading.Event()
    for signe in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signe, lambda *_: arret.set())
    threading.Thread(target=ecouter_entree, args=(grenier.file,), daemon=True).start()

    def rythme() -> None:
        while not arret.is_set():
            try:
                grenier.tour()
            except Exception:  # noqa: BLE001
                log.exception("Tour manqué")
            arret.wait(TICK)

    def vitrine() -> None:
        while not arret.is_set():
            try:
                grenier.surveiller(grenier.horloge())          # à part des copies : une copie qui s'éternise ne fait pas taire l'alerte
                grenier.publier()                              # après elle : une alerte en défaut fait taire le capteur, et cela se remarque
            except Exception:  # noqa: BLE001
                log.exception("Alerte ou capteur en défaut")
            arret.wait(TICK)

    threading.Thread(target=rythme, daemon=True).start()
    threading.Thread(target=vitrine, daemon=True).start()
    arret.wait()
    log.info("Arrêt.")


if __name__ == "__main__":
    sys.modules.setdefault("grenier", sys.modules["__main__"])
    principal()
