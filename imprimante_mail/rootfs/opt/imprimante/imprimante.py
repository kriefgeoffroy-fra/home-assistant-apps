#!/usr/bin/env python3
"""Imprimante par mail.

Relève une boîte mail dédiée et imprime ce que les expéditeurs autorisés y
envoient : PDF, documents bureautiques, photos, ou le texte du mail quand il
n'a pas de pièce jointe. Répond à l'expéditeur pour dire ce qui est parti.
"""

from __future__ import annotations

import codecs
import csv
import email
import email.policy
import email.utils
import grp
import html
import imaplib
import ipaddress
import json
import logging
import os
import queue
import re
import shutil
import signal
import smtplib
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

VERSION = "1.0.0"

DATA = Path(os.environ.get("IMPRIMANTE_DATA", "/data"))
OPTIONS = DATA / "options.json"
ETAT = DATA / "etat.json"
ATTENTE = DATA / "attente"
CUPS_RACINE = DATA / "cups"
MODELES = Path(__file__).resolve().parent
PROFIL_LO = Path(tempfile.gettempdir()) / "profil-libreoffice"

FILE = "imprimante"
MOT_CLE = "ImprimanteTraite"
INTERVALLE = int(os.environ.get("IMPRIMANTE_INTERVALLE", "20"))
SANS_TLS = os.environ.get("IMPRIMANTE_TEST_SANS_TLS") == "1"

DEFAUTS = {
    "serveur_mail": "",
    "adresse": "",
    "mot_de_passe": "",
    "expediteurs_autorises": [],
    "imprimante": "",
    "port_imap": 993,
    "port_smtp": 465,
    "verifier_dkim": True,
    "repondre": True,
    "conserver_jours": 7,
}

TYPES = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/pjpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/tiff": ".tif",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.oasis.opendocument.text": ".odt",
    "application/rtf": ".rtf",
    "text/rtf": ".rtf",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.oasis.opendocument.spreadsheet": ".ods",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.oasis.opendocument.presentation": ".odp",
}
EXT_PDF = {".pdf"}
EXT_IMAGES = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".heic", ".heif"}
EXT_BUREAU = {
    ".doc", ".docx", ".docm", ".odt", ".rtf", ".txt", ".html", ".htm",
    ".xls", ".xlsx", ".xlsm", ".ods", ".csv",
    ".ppt", ".pptx", ".pps", ".ppsx", ".odp",
}
EXT_IGNOREES = {".p7s", ".p7m", ".asc", ".sig", ".gpg", ".vcf", ".ics", ".eml"}
TYPES_IGNORES = {
    "application/pkcs7-signature", "application/x-pkcs7-signature",
    "application/pgp-signature", "application/pgp-keys", "text/calendar",
    "text/vcard", "text/x-vcard", "message/delivery-status",
}

MOIS_IMAP = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
MOIS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet",
           "août", "septembre", "octobre", "novembre", "décembre"]
JOURS_FR = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
ETATS_TRAVAIL = {"pending": 3, "pending-held": 4, "processing": 5, "processing-stopped": 6,
                 "canceled": 7, "aborted": 8, "completed": 9}

log = logging.getLogger("imprimante")


class Echec(Exception):
    """Un document qu'on ne peut pas imprimer, avec la raison à donner à l'expéditeur."""


class ErreurAuthentification(Exception):
    """La boîte mail refuse l'adresse ou le mot de passe."""


# ---------------------------------------------------------------- outils

def sans_accents(texte: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texte) if unicodedata.category(c) != "Mn")


def normaliser_adresse(adresse: str) -> str:
    """Met une adresse sous une forme comparable (Gmail ignore les points et le +suffixe)."""
    adresse = (adresse or "").strip().lower()
    local, _, domaine = adresse.partition("@")
    if domaine in ("gmail.com", "googlemail.com"):
        local = local.split("+", 1)[0].replace(".", "")
        domaine = "gmail.com"
    return f"{local}@{domaine}"


def ecrire_json(chemin: Path, donnees: dict) -> None:
    chemin.parent.mkdir(parents=True, exist_ok=True)
    temporaire = chemin.with_name(f".{chemin.name}.{os.getpid()}")
    temporaire.write_text(json.dumps(donnees, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(temporaire, 0o600)
    os.replace(temporaire, chemin)


def lancer(commande: list[str], delai: float = 120, env: dict | None = None) -> subprocess.CompletedProcess:
    """Lance une commande ; au-delà du délai, tue tout son groupe de processus."""
    proc = subprocess.Popen(commande, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=env, start_new_session=True)
    try:
        sortie, erreurs = proc.communicate(timeout=delai)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        raise
    return subprocess.CompletedProcess(commande, proc.returncode, sortie, erreurs)


def decouper_hote(valeur: str) -> tuple[str, int]:
    valeur = (valeur or "").strip()
    if valeur.count(":") == 1:
        hote, port = valeur.split(":")
        if port.isdigit():
            return hote, int(port)
    return valeur, 631


def port_ouvert(hote: str, port: int, delai: float = 2.0) -> bool:
    try:
        with socket.create_connection((hote, port), timeout=delai):
            return True
    except OSError:
        return False


def date_en_francais(valeur) -> str:
    try:
        d = email.utils.parsedate_to_datetime(str(valeur))
        if d.tzinfo is not None:
            d = d.astimezone()
    except (TypeError, ValueError):
        return str(valeur or "")
    return f"{JOURS_FR[d.weekday()]} {d.day} {MOIS_FR[d.month - 1]} {d.year} à {d:%H:%M}"


# ---------------------------------------------------------------- réglages

def lire_reglages() -> dict:
    reglages = dict(DEFAUTS)
    try:
        donnees = json.loads(OPTIONS.read_text(encoding="utf-8"))
        reglages.update({k: v for k, v in donnees.items() if k in DEFAUTS and v is not None})
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as err:
        log.error("Réglages illisibles : %s", err)
    reglages["expediteurs_autorises"] = [str(a).strip() for a in reglages.get("expediteurs_autorises") or []
                                         if str(a).strip()]
    return reglages


def reglages_complets(r: dict) -> bool:
    return all((r["serveur_mail"], r["adresse"], r["mot_de_passe"], r["expediteurs_autorises"], r["imprimante"]))


def supervisor(methode: str, chemin: str, corps: dict | None = None):
    """Appelle l'API du Supervisor de Home Assistant (absente hors de Home Assistant)."""
    jeton = os.environ.get("SUPERVISOR_TOKEN")
    if not jeton:
        return None
    donnees = json.dumps(corps).encode() if corps is not None else None
    requete = urllib.request.Request(f"http://supervisor{chemin}", data=donnees, method=methode,
                                     headers={"Authorization": f"Bearer {jeton}",
                                              "Content-Type": "application/json"})
    with urllib.request.urlopen(requete, timeout=20) as reponse:
        return json.loads(reponse.read() or b"{}")


def enregistrer_reglages(nouveaux: dict) -> dict:
    """Range les réglages reçus par l'entrée standard, puis les confie à Home Assistant."""
    reglages = lire_reglages()
    for cle, valeur in nouveaux.items():
        if cle in DEFAUTS:
            reglages[cle] = valeur
        else:
            log.warning("Réglage inconnu ignoré : %s", cle)
    reglages["expediteurs_autorises"] = [str(a).strip() for a in reglages.get("expediteurs_autorises") or []
                                         if str(a).strip()]
    ecrire_json(OPTIONS, reglages)
    recus = ", ".join(sorted(k for k in nouveaux if k in DEFAUTS))
    log.info("Réglages reçus : %s.", recus or "aucun")
    try:
        if supervisor("POST", "/addons/self/options", {"options": reglages}) is not None:
            log.info("Réglages enregistrés dans Home Assistant.")
    except Exception as err:  # noqa: BLE001
        log.warning("Home Assistant n'a pas enregistré les réglages (%s) ; ils servent quand même "
                    "jusqu'au prochain redémarrage de l'app.", err)
    return reglages


def ecouter_entree(file_reglages: queue.Queue) -> None:
    """Lit les réglages envoyés sur l'entrée standard (action hassio.app_stdin), en JSON."""
    decodeur = codecs.getincrementaldecoder("utf-8")("replace")
    analyseur = json.JSONDecoder()
    tampon = ""
    while True:
        try:
            morceau = os.read(0, 65536)
        except OSError:
            return
        if not morceau:
            return
        tampon += decodeur.decode(morceau)
        while True:
            tampon = tampon.lstrip()
            if not tampon:
                break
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
                file_reglages.put(objet)


# ---------------------------------------------------------------- état

class Etat:
    def __init__(self) -> None:
        self.d = {"uuid": None, "hote": None, "configuree": None, "suivis": {}, "nettoyage": None}
        try:
            self.d.update(json.loads(ETAT.read_text(encoding="utf-8")))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as err:
            log.warning("État illisible, je repars de zéro : %s", err)

    def sauver(self) -> None:
        ecrire_json(ETAT, self.d)


# ---------------------------------------------------------------- consignes d'impression

class Consignes:
    def __init__(self, copies: int = 1, recto_verso: bool = False, noir: bool = False) -> None:
        self.copies = copies
        self.recto_verso = recto_verso
        self.noir = noir

    def description(self) -> str:
        morceaux = []
        if self.copies > 1:
            morceaux.append(f"{self.copies} exemplaires")
        if self.recto_verso:
            morceaux.append("recto verso")
        if self.noir:
            morceaux.append("noir et blanc")
        return ", ".join(morceaux)

    def en_dict(self) -> dict:
        return {"copies": self.copies, "recto_verso": self.recto_verso, "noir": self.noir}


def lire_consignes(sujet: str) -> Consignes:
    """Repère dans l'objet : « recto verso », « noir et blanc », « 2 exemplaires » ou « x2 »."""
    s = sans_accents(sujet or "").lower()
    recto_verso = bool(re.search(r"recto\s*[-/]?\s*verso|\brv\b", s))
    noir = bool(re.search(r"noir\s*(?:et|&|/)\s*blanc|\bn\s*[&/]\s*b\b|\bnb\b|\ben noir\b", s))
    copies = 1
    trouve = (re.search(r"\b(\d{1,2})\s*(?:ex\b|ex\.|exemplaires?\b|copies?\b|fois\b)", s)
              or re.search(r"\bx\s?(\d{1,2})\b|\b(\d{1,2})\s?x\b", s))
    if trouve:
        copies = int(next(g for g in trouve.groups() if g))
    return Consignes(max(1, min(copies, 20)), recto_verso, noir)


# ---------------------------------------------------------------- signature DKIM

def signature_valide(brut: bytes, domaine: str, dnsfunc=None) -> bool:
    """Vrai si une signature DKIM valide couvre le domaine de l'expéditeur."""
    try:
        import dkim
    except ImportError:
        log.warning("Module DKIM absent : vérification de la signature sautée.")
        return True
    entete = re.split(rb"\r?\n\r?\n", brut, maxsplit=1)[0]
    nombre = len(re.findall(rb"(?im)^dkim-signature\s*:", entete))
    domaine = domaine.lower()
    for indice in range(nombre):
        verif = dkim.DKIM(brut, logger=logging.getLogger("dkim"))
        try:
            ok = verif.verify(idx=indice, dnsfunc=dnsfunc) if dnsfunc else verif.verify(idx=indice)
        except Exception as err:  # noqa: BLE001
            log.debug("Signature %s illisible : %s", indice, err)
            ok = False
        signe = (verif.domain or b"").decode("ascii", "ignore").lower()
        if ok and (domaine == signe or domaine.endswith("." + signe)):
            return True
    return False


# ---------------------------------------------------------------- conversions

def image_vers_pdf(source: Path, pdf: Path) -> Path:
    """Met une photo sur une page A4 (sens portrait ou paysage selon l'image), marges de 5 mm."""
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = 250_000_000
    if source.suffix.lower() in (".heic", ".heif"):
        outil = shutil.which("heif-dec") or shutil.which("heif-convert")
        jpeg = source.with_suffix(".jpg")
        if not outil:
            raise Echec("format HEIC non pris en charge")
        try:
            lancer([outil, str(source), str(jpeg)], delai=120)
        except subprocess.TimeoutExpired:
            raise Echec("conversion trop longue") from None
        if not jpeg.exists():
            raise Echec("photo HEIC illisible")
        source = jpeg
    try:
        with Image.open(source) as ouverte:
            image = ImageOps.exif_transpose(ouverte)
            if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
                image = image.convert("RGBA")
                fond = Image.new("RGB", image.size, "white")
                fond.paste(image, mask=image.getchannel("A"))
                image = fond
            elif image.mode.startswith("I"):
                image = ImageOps.autocontrast(image.convert("I").point(lambda v: v / 256).convert("L"))
            image = image.convert("RGB")
            dpi = 200
            largeur, hauteur = round(210 / 25.4 * dpi), round(297 / 25.4 * dpi)
            if image.width > image.height:
                largeur, hauteur = hauteur, largeur
            marge = round(5 / 25.4 * dpi)
            echelle = min((largeur - 2 * marge) / image.width, (hauteur - 2 * marge) / image.height)
            taille = (max(1, round(image.width * echelle)), max(1, round(image.height * echelle)))
            image = image.resize(taille, Image.Resampling.LANCZOS)
            page = Image.new("RGB", (largeur, hauteur), "white")
            page.paste(image, ((largeur - taille[0]) // 2, (hauteur - taille[1]) // 2))
            page.save(pdf, "PDF", resolution=dpi, quality=92)
    except Echec:
        raise
    except Exception as err:  # noqa: BLE001
        log.warning("Image illisible (%s) : %s", source.name, err)
        raise Echec("image illisible") from None
    return pdf


def bureau_vers_pdf(source: Path, dossier: Path) -> Path:
    """Convertit un document (Word, Excel, PowerPoint, texte, page web) en PDF avec LibreOffice."""
    sortie = dossier / "pdf"
    sortie.mkdir(exist_ok=True)
    PROFIL_LO.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, HOME=str(PROFIL_LO))
    commande = ["soffice", f"-env:UserInstallation=file://{PROFIL_LO}", "--headless", "--norestore",
                "--nolockcheck", "--nodefault", "--nologo", "--convert-to", "pdf",
                "--outdir", str(sortie), str(source)]
    try:
        resultat = lancer(commande, delai=180, env=env)
    except subprocess.TimeoutExpired:
        raise Echec("conversion trop longue") from None
    pdf = sortie / (source.stem + ".pdf")
    if not pdf.exists() or pdf.stat().st_size == 0:
        log.warning("LibreOffice n'a pas converti %s : %s", source.name, (resultat.stderr or "").strip()[-300:])
        raise Echec("je n'ai pas réussi à le convertir")
    return pdf


def preparer_document(ext: str, donnees: bytes, dossier: Path, numero: int) -> Path:
    base = dossier / f"{numero:02d}"
    if ext in EXT_PDF:
        if b"%PDF" not in donnees[:1024]:
            raise Echec("ce PDF semble abîmé")
        pdf = base.with_suffix(".pdf")
        pdf.write_bytes(donnees)
        return pdf
    if ext in EXT_IMAGES:
        source = base.with_suffix(ext)
        source.write_bytes(donnees)
        return image_vers_pdf(source, dossier / f"{numero:02d}-image.pdf")
    if ext in EXT_BUREAU:
        source = base.with_suffix(ext)
        source.write_bytes(donnees)
        return bureau_vers_pdf(source, dossier)
    raise Echec("format non pris en charge")


def parties_documents(msg: EmailMessage):
    """Donne (nom, extension, contenu) pour chaque pièce jointe à imprimer."""
    partie_html = msg.get_body(preferencelist=("html",))
    partie_texte = msg.get_body(preferencelist=("plain",))
    corps = {id(p) for p in (partie_html, partie_texte) if p is not None}
    cid_utilises: set[str] = set()
    if partie_html is not None:
        try:
            cid_utilises = {c.lower() for c in re.findall(r"cid:([^\"'\s>)]+)", partie_html.get_content(), re.I)}
        except Exception:  # noqa: BLE001
            pass
    for partie in msg.walk():
        if partie.is_multipart() or id(partie) in corps:
            continue
        type_contenu = partie.get_content_type()
        nom = partie.get_filename()
        ext = Path(nom).suffix.lower() if nom else ""
        if not ext:
            ext = TYPES.get(type_contenu, "")
        if ext in EXT_IGNOREES or type_contenu in TYPES_IGNORES:
            continue
        if not nom and (type_contenu.startswith("text/") or not ext):
            continue
        donnees = partie.get_payload(decode=True) or b""
        if not donnees:
            continue
        cid = (partie.get("Content-ID") or "").strip().strip("<>").lower()
        if ext in EXT_IMAGES and cid and cid in cid_utilises and len(donnees) < 40_000:
            continue  # logo ou image de signature affichée dans le mail
        yield (nom or f"document{ext}"), ext, donnees


def localiser_images(contenu: str, msg: EmailMessage, dossier: Path) -> str:
    """Rend lisibles par LibreOffice les images du mail : intégrées (cid:) et distantes."""
    par_cid: dict[str, str] = {}
    for partie in msg.walk():
        cid = (partie.get("Content-ID") or "").strip().strip("<>")
        if cid and partie.get_content_maintype() == "image":
            fichier = dossier / f"cid-{len(par_cid)}{TYPES.get(partie.get_content_type(), '.img')}"
            fichier.write_bytes(partie.get_payload(decode=True) or b"")
            par_cid[cid.lower()] = fichier.name
    contenu = re.sub(r"cid:([^\"'\s>)]+)", lambda m: par_cid.get(m.group(1).lower(), m.group(0)), contenu, flags=re.I)

    compteur = {"n": 0}

    def telecharger(m: re.Match) -> str:
        if compteur["n"] >= 30:
            return m.group(1) + m.group(3)
        compteur["n"] += 1
        try:
            requete = urllib.request.Request(html.unescape(m.group(2)), headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(requete, timeout=6) as reponse:
                donnees = reponse.read(5_000_001)
            if len(donnees) > 5_000_000:
                raise ValueError("image trop lourde")
            fichier = dossier / f"web-{compteur['n']}.img"
            fichier.write_bytes(donnees)
            return m.group(1) + fichier.name + m.group(3)
        except Exception:  # noqa: BLE001
            return m.group(1) + m.group(3)

    contenu = re.sub(r"(<img\b[^>]*?\bsrc\s*=\s*[\"'])(https?://[^\"']+)([\"'])", telecharger, contenu, flags=re.I)
    contenu = re.sub(r"<script\b.*?</script>", "", contenu, flags=re.I | re.S)
    contenu = re.sub(r"<link\b[^>]*>", "", contenu, flags=re.I)
    return re.sub(r"url\(\s*['\"]?https?://[^)]*\)", "none", contenu, flags=re.I)


def corps_vers_pdf(msg: EmailMessage, dossier: Path) -> Path | None:
    """Met le texte du mail en PDF, avec l'expéditeur, la date et l'objet en tête."""
    partie_html = msg.get_body(preferencelist=("html",))
    partie_texte = msg.get_body(preferencelist=("plain",))
    entete = ('<p style="font-family:Arial,sans-serif;font-size:9pt;color:#444444">'
              f'<b>De :</b> {html.escape(str(msg.get("From", "")))}<br>'
              f'<b>Date :</b> {html.escape(date_en_francais(msg.get("Date")))}<br>'
              f'<b>Objet :</b> {html.escape(str(msg.get("Subject", "") or ""))}</p><hr>')
    if partie_html is not None:
        contenu = partie_html.get_content()
        visible = re.sub(r"<[^>]+>|&nbsp;|\s", "", re.sub(r"<(style|script)\b.*?</\1>", "", contenu, flags=re.I | re.S))
        if not visible and "<img" not in contenu.lower():
            return None
        contenu = localiser_images(contenu, msg, dossier)
        if re.search(r"<body\b[^>]*>", contenu, re.I):
            document = re.sub(r"(<body\b[^>]*>)", lambda m: m.group(1) + entete, contenu, count=1, flags=re.I)
        else:
            document = f'<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>{entete}{contenu}</body></html>'
        if "charset" not in document[:2000].lower():
            document = document.replace("<head>", '<head><meta charset="utf-8">', 1)
    elif partie_texte is not None:
        texte = partie_texte.get_content().strip()
        if not texte:
            return None
        document = ('<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>' + entete +
                    '<pre style="white-space:pre-wrap;font-family:Arial,sans-serif;font-size:11pt">' +
                    html.escape(texte) + "</pre></body></html>")
    else:
        return None
    source = dossier / "mail.html"
    source.write_text(document, encoding="utf-8")
    return bureau_vers_pdf(source, dossier)


# ---------------------------------------------------------------- imprimante (CUPS)

def preparer_cups() -> None:
    """Range la configuration de CUPS dans /data, pour garder la file et les travaux en attente."""
    for sous in ("", "ppd", "spool", "spool/tmp", "cache", "ssl"):
        (CUPS_RACINE / sous).mkdir(parents=True, exist_ok=True)
    Path("/run/cups").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(MODELES / "cupsd.conf", CUPS_RACINE / "cupsd.conf")
    (CUPS_RACINE / "cups-files.conf").write_text(
        f"ServerRoot {CUPS_RACINE}\n"
        f"RequestRoot {CUPS_RACINE}/spool\n"
        f"TempDir {CUPS_RACINE}/spool/tmp\n"
        f"CacheDir {CUPS_RACINE}/cache\n"
        "StateDir /run/cups\n"
        "ErrorLog stderr\n"
        "AccessLog /dev/null\n"
        "PageLog /dev/null\n"
        "SystemGroup root lpadmin\n"
        "Sandboxing Relaxed\n", encoding="utf-8")
    try:
        gid = grp.getgrnam("lp").gr_gid
    except KeyError:
        gid = 0
    droits = {"": 0o755, "ppd": 0o755, "spool": 0o710, "spool/tmp": 0o1770, "cache": 0o770, "ssl": 0o700}
    for sous, mode in droits.items():
        chemin = CUPS_RACINE / sous
        os.chown(chemin, 0, gid)
        os.chmod(chemin, mode)
    for nom in ("cupsd.conf", "cups-files.conf"):
        os.chown(CUPS_RACINE / nom, 0, gid)
        os.chmod(CUPS_RACINE / nom, 0o640)


BRUITS_CUPS = ("Failed to connect to system bus", "colord", "may not exist or is unavailable",
               "Waiting for printer", "not responding", "Unable to locate printer", "Connecting to printer")


def relayer_cups(flux) -> None:
    """Recopie les messages de CUPS dans le journal de l'app, sans le bruit sans conséquence."""
    for ligne in flux:
        ligne = ligne.strip()
        if ligne and not any(bruit in ligne for bruit in BRUITS_CUPS):
            log.warning("CUPS : %s", ligne)


def attributs_imprimante(hote: str, port: int, delai: int = 5) -> dict | None:
    """Interroge l'imprimante en IPP : identifiant unique, modèle, état."""
    try:
        resultat = lancer(["ipptool", "-c", "-T", str(delai), f"ipp://{hote}:{port}/ipp/print",
                           str(MODELES / "attributs.test")], delai=delai + 10)
    except subprocess.TimeoutExpired:
        return None
    lignes = [l for l in resultat.stdout.splitlines() if l.strip()]
    if resultat.returncode != 0 or len(lignes) < 2:
        return None
    return dict(zip(next(csv.reader([lignes[0]])), next(csv.reader([lignes[1]]))))


def identifiant(valeur: str | None) -> str:
    return (valeur or "").lower().removeprefix("urn:uuid:").strip()


class FileImpression:
    def __init__(self, etat: Etat) -> None:
        self.etat = etat
        self.cupsd: subprocess.Popen | None = None
        self.prete = False
        self.derniere_tentative = 0.0
        self.dernier_entretien = 0.0
        self.injoignable_depuis: float | None = None
        self.derniere_recherche = 0.0
        self.injoignable_signale = False

    # -- CUPS
    def demarrer_cups(self) -> None:
        if self.cupsd is not None and self.cupsd.poll() is None:
            return
        if self.cupsd is not None:
            log.warning("CUPS s'est arrêté, je le relance.")
        preparer_cups()
        self.cupsd = subprocess.Popen(["cupsd", "-f", "-c", str(CUPS_RACINE / "cupsd.conf"),
                                       "-s", str(CUPS_RACINE / "cups-files.conf")],
                                      stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                      errors="replace")
        threading.Thread(target=relayer_cups, args=(self.cupsd.stderr,), daemon=True).start()
        for _ in range(100):
            if port_ouvert("localhost", 631, 0.5):
                break
            time.sleep(0.2)
        self.prete = False

    def arreter(self) -> None:
        if self.cupsd is not None and self.cupsd.poll() is None:
            self.cupsd.terminate()
            try:
                self.cupsd.wait(10)
            except subprocess.TimeoutExpired:
                self.cupsd.kill()

    def hote(self, r: dict) -> tuple[str, int]:
        return decouper_hote(self.etat.d.get("hote") or r["imprimante"])

    def uri(self, r: dict) -> str:
        hote, port = self.hote(r)
        return f"ipp://{hote}:{port}/ipp/print"

    def uri_actuelle(self) -> str | None:
        resultat = lancer(["lpstat", "-v", FILE], delai=20)
        trouve = re.search(r":\s*(\S+)\s*$", resultat.stdout.strip())
        return trouve.group(1) if resultat.returncode == 0 and trouve else None

    def creer_file(self, r: dict) -> bool:
        uri = self.uri(r)
        pilote = CUPS_RACINE / "ppd" / f"{FILE}.ppd"
        actuelle = self.uri_actuelle()
        if actuelle and pilote.exists():
            if actuelle != uri:
                lancer(["lpadmin", "-p", FILE, "-v", uri], delai=30)
                log.info("File d'impression redirigée vers %s.", uri)
            self.finir_file()
            return True
        if actuelle:
            lancer(["lpadmin", "-x", FILE], delai=30)  # file restée sans pilote : on la refait
        modele = CUPS_RACINE / "modele.ppd"
        hote, port = self.hote(r)
        if modele.exists():
            essais = [["-P", str(modele)]]
        elif port_ouvert(hote, port):
            essais = [["-m", "everywhere"], ["-m", f"driverless:{uri}"]]
        else:
            if not self.injoignable_signale:
                log.info("Imprimante injoignable pour l'instant (éteinte ?) : je crée la file dès qu'elle répond.")
                self.injoignable_signale = True
            return False
        dernier = ""
        for essai in essais:
            resultat = lancer(["lpadmin", "-p", FILE, "-E", "-v", uri, *essai], delai=90)
            if resultat.returncode == 0 and pilote.exists():
                break
            dernier = (resultat.stderr or resultat.stdout).strip()
            lancer(["lpadmin", "-x", FILE], delai=30)
        else:
            log.warning("L'imprimante répond mais je n'arrive pas à créer la file : %s", dernier)
            return False
        shutil.copyfile(pilote, modele)
        self.finir_file()
        self.injoignable_signale = False
        infos = attributs_imprimante(hote, port) or {}
        if infos.get("printer-uuid"):
            self.etat.d["uuid"] = identifiant(infos["printer-uuid"])
            self.etat.sauver()
        log.info("File d'impression prête (%s).", infos.get("printer-make-and-model") or uri)
        return True

    def finir_file(self) -> None:
        lancer(["lpadmin", "-p", FILE, "-o", "printer-error-policy=retry-job",
                "-o", "printer-is-shared=false"], delai=30)
        lancer(["lpadmin", "-p", FILE, "-o", "PageSize=A4"], delai=30)
        lancer(["lpadmin", "-d", FILE], delai=30)
        lancer(["cupsenable", FILE], delai=20)
        lancer(["cupsaccept", FILE], delai=20)

    def entretenir(self, r: dict) -> None:
        self.demarrer_cups()
        if r["imprimante"] != self.etat.d.get("configuree"):
            self.etat.d.update({"configuree": r["imprimante"], "hote": None})
            self.etat.sauver()
            self.prete = False
            self.derniere_tentative = 0.0
        if not self.prete and time.time() - self.derniere_tentative >= 60:
            self.derniere_tentative = time.time()
            self.prete = self.creer_file(r)
            if self.prete:
                self.nettoyer_orphelins()
        if not self.prete:
            return
        if time.time() - self.dernier_entretien >= 300:
            self.dernier_entretien = time.time()
            lancer(["cupsenable", FILE], delai=20)
            lancer(["cupsaccept", FILE], delai=20)
        self.envoyer_attente(r)
        self.surveiller_hote(r)

    def nettoyer_orphelins(self) -> None:
        """Retire les travaux coupés par un redémarrage pendant leur envoi : leur fichier n'existe
        plus et ils resteraient bloqués. Ils ont en général déjà été imprimés."""
        resultat = lancer(["lpstat", "-o", FILE], delai=20)
        for numero in re.findall(rf"^{FILE}-(\d+)\s", resultat.stdout, flags=re.M):
            if not any((CUPS_RACINE / "spool").glob(f"d{int(numero):05d}-*")):
                lancer(["cancel", f"{FILE}-{numero}"], delai=20)
                info = self.etat.d["suivis"].pop(numero, None)
                self.etat.sauver()
                log.info("Travail %s interrompu par un redémarrage, sans doute déjà imprimé : retiré de la file (%s).",
                         numero, (info or {}).get("nom", "document"))

    def allumee(self, r: dict) -> bool:
        hote, port = self.hote(r)
        return port_ouvert(hote, port)

    # -- impression
    def imprimer(self, pdf: Path, titre: str, consignes: Consignes) -> int:
        commande = ["lp", "-d", FILE, "-t", titre[:120] or "Document", "-n", str(consignes.copies),
                    "-o", "sides=" + ("two-sided-long-edge" if consignes.recto_verso else "one-sided")]
        if consignes.noir:
            commande += ["-o", "print-color-mode=monochrome"]
        commande.append(str(pdf))
        resultat = lancer(commande, delai=120)
        trouve = re.search(r"request id is \S+-(\d+)", resultat.stdout)
        if resultat.returncode != 0 or not trouve:
            log.warning("Envoi à CUPS refusé : %s", (resultat.stderr or resultat.stdout).strip())
            raise Echec("l'imprimante l'a refusé")
        return int(trouve.group(1))

    def mettre_en_attente(self, pdf: Path, titre: str, consignes: Consignes, info: dict) -> None:
        dossier = ATTENTE / f"{time.time():.6f}-{uuid.uuid4().hex[:6]}"
        dossier.mkdir(parents=True)
        shutil.copyfile(pdf, dossier / "document.pdf")
        ecrire_json(dossier / "infos.json", {"titre": titre, "consignes": consignes.en_dict(), "suivi": info})

    def envoyer_attente(self, r: dict) -> None:
        if not ATTENTE.exists():
            return
        for dossier in sorted(p for p in ATTENTE.iterdir() if p.is_dir()):
            try:
                infos = json.loads((dossier / "infos.json").read_text(encoding="utf-8"))
                numero = self.imprimer(dossier / "document.pdf", infos["titre"], Consignes(**infos["consignes"]))
                self.suivre(numero, infos["suivi"])
                log.info("Document en attente envoyé à l'imprimante : %s.", infos["titre"])
            except Exception as err:  # noqa: BLE001
                log.warning("Document en attente non envoyé (%s) : %s", dossier.name, err)
                continue
            shutil.rmtree(dossier, ignore_errors=True)

    def suivre(self, numero: int, info: dict) -> None:
        self.etat.d["suivis"][str(numero)] = dict(info, depuis=time.time())
        self.etat.sauver()

    def etat_travail(self, numero: int) -> tuple[int | None, str]:
        """État CUPS d'un travail (3 en attente ... 9 terminé) et dernier message de l'imprimante."""
        try:
            resultat = lancer(["ipptool", "-c", "-d", f"numero={numero}", f"ipp://localhost:631/printers/{FILE}",
                               str(MODELES / "etat_travail.test")], delai=20)
        except subprocess.TimeoutExpired:
            return None, ""
        lignes = [l for l in resultat.stdout.splitlines() if l.strip()]
        if resultat.returncode != 0 or len(lignes) < 2:
            return None, ""
        valeurs = next(csv.reader([lignes[1]])) + ["", ""]
        etat = valeurs[0].strip()
        return (int(etat) if etat.isdigit() else ETATS_TRAVAIL.get(etat)), valeurs[1].strip()

    def verifier_travaux(self, r: dict) -> None:
        suivis = self.etat.d["suivis"]
        modifie = False
        for numero, info in list(suivis.items()):
            etat, message = self.etat_travail(int(numero))
            if etat == 9:
                log.info("Imprimé : %s.", info.get("nom"))
            elif etat == 8 and "no files" in message.lower():
                log.info("Travail %s interrompu par un redémarrage, sans doute déjà imprimé (%s).",
                         numero, info.get("nom"))
            elif etat in (7, 8):
                log.warning("Impression de %s abandonnée (état %s).", info.get("nom"), etat)
                if r["repondre"]:
                    envoyer_reponse(r, info.get("dest"), info.get("sujet", ""), info.get("msgid", ""),
                                    texte_echec(info.get("nom", "ton document")))
            elif ((etat is None and time.time() - info.get("depuis", 0) > 86400)
                  or time.time() - info.get("depuis", 0) > 7 * 86400):
                log.info("Plus de nouvelles du travail %s, je cesse de le suivre.", numero)
            else:
                continue
            del suivis[numero]
            modifie = True
        if modifie:
            self.etat.sauver()

    def travaux_en_cours(self) -> bool:
        resultat = lancer(["lpstat", "-o", FILE], delai=20)
        return bool(resultat.stdout.strip())

    def surveiller_hote(self, r: dict) -> None:
        """Si l'imprimante a changé d'adresse sur le réseau, la retrouve par son identifiant."""
        if not self.travaux_en_cours() or self.allumee(r):
            self.injoignable_depuis = None
            return
        maintenant = time.time()
        if self.injoignable_depuis is None:
            self.injoignable_depuis = maintenant
            return
        if maintenant - self.injoignable_depuis < 600 or maintenant - self.derniere_recherche < 1800:
            return
        self.derniere_recherche = maintenant
        attendu = self.etat.d.get("uuid")
        hote, port = self.hote(r)
        try:
            reseau = ipaddress.ip_network(f"{hote}/24", strict=False)
        except ValueError:
            return
        if not attendu:
            return
        candidats = [str(ip) for ip in reseau.hosts() if str(ip) != hote]
        with ThreadPoolExecutor(64) as groupe:
            ouverts = [ip for ip, ok in zip(candidats, groupe.map(lambda ip: port_ouvert(ip, port, 0.6), candidats)) if ok]
        for ip in ouverts:
            infos = attributs_imprimante(ip, port) or {}
            if identifiant(infos.get("printer-uuid")) == attendu:
                self.etat.d["hote"] = f"{ip}:{port}" if port != 631 else ip
                self.etat.sauver()
                lancer(["lpadmin", "-p", FILE, "-v", self.uri(r)], delai=30)
                log.info("L'imprimante a changé d'adresse : je l'ai retrouvée en %s.", ip)
                return


# ---------------------------------------------------------------- réponses

SIGNATURE = "L'imprimante"
FORMATS = "J'imprime les PDF, les documents Word, Excel et PowerPoint, et les photos."


def enumerer(noms: list[str]) -> str:
    return noms[0] if len(noms) == 1 else ", ".join(noms[:-1]) + " et " + noms[-1]


def texte_reponse(envoyes: list[str], refus: list[tuple[str, str]], allumee: bool, consignes: Consignes) -> str:
    paragraphes: list[str] = []
    if envoyes:
        if allumee:
            phrase = "C'est parti à l'impression : " + enumerer(envoyes)
        else:
            phrase = ("L'imprimante est éteinte pour le moment. C'est en file d'attente et ça sortira "
                      "dès qu'elle se rallumera : " + enumerer(envoyes))
        if consignes.description():
            phrase += f" ({consignes.description()})"
        paragraphes.append(phrase + ".")
    if refus:
        details = enumerer([f"{nom} ({raison})" for nom, raison in refus])
        paragraphes.append(("Pas imprimé : " if envoyes else "Je n'ai rien pu imprimer : ") + details + ".")
    if not envoyes:
        if not refus:
            paragraphes.append("Je n'ai rien trouvé à imprimer dans ce mail, ni pièce jointe ni texte.")
        paragraphes.append(FORMATS)
    return "\n\n".join(paragraphes + [SIGNATURE])


def texte_non_verifie() -> str:
    return ("Je n'ai pas pu vérifier que ce mail venait bien de toi, alors je n'ai rien imprimé. "
            "Renvoie-le depuis ta boîte mail habituelle.\n\n" + SIGNATURE)


def texte_echec(nom: str) -> str:
    return (f"L'impression de {nom} n'a pas abouti. Renvoie-le, et si ça recommence, "
            "enregistre-le en PDF avant de l'envoyer.\n\n" + SIGNATURE)


def envoyer_reponse(r: dict, destinataire: str | None, sujet: str, msgid: str, texte: str) -> None:
    if not destinataire:
        return
    message = EmailMessage()
    message["From"] = email.utils.formataddr(("Imprimante", r["adresse"]))
    message["To"] = destinataire
    sujet = (sujet or "").strip()
    message["Subject"] = sujet if sujet.lower().startswith("re:") else (f"Re: {sujet}" if sujet else "Impression")
    message["Date"] = email.utils.formatdate(localtime=True)
    message["Message-ID"] = email.utils.make_msgid(domain=r["adresse"].rpartition("@")[2] or None)
    message["Auto-Submitted"] = "auto-replied"
    if msgid:
        message["In-Reply-To"] = msgid
        message["References"] = msgid
    message.set_content(texte)
    hote, port = r["serveur_mail"], int(r["port_smtp"])
    contexte = ssl.create_default_context()
    try:
        if port == 465:
            serveur = smtplib.SMTP_SSL(hote, port, context=contexte, timeout=60)
        else:
            serveur = smtplib.SMTP(hote, port, timeout=60)
            if not SANS_TLS:
                serveur.starttls(context=contexte)
        with serveur:
            serveur.login(r["adresse"], r["mot_de_passe"])
            serveur.send_message(message)
        log.info("Réponse envoyée à %s.", destinataire)
    except Exception as err:  # noqa: BLE001
        log.warning("Réponse non envoyée à %s : %s", destinataire, err)


# ---------------------------------------------------------------- traitement d'un mail

def traiter_message(brut: bytes, r: dict, file: FileImpression) -> None:
    msg = email.message_from_bytes(brut, policy=email.policy.default)
    adresse = email.utils.parseaddr(str(msg.get("From", "")))[1].strip().lower()
    sujet = str(msg.get("Subject", "") or "").strip()
    msgid = str(msg.get("Message-ID", "") or "").strip()
    if not adresse or normaliser_adresse(adresse) == normaliser_adresse(r["adresse"]):
        log.info("Mail sans expéditeur utilisable : ignoré.")
        return
    if str(msg.get("Auto-Submitted", "no")).strip().lower() not in ("", "no"):
        log.info("Mail automatique de %s : ignoré.", adresse)
        return
    autorises = {normaliser_adresse(a) for a in r["expediteurs_autorises"]}
    if normaliser_adresse(adresse) not in autorises:
        log.info("Mail de %s ignoré : cette adresse n'est pas autorisée.", adresse)
        return
    if r["verifier_dkim"] and not signature_valide(brut, adresse.rpartition("@")[2]):
        log.warning("Mail de %s refusé : signature DKIM absente ou invalide.", adresse)
        if r["repondre"]:
            envoyer_reponse(r, adresse, sujet, msgid, texte_non_verifie())
        return

    consignes = lire_consignes(sujet)
    envoyes: list[str] = []
    refus: list[tuple[str, str]] = []
    allumee = file.prete and file.allumee(r)
    with tempfile.TemporaryDirectory(prefix="mail-") as temporaire:
        dossier = Path(temporaire)
        prets: list[tuple[str, Path]] = []
        for numero, (nom, ext, donnees) in enumerate(parties_documents(msg), 1):
            try:
                prets.append((nom, preparer_document(ext, donnees, dossier, numero)))
            except Echec as err:
                refus.append((nom, str(err)))
            except Exception:  # noqa: BLE001
                log.exception("Erreur en préparant %s", nom)
                refus.append((nom, "erreur inattendue"))
        if not prets and not refus:
            try:
                pdf = corps_vers_pdf(msg, dossier)
                if pdf is not None:
                    prets.append(("le texte du mail", pdf))
            except Echec as err:
                refus.append(("le texte du mail", str(err)))
        for nom, pdf in prets:
            info = {"dest": adresse, "nom": nom, "sujet": sujet, "msgid": msgid}
            try:
                if file.prete:
                    file.suivre(file.imprimer(pdf, nom, consignes), info)
                else:
                    file.mettre_en_attente(pdf, nom, consignes, info)
                envoyes.append(nom)
            except Echec as err:
                refus.append((nom, str(err)))
    log.info("Mail de %s : %d envoyé(s) à l'imprimante, %d refusé(s)%s.", adresse, len(envoyes), len(refus),
             f" ({consignes.description()})" if consignes.description() else "")
    if r["repondre"]:
        envoyer_reponse(r, adresse, sujet, msgid, texte_reponse(envoyes, refus, allumee, consignes))


# ---------------------------------------------------------------- boîte mail (IMAP)

class Boite:
    def __init__(self, r: dict) -> None:
        self.r = r
        self.imap: imaplib.IMAP4 | None = None
        self.mots_cles = True

    def connecter(self) -> None:
        hote, port = self.r["serveur_mail"], int(self.r["port_imap"])
        contexte = ssl.create_default_context()
        if port == 993:
            imap = imaplib.IMAP4_SSL(hote, port, ssl_context=contexte, timeout=60)
        else:
            imap = imaplib.IMAP4(hote, port, timeout=60)
            if not SANS_TLS:
                imap.starttls(ssl_context=contexte)
        try:
            imap.login(self.r["adresse"], self.r["mot_de_passe"])
        except imaplib.IMAP4.error as err:
            try:
                imap.logout()
            except Exception:  # noqa: BLE001
                pass
            raise ErreurAuthentification(str(err)) from None
        typ, _ = imap.select("INBOX")
        if typ != "OK":
            raise imaplib.IMAP4.error("boîte de réception inaccessible")
        drapeaux = imap.response("PERMANENTFLAGS")[1] or []
        self.mots_cles = any(b"\\*" in (d or b"") for d in drapeaux)
        self.imap = imap
        log.info("Connectée à la boîte %s.", self.r["adresse"])

    def nouveaux(self):
        assert self.imap is not None
        self.imap.noop()
        critere = ("UNKEYWORD", MOT_CLE) if self.mots_cles else ("UNSEEN",)
        _, donnees = self.imap.uid("SEARCH", None, *critere)
        for uid in (donnees[0].split() if donnees and donnees[0] else [])[:20]:
            _, reponse = self.imap.uid("FETCH", uid, "(BODY.PEEK[])")
            brut = next((p[1] for p in reponse or [] if isinstance(p, tuple)), None)
            yield uid, brut

    def marquer(self, uid: bytes) -> None:
        assert self.imap is not None
        drapeaux = f"({MOT_CLE} \\Seen)" if self.mots_cles else "(\\Seen)"
        self.imap.uid("STORE", uid, "+FLAGS.SILENT", drapeaux)

    def nettoyer(self, jours: int) -> None:
        """Efface de la boîte les mails traités depuis plus de « jours » jours."""
        assert self.imap is not None
        limite = date.today() - timedelta(days=max(1, int(jours)))
        jour = f"{limite.day:02d}-{MOIS_IMAP[limite.month - 1]}-{limite.year}"
        critere = ("KEYWORD", MOT_CLE, "BEFORE", jour) if self.mots_cles else ("SEEN", "BEFORE", jour)
        _, donnees = self.imap.uid("SEARCH", None, *critere)
        uids = donnees[0].split() if donnees and donnees[0] else []
        if uids:
            self.imap.uid("STORE", b",".join(uids), "+FLAGS.SILENT", "(\\Deleted)")
            self.imap.expunge()
            log.info("%d ancien(s) mail(s) effacé(s) de la boîte.", len(uids))

    def fermer(self) -> None:
        if self.imap is not None:
            try:
                self.imap.logout()
            except Exception:  # noqa: BLE001
                pass
            self.imap = None


# ---------------------------------------------------------------- boucle principale

def attendre(file_reglages: queue.Queue, secondes: float) -> None:
    try:
        file_reglages.put(file_reglages.get(timeout=max(0.1, secondes)))
    except queue.Empty:
        pass


def principal() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%d/%m %H:%M:%S")
    logging.getLogger("dkim").setLevel(logging.WARNING)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    DATA.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("LANG", "C.UTF-8")

    file_reglages: queue.Queue = queue.Queue()
    threading.Thread(target=ecouter_entree, args=(file_reglages,), daemon=True).start()
    etat = Etat()
    file = FileImpression(etat)
    boite: Boite | None = None
    pause_jusqua = 0.0
    echecs = 0
    averti = False
    log.info("Imprimante par mail %s démarrée.", VERSION)
    try:
        while True:
            while not file_reglages.empty():
                enregistrer_reglages(file_reglages.get())
                if boite is not None:
                    boite.fermer()
                boite, pause_jusqua, echecs, averti = None, 0.0, 0, False
                file.derniere_tentative = 0.0
            r = lire_reglages()
            if not reglages_complets(r):
                if not averti:
                    log.info("En attente des réglages : serveur mail, adresse, mot de passe, "
                             "expéditeurs autorisés et imprimante.")
                    averti = True
                attendre(file_reglages, 30)
                continue
            try:
                file.entretenir(r)
            except Exception:  # noqa: BLE001
                log.exception("Souci côté imprimante")
            if time.time() >= pause_jusqua:
                try:
                    if boite is None:
                        boite = Boite(r)
                        boite.connecter()
                    for uid, brut in boite.nouveaux():
                        if brut:
                            try:
                                traiter_message(brut, r, file)
                            except Exception:  # noqa: BLE001
                                log.exception("Erreur en traitant un mail")
                        boite.marquer(uid)
                    if etat.d.get("nettoyage") != date.today().isoformat():
                        boite.nettoyer(r["conserver_jours"])
                        etat.d["nettoyage"] = date.today().isoformat()
                        etat.sauver()
                    echecs = 0
                except ErreurAuthentification as err:
                    log.error("La boîte mail refuse la connexion (%s). Vérifie l'adresse et le mot de passe ; "
                              "nouvel essai dans une heure.", err)
                    boite, pause_jusqua = None, time.time() + 3600
                except (imaplib.IMAP4.abort, imaplib.IMAP4.error, OSError) as err:
                    echecs += 1
                    attente = min(600, INTERVALLE * 2 ** min(echecs, 5))
                    log.warning("Connexion à la boîte mail impossible (%s) : nouvel essai dans %d s.", err, attente)
                    if boite is not None:
                        boite.fermer()
                    boite, pause_jusqua = None, time.time() + attente
            try:
                file.verifier_travaux(r)
            except Exception:  # noqa: BLE001
                log.exception("Souci en suivant les impressions")
            attendre(file_reglages, INTERVALLE)
    finally:
        if boite is not None:
            boite.fermer()
        file.arreter()


if __name__ == "__main__":
    principal()
