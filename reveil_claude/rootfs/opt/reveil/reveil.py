#!/usr/bin/env python3
"""Réveil de Claude.

Fait tourner une tâche planifiée de Claude seulement quand il y a du travail, au lieu
de l'ouvrir à heure fixe pour rien. Deux gestes :

- à une heure fixe, lancer une action GitHub (déclenchement « workflow_dispatch ») ;
- quand une liste de tâches de Home Assistant reçoit une demande, réveiller une tâche
  planifiée de Claude par son bouton d'appel (déclencheur « API » de la tâche).

Les deux clés se saisissent dans l'onglet Configuration de l'app. Elles ne passent jamais
par l'entrée standard, ne s'écrivent dans aucun journal et ne sortent que vers GitHub et
vers Anthropic.
"""

from __future__ import annotations

import codecs
import collections
import json
import logging
import os
import queue
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

VERSION = "1.0.1"

DATA = Path(os.environ.get("REVEIL_DATA", "/data"))
OPTIONS = DATA / "options.json"
ETAT = DATA / "etat.json"
HA_URL = os.environ.get("REVEIL_HA_URL", "http://supervisor/core/api")
SUPERVISOR_URL = os.environ.get("REVEIL_SUPERVISOR_URL", "http://supervisor")
GITHUB_API = os.environ.get("REVEIL_GITHUB_API", "https://api.github.com")
TICK = float(os.environ.get("REVEIL_TICK", "15"))
ESSAI = os.environ.get("REVEIL_ESSAI") == "1"

CAPTEUR = "sensor.reveil_de_claude"
AGENT = f"reveil-claude/{VERSION}"
FENETRE_ACTION = timedelta(minutes=20)       # après l'heure prévue, l'action peut encore partir
SUIVI_ACTION = timedelta(minutes=40)         # durée pendant laquelle on suit son exécution
VERIF_CLE = timedelta(hours=24)              # la clé GitHub se vérifie une fois par jour
REPRISE_VERIF = timedelta(hours=1)           # clé refusée : nouvelle vérification, le refus peut être passager
REPRISE_ACTION = timedelta(minutes=3)        # lancement refusé : nouvel essai, tant que la fenêtre est ouverte
LECTURE_REGLAGES = timedelta(seconds=60)
ECART_REVEILS = timedelta(minutes=float(os.environ.get("REVEIL_ECART_MINUTES", "5")))
RELANCE = timedelta(minutes=float(os.environ.get("REVEIL_RELANCE_MINUTES", "45")))
ENVOIS_MAX = 2                               # une demande déclenche deux réveils au plus

DEFAUTS: dict = {
    "cle_github": "",
    "cle_claude": "",
    "depot_github": "",
    "action_github": "",
    "entrees_action": [],
    "heure_action": "",
    "adresse_claude": "",
    "liste": "",
    "pauses": [],
    "attente_minutes": 2,
    "plafond_jour": 10,
}
SECRETS = ("cle_github", "cle_claude")
COMMANDES = ("verifier", "lancer_action", "reveiller")
REFUS = (401, 403, 404)                      # réponses de GitHub à une clé qui n'ouvre pas l'action

RE_DEPOT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")
RE_ACTION = re.compile(r"^[A-Za-z0-9._-]{1,100}\.ya?ml$")
RE_ENTREE = re.compile(r"^([A-Za-z0-9_-]{1,50})=(.{0,200})$", re.S)
RE_HEURE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
RE_PAUSE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")
RE_ADRESSE = re.compile(r"^https://api\.anthropic\.com/v1/claude_code/routines/trig_[A-Za-z0-9]{8,64}/fire$")
RE_ADRESSE_ESSAI = re.compile(r"^http://127\.0\.0\.1:\d{2,5}/v1/claude_code/routines/trig_[A-Za-z0-9]{8,64}/fire$")
RE_LISTE = re.compile(r"^todo\.[a-z0-9_]{1,100}$")
RE_UID = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")

log = logging.getLogger("reveil")


# ---------------------------------------------------------------- outils

def iso(moment: datetime | None) -> str | None:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds") if moment else None


def lire_date(texte) -> datetime | None:
    if not texte:
        return None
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
    except (OSError, ValueError) as err:
        log.error("Fichier illisible (%s) : %s", chemin.name, err)
        return defaut


def ecrire_json(chemin: Path, donnees) -> None:
    chemin.parent.mkdir(parents=True, exist_ok=True)
    provisoire = chemin.with_name(chemin.name + ".tmp")
    provisoire.write_text(json.dumps(donnees, ensure_ascii=False, indent=1), encoding="utf-8")
    os.chmod(provisoire, 0o600)
    provisoire.replace(chemin)


class Reponse(NamedTuple):
    code: int          # 0 quand le serveur n'a pas répondu
    entetes: dict
    corps: bytes

    def json(self):
        try:
            return json.loads(self.corps or b"{}")
        except ValueError:
            return {}


class SansRedirection(urllib.request.HTTPRedirectHandler):
    """Une redirection n'est jamais suivie : la clé ne part que vers l'adresse demandée."""

    def redirect_request(self, *_args, **_kwargs):
        return None


OUVREUR = urllib.request.build_opener(SansRedirection)


def http(methode: str, url: str, corps=None, entetes: dict | None = None, delai: float = 20) -> Reponse:
    donnees = json.dumps(corps).encode() if corps is not None else None
    requete = urllib.request.Request(url, data=donnees, method=methode, headers=dict(entetes or {}))
    if donnees is not None:
        requete.add_header("Content-Type", "application/json")
    try:
        with OUVREUR.open(requete, timeout=delai) as reponse:
            return Reponse(reponse.status, {k.lower(): v for k, v in reponse.headers.items()},
                           reponse.read(2_000_000))
    except urllib.error.HTTPError as err:
        try:
            lu = err.read(200_000)
        except Exception:  # noqa: BLE001
            lu = b""
        return Reponse(err.code, {k.lower(): v for k, v in (err.headers or {}).items()}, lu)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as err:
        return Reponse(0, {}, str(err).encode()[:300])


def ha(methode: str, chemin: str, corps=None) -> Reponse | None:
    """API REST de Home Assistant, par le Supervisor (absente hors de Home Assistant)."""
    jeton = os.environ.get("SUPERVISOR_TOKEN")
    if not jeton:
        return None
    return http(methode, HA_URL + chemin, corps, {"Authorization": f"Bearer {jeton}"})


def supervisor(methode: str, chemin: str, corps=None) -> Reponse | None:
    jeton = os.environ.get("SUPERVISOR_TOKEN")
    if not jeton:
        return None
    return http(methode, SUPERVISOR_URL + chemin, corps, {"Authorization": f"Bearer {jeton}"})


def github(methode: str, chemin: str, cle: str, corps=None) -> Reponse:
    return http(methode, GITHUB_API + chemin, corps, {
        "Authorization": f"Bearer {cle}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": AGENT,
    })


def message_erreur(reponse: Reponse) -> str:
    """Le message d'une erreur de GitHub ou d'Anthropic, sans rien d'autre."""
    donnees = reponse.json()
    texte = ""
    if isinstance(donnees, dict):
        erreur = donnees.get("error")
        if isinstance(erreur, dict):
            texte = str(erreur.get("message") or erreur.get("type") or "")
        texte = texte or str(donnees.get("message") or "")
    if not texte and reponse.code == 0:
        texte = reponse.corps.decode("utf-8", "replace")
    return re.sub(r"\s+", " ", texte)[:200]


# ---------------------------------------------------------------- réglages

def nettoyer(brut: dict) -> dict:
    r = dict(DEFAUTS)
    for cle in DEFAUTS:
        if cle in brut and brut[cle] is not None:
            r[cle] = brut[cle]
    for cle in ("cle_github", "cle_claude", "depot_github", "action_github", "heure_action", "adresse_claude", "liste"):
        r[cle] = str(r[cle] or "").strip()
    for cle in ("entrees_action", "pauses"):
        valeur = r[cle]
        if isinstance(valeur, str):
            valeur = [valeur]
        r[cle] = [str(v).strip() for v in valeur or [] if str(v).strip()]
    for cle, (bas, haut) in (("attente_minutes", (1, 30)), ("plafond_jour", (1, 48))):
        try:
            r[cle] = max(bas, min(haut, int(r[cle])))
        except (TypeError, ValueError):
            r[cle] = DEFAUTS[cle]
    return r


def lire_reglages() -> dict:
    """Les réglages tels que Home Assistant les garde, sinon ceux du fichier de l'app."""
    donnees = lire_json(OPTIONS, {})
    reponse = supervisor("GET", "/addons/self/info")
    if reponse is not None and reponse.code == 200:
        options = (reponse.json().get("data") or {}).get("options")
        if isinstance(options, dict):
            donnees = options
    return nettoyer(donnees if isinstance(donnees, dict) else {})


def adresse_valide(adresse: str) -> bool:
    return bool(RE_ADRESSE.match(adresse) or (ESSAI and RE_ADRESSE_ESSAI.match(adresse)))


def entrees(r: dict) -> dict:
    resultat = {}
    for ligne in r["entrees_action"]:
        trouve = RE_ENTREE.match(ligne)
        if trouve:
            resultat[trouve[1]] = trouve[2]
    return resultat


def problemes(r: dict) -> list[str]:
    """Ce qui empêche chaque geste de partir, en mots simples."""
    liste = []
    if r["depot_github"] or r["action_github"] or r["heure_action"]:
        if not RE_DEPOT.match(r["depot_github"]):
            liste.append("dépôt GitHub à régler (propriétaire/dépôt)")
        if not RE_ACTION.match(r["action_github"]):
            liste.append("action GitHub à régler (nom du fichier .yml)")
        if not RE_HEURE.match(r["heure_action"]):
            liste.append("heure de l'action à régler (HH:MM)")
        mauvaises = [e for e in r["entrees_action"] if not RE_ENTREE.match(e)]
        if mauvaises:
            liste.append("entrées de l'action à revoir (nom=valeur)")
    if r["adresse_claude"] or r["liste"]:
        if not adresse_valide(r["adresse_claude"]):
            liste.append("adresse de la tâche de Claude à régler")
        if not RE_LISTE.match(r["liste"]):
            liste.append("liste à surveiller à régler (todo.nom)")
    if any(not RE_PAUSE.match(p) for p in r["pauses"]):
        liste.append("pauses à revoir (HH:MM-HH:MM)")
    return liste


def action_reglee(r: dict) -> bool:
    return bool(RE_DEPOT.match(r["depot_github"]) and RE_ACTION.match(r["action_github"])
                and RE_HEURE.match(r["heure_action"]))


def reveil_regle(r: dict) -> bool:
    return bool(adresse_valide(r["adresse_claude"]) and RE_LISTE.match(r["liste"]))


def dans_pause(local: datetime, pauses: list[str]) -> str | None:
    """L'heure de fin si l'heure locale tombe dans une pause, sinon None."""
    minute = local.hour * 60 + local.minute
    for pause in pauses:
        trouve = RE_PAUSE.match(pause)
        if not trouve:
            continue
        debut = int(trouve[1]) * 60 + int(trouve[2])
        fin = int(trouve[3]) * 60 + int(trouve[4])
        if debut == fin:
            continue
        dedans = debut <= minute < fin if debut < fin else (minute >= debut or minute < fin)
        if dedans:
            return f"{trouve[3]}:{trouve[4]}"
    return None


def enregistrer_reglages(nouveaux: dict) -> dict:
    """Range les réglages reçus par l'entrée standard (hors clés), puis les confie à Home Assistant."""
    reglages = lire_reglages()
    recus = []
    for cle, valeur in nouveaux.items():
        if cle in SECRETS:
            log.warning("Une clé ne se règle que dans l'onglet Configuration de l'app : %s ignorée.", cle)
        elif cle in DEFAUTS:
            reglages[cle] = valeur
            recus.append(cle)
        elif cle != "commande":
            log.warning("Réglage inconnu ignoré : %s", cle)
    if not recus:
        return reglages
    reglages = nettoyer(reglages)
    ecrire_json(OPTIONS, reglages)
    log.info("Réglages reçus : %s.", ", ".join(sorted(recus)))
    reponse = supervisor("POST", "/addons/self/options", {"options": reglages})
    if reponse is not None and reponse.code == 200:
        log.info("Réglages enregistrés dans Home Assistant.")
    elif reponse is not None:
        log.warning("Home Assistant n'a pas enregistré les réglages (code %s) ; ils servent quand même "
                    "jusqu'au prochain redémarrage de l'app.", reponse.code)
    return reglages


def ecouter_entree(file: queue.Queue) -> None:
    """Lit sur l'entrée standard (action hassio.app_stdin) des objets JSON : réglages ou commande."""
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
                file.put(objet)


# ---------------------------------------------------------------- statut dans Home Assistant

class Memoire(logging.Handler):
    """Garde les dernières lignes du journal, pour les montrer dans Home Assistant."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lignes: collections.deque[str] = collections.deque(maxlen=12)
        self.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%d/%m %H:%M"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lignes.append(self.format(record)[:220])


class Statut:
    """Publie l'état de l'app dans le capteur sensor.reveil_de_claude."""

    def __init__(self, memoire: Memoire) -> None:
        self.memoire = memoire
        self.etat = "démarrage"
        self.attributs: dict = {"version": VERSION}
        self.publie: tuple | None = None
        self.depuis = 0.0

    def mettre(self, etat: str | None = None, **attributs) -> None:
        if etat is not None:
            self.etat = etat
        self.attributs.update(attributs)

    def publier(self) -> None:
        attributs = dict(self.attributs, journal=list(self.memoire.lignes), friendly_name="Réveil de Claude",
                         icon="mdi:alarm-check")
        empreinte = (self.etat, json.dumps(attributs, sort_keys=True, ensure_ascii=False, default=str))
        if empreinte == self.publie and time.time() - self.depuis < 600:
            return
        reponse = ha("POST", f"/states/{CAPTEUR}", {"state": self.etat, "attributes": attributs})
        if reponse is not None and reponse.code in (200, 201):
            self.publie, self.depuis = empreinte, time.time()


# ---------------------------------------------------------------- état gardé entre deux démarrages

class Etat:
    def __init__(self) -> None:
        self.d: dict = {
            "action_jour": None,      # jour (heure locale) où l'action programmée est partie
            "action": {},             # dernier lancement : lancee, resultat, run, lien, manuel
            "demandes": {},           # uid -> {vue, envois, dernier_envoi}
            "liste_changee": None,    # dernière arrivée d'une demande nouvelle
            "dernier_reveil": {},     # heure, demandes, session
            "reveils": {},            # jour -> nombre de réveils
        }
        donnees = lire_json(ETAT, {})
        if isinstance(donnees, dict):
            self.d.update({k: v for k, v in donnees.items() if k in self.d})
        self.empreinte = self._empreinte()

    def _empreinte(self) -> str:
        return json.dumps(self.d, sort_keys=True, ensure_ascii=False, default=str)

    def sauver(self, force: bool = False) -> None:
        empreinte = self._empreinte()
        if force or empreinte != self.empreinte:
            ecrire_json(ETAT, self.d)
            self.empreinte = empreinte


# ---------------------------------------------------------------- l'app

class Reveil:
    def __init__(self, statut: Statut, horloge=None) -> None:
        self.statut = statut
        self.horloge = horloge or (lambda: datetime.now(timezone.utc))
        self.etat = Etat()
        self.file: queue.Queue = queue.Queue()
        self.reglages = lire_reglages()
        self.reglages_lus = self.horloge()
        self.fuseau: ZoneInfo | None = None
        self.fuseau_lu: datetime | None = None
        self.refus_github: str | None = None      # clé refusée à la dernière réponse (en mémoire seulement)
        self.refus_claude: str | None = None      # clé Claude refusée, ou adresse inconnue
        self.cle_github_etat = "à saisir"
        self.cle_github_expire: str | None = None
        self.prochaine_verif: datetime | None = None
        self.action_pas_avant: datetime | None = None
        self.suivi_pas_avant: datetime | None = None
        self.reveil_pas_avant: datetime | None = None
        self.echecs_reveil = 0
        self.dernier_probleme: str | None = None

    # -- réglages et fuseau

    def relire_reglages(self, maintenant: datetime, force: bool = False) -> None:
        if not force and maintenant - self.reglages_lus < LECTURE_REGLAGES:
            return
        nouveaux = lire_reglages()
        if nouveaux["cle_github"] != self.reglages["cle_github"] or \
                nouveaux["depot_github"] != self.reglages["depot_github"] or \
                nouveaux["action_github"] != self.reglages["action_github"]:
            self.refus_github = None
            self.prochaine_verif = None
            self.action_pas_avant = None
        if nouveaux["cle_claude"] != self.reglages["cle_claude"] or \
                nouveaux["adresse_claude"] != self.reglages["adresse_claude"]:
            self.refus_claude = None
            self.reveil_pas_avant = None
            self.echecs_reveil = 0
        self.reglages, self.reglages_lus = nouveaux, maintenant

    def heure_locale(self, maintenant: datetime) -> datetime | None:
        if self.fuseau is None or self.fuseau_lu is None or maintenant - self.fuseau_lu > timedelta(hours=1):
            nom = None
            reponse = ha("GET", "/config")
            if reponse is not None and reponse.code == 200:
                nom = reponse.json().get("time_zone")
            nom = nom or os.environ.get("TZ")
            if nom:
                try:
                    self.fuseau, self.fuseau_lu = ZoneInfo(nom), maintenant
                except (ZoneInfoNotFoundError, ValueError):
                    log.error("Fuseau horaire inconnu : %s", nom)
        return maintenant.astimezone(self.fuseau) if self.fuseau else None

    # -- entrée standard

    def traiter_entree(self, maintenant: datetime) -> None:
        while not self.file.empty():
            objet = self.file.get()
            reglages = {k: v for k, v in objet.items() if k != "commande"}
            if reglages:
                enregistrer_reglages(reglages)
                self.relire_reglages(maintenant, force=True)
            commande = objet.get("commande")
            if commande is None:
                continue
            if commande not in COMMANDES:
                log.warning("Commande inconnue : %s", str(commande)[:40])
            elif commande == "verifier":
                self.prochaine_verif = None
                self.refus_github = None
            elif commande == "lancer_action":
                self.lancer_action(maintenant, manuel=True)
            elif commande == "reveiller":
                self.reveiller(maintenant, manuel=True)

    # -- action GitHub

    def verifier_github(self, maintenant: datetime) -> None:
        r = self.reglages
        if not r["cle_github"]:
            self.cle_github_etat = "à saisir"
            return
        if not action_reglee(r):
            return
        if self.prochaine_verif and maintenant < self.prochaine_verif:
            return
        chemin = f"/repos/{r['depot_github']}/actions/workflows/{urllib.parse.quote(r['action_github'])}"
        reponse = github("GET", chemin, r["cle_github"])
        self.lire_expiration(reponse)
        if reponse.code == 200:
            if self.cle_github_etat != "valable":
                log.info("Clé GitHub vérifiée : elle ouvre l'action %s.", r["action_github"])
            self.cle_github_etat = "valable"
            self.refus_github = None
            self.prochaine_verif = maintenant + VERIF_CLE
        elif reponse.code in REFUS:
            if self.refus_github != r["cle_github"]:       # une ligne par refus, pas une par heure
                log.error("La clé GitHub n'ouvre pas l'action %s (code %s), nouvelle vérification toutes les "
                          "heures. Réponse de GitHub : %s", r["action_github"], reponse.code, message_erreur(reponse))
            self.noter_refus(maintenant, reponse.code)
        else:
            self.cle_github_etat = "pas vérifiée"
            self.prochaine_verif = maintenant + timedelta(minutes=10)
            log.warning("Vérification de la clé GitHub impossible pour l'instant (code %s).", reponse.code)

    def noter_refus(self, maintenant: datetime, code: int) -> None:
        """Un refus n'est jamais tenu pour définitif : GitHub peut refuser un moment une clé valable, par exemple
        quand il limite les demandes. La clé se revérifie, et l'action du jour est essayée quand même."""
        self.refus_github = self.reglages["cle_github"]
        self.cle_github_etat = "refusée" if code == 401 else "sans accès à l'action"
        self.prochaine_verif = maintenant + REPRISE_VERIF

    def lire_expiration(self, reponse: Reponse) -> None:
        expire = reponse.entetes.get("github-authentication-token-expiration")
        if expire:
            self.cle_github_expire = expire[:40]

    def action_due(self, local: datetime) -> bool:
        r = self.reglages
        if not action_reglee(r) or not r["cle_github"]:
            return False
        if self.etat.d.get("action_jour") == local.date().isoformat():
            return False
        heure, minute = (int(x) for x in r["heure_action"].split(":"))
        debut = local.replace(hour=heure, minute=minute, second=0, microsecond=0)
        return debut <= local < debut + FENETRE_ACTION

    def lancer_action(self, maintenant: datetime, manuel: bool = False) -> None:
        r = self.reglages
        if not action_reglee(r) or not r["cle_github"]:
            log.warning("Action GitHub non lancée : réglages ou clé manquants.")
            return
        chemin = f"/repos/{r['depot_github']}/actions/workflows/{urllib.parse.quote(r['action_github'])}/dispatches"
        reponse = github("POST", chemin, r["cle_github"], {"ref": "main", "inputs": entrees(r)})
        self.lire_expiration(reponse)
        local = self.heure_locale(maintenant)
        jour = local.date().isoformat() if local else None
        if reponse.code in (200, 204):
            self.etat.d["action"] = {"lancee": iso(maintenant), "resultat": "en cours", "manuel": manuel}
            if not manuel and jour:
                self.etat.d["action_jour"] = jour
            self.etat.sauver()
            self.suivi_pas_avant = maintenant + timedelta(seconds=45)
            self.cle_github_etat = "valable"
            self.refus_github = None
            log.info("Action %s lancée%s.", r["action_github"], " à la main" if manuel else "")
            return
        refus = reponse.code in REFUS
        if refus:
            self.noter_refus(maintenant, reponse.code)
        if reponse.code == 422 or (refus and manuel):
            self.etat.d["action"] = {"lancee": iso(maintenant), "resultat": f"refusée par GitHub ({reponse.code})",
                                     "manuel": manuel}
            if not manuel and jour:
                self.etat.d["action_jour"] = jour
            log.error("GitHub refuse de lancer l'action (code %s) : %s", reponse.code, message_erreur(reponse))
        else:
            attente = REPRISE_ACTION if refus else timedelta(minutes=1)
            self.action_pas_avant = maintenant + attente
            self.etat.d["action"] = {"lancee": None, "resultat": f"pas encore partie (code {reponse.code})",
                                     "essai": iso(maintenant), "code": reponse.code, "manuel": manuel}
            log.warning("Action GitHub pas lancée (code %s), nouvel essai dans %d min : %s",
                        reponse.code, attente.total_seconds() // 60, message_erreur(reponse))

    def cloturer_action(self, local: datetime) -> None:
        """Passé la fenêtre sans que l'action parte (GitHub injoignable ou refus), le dire et passer au lendemain."""
        r = self.reglages
        jour = local.date().isoformat()
        if not action_reglee(r) or self.etat.d.get("action_jour") == jour:
            return
        heure, minute = (int(x) for x in r["heure_action"].split(":"))
        debut = local.replace(hour=heure, minute=minute, second=0, microsecond=0)
        essai = lire_date((self.etat.d.get("action") or {}).get("essai"))
        if local >= debut + FENETRE_ACTION and essai and essai.astimezone(local.tzinfo).date() == local.date():
            self.etat.d["action_jour"] = jour
            code = self.etat.d["action"].get("code")
            raison = f"refusée par GitHub, code {code}" if code in REFUS else "GitHub injoignable"
            self.etat.d["action"]["resultat"] = f"pas partie ce matin ({raison})"
            log.error("L'action programmée n'a pas pu partir aujourd'hui : %s.", raison)

    def suivre_action(self, maintenant: datetime) -> None:
        action = self.etat.d.get("action") or {}
        if action.get("resultat") != "en cours":
            return
        lancee = lire_date(action.get("lancee"))
        if lancee is None:
            return
        if maintenant - lancee > SUIVI_ACTION:
            action["resultat"] = "sans nouvelles après 40 minutes"
            log.warning("Pas de fin d'exécution vue pour l'action lancée à %s.", action.get("lancee"))
            return
        if self.suivi_pas_avant and maintenant < self.suivi_pas_avant:
            return
        self.suivi_pas_avant = maintenant + timedelta(seconds=60)
        r = self.reglages
        if not action_reglee(r) or not r["cle_github"]:
            return
        chemin = (f"/repos/{r['depot_github']}/actions/workflows/{urllib.parse.quote(r['action_github'])}"
                  "/runs?event=workflow_dispatch&per_page=5")
        reponse = github("GET", chemin, r["cle_github"])
        if reponse.code != 200:
            return
        for execution in reponse.json().get("workflow_runs") or []:
            cree = lire_date(execution.get("created_at"))
            if cree is None or cree < lancee - timedelta(minutes=2):
                continue
            action["run"] = execution.get("id")
            action["lien"] = execution.get("html_url")
            if execution.get("status") == "completed":
                conclusion = execution.get("conclusion")
                action["resultat"] = "réussie" if conclusion == "success" else f"échec ({conclusion})"
                action["finie"] = iso(maintenant)
                if conclusion == "success":
                    log.info("Action %s finie : réussie.", r["action_github"])
                else:
                    log.error("Action %s finie en échec (%s).", r["action_github"], conclusion)
            break

    # -- liste et réveil de Claude

    def lire_liste(self) -> list[str] | None:
        """Les identifiants des demandes en attente, ou None si la liste ne se lit pas."""
        liste = self.reglages["liste"]
        reponse = ha("GET", f"/states/{liste}")
        if reponse is None:
            return None
        if reponse.code == 404:
            self.dernier_probleme = f"liste {liste} introuvable"
            return None
        if reponse.code != 200:
            self.dernier_probleme = f"liste illisible (code {reponse.code})"
            return None
        valeur = reponse.json().get("state")
        try:
            nombre = int(float(valeur))
        except (TypeError, ValueError):
            self.dernier_probleme = f"liste indisponible ({str(valeur)[:20]})"
            return None
        if nombre <= 0:
            return []
        reponse = ha("POST", "/services/todo/get_items?return_response",
                     {"entity_id": liste, "status": "needs_action"})
        if reponse is None or reponse.code != 200:
            self.dernier_probleme = f"demandes illisibles (code {reponse.code if reponse else '?'})"
            return None
        elements = ((reponse.json().get("service_response") or {}).get(liste) or {}).get("items") or []
        uids = []
        for element in elements:
            uid = str(element.get("uid") or "")
            if element.get("status", "needs_action") == "needs_action" and RE_UID.match(uid):
                uids.append(uid)
        return uids

    def suivre_liste(self, maintenant: datetime) -> None:
        if not reveil_regle(self.reglages):
            return
        uids = self.lire_liste()
        if uids is None:
            return
        demandes = self.etat.d["demandes"]
        for uid in list(demandes):
            if uid not in uids:
                del demandes[uid]
        nouvelles = [uid for uid in uids if uid not in demandes]
        for uid in nouvelles:
            demandes[uid] = {"vue": iso(maintenant), "envois": 0, "dernier_envoi": None}
        if nouvelles:
            self.etat.d["liste_changee"] = iso(maintenant)
            log.info("%d nouvelle(s) demande(s) dans la liste.", len(nouvelles))

    def a_envoyer(self, maintenant: datetime) -> list[str]:
        resultat = []
        for uid, demande in self.etat.d["demandes"].items():
            envois = int(demande.get("envois") or 0)
            dernier = lire_date(demande.get("dernier_envoi"))
            if envois == 0 or (envois < ENVOIS_MAX and dernier and maintenant - dernier >= RELANCE):
                resultat.append(uid)
        return resultat

    def reveils_du_jour(self, local: datetime) -> int:
        return int(self.etat.d["reveils"].get(local.date().isoformat(), 0))

    def peut_reveiller(self, maintenant: datetime, local: datetime) -> tuple[bool, str]:
        r = self.reglages
        if not r["cle_claude"]:
            return False, "clé Claude à saisir"
        if self.refus_claude is not None and self.refus_claude == r["cle_claude"] + r["adresse_claude"]:
            return False, "clé Claude refusée"
        change = lire_date(self.etat.d.get("liste_changee"))
        if change and maintenant - change < timedelta(minutes=r["attente_minutes"]):
            return False, "demande reçue, réveil dans quelques minutes"
        fin = dans_pause(local, r["pauses"])
        if fin:
            return False, f"en pause jusqu'à {fin}"
        if self.reveil_pas_avant and maintenant < self.reveil_pas_avant:
            return False, "nouvel essai plus tard"
        dernier = lire_date((self.etat.d.get("dernier_reveil") or {}).get("heure"))
        if dernier and maintenant - dernier < ECART_REVEILS:
            return False, "dernier réveil trop proche"
        if self.reveils_du_jour(local) >= r["plafond_jour"]:
            return False, "plafond du jour atteint"
        return True, ""

    def peut_etre_reveille(self, maintenant: datetime, local: datetime | None) -> None:
        if local is None or not reveil_regle(self.reglages):
            return
        uids = self.a_envoyer(maintenant)
        if not uids:
            return
        ok, raison = self.peut_reveiller(maintenant, local)
        if not ok:
            self.statut.mettre(reveil_attente=raison)
            return
        self.reveiller(maintenant, uids=uids)

    def reveiller(self, maintenant: datetime, uids: list[str] | None = None, manuel: bool = False) -> None:
        r = self.reglages
        if not reveil_regle(r) or not r["cle_claude"]:
            log.warning("Réveil impossible : adresse, liste ou clé Claude manquante.")
            return
        if uids is None:
            uids = list(self.etat.d["demandes"])
        if uids:
            texte = ("Réveil par Home Assistant (app Réveil de Claude). Demandes à traiter, par identifiant : "
                     + ", ".join(uids) + ".")
        else:
            texte = "Réveil par Home Assistant (app Réveil de Claude), lancé à la main : aucune demande nommée."
        reponse = http("POST", r["adresse_claude"], {"text": texte}, {
            "Authorization": f"Bearer {r['cle_claude']}",
            "anthropic-version": "2023-06-01",
            "anthropic-beta": "experimental-cc-routine-2026-04-01",
            "User-Agent": AGENT,
        }, delai=60)
        local = self.heure_locale(maintenant)
        if reponse.code == 200:
            session = str(reponse.json().get("claude_code_session_url") or "")[:200]
            self.etat.d["dernier_reveil"] = {"heure": iso(maintenant), "demandes": len(uids), "session": session,
                                             "manuel": manuel}
            if local:
                jour = local.date().isoformat()
                self.etat.d["reveils"][jour] = self.reveils_du_jour(local) + 1
                for ancien in sorted(self.etat.d["reveils"])[:-7]:
                    del self.etat.d["reveils"][ancien]
            for uid in uids:
                demande = self.etat.d["demandes"].get(uid)
                if demande is not None:
                    demande["envois"] = int(demande.get("envois") or 0) + 1
                    demande["dernier_envoi"] = iso(maintenant)
            self.etat.sauver()
            self.echecs_reveil = 0
            self.reveil_pas_avant = None
            log.info("Claude réveillé%s pour %d demande(s).", " à la main" if manuel else "", len(uids))
            return
        detail = message_erreur(reponse)
        if reponse.code in (401, 403, 404):
            self.refus_claude = r["cle_claude"] + r["adresse_claude"]
            log.error("Anthropic refuse le réveil (code %s) : %s. Clé ou adresse de la tâche à revoir.",
                      reponse.code, detail)
        elif reponse.code == 429:
            try:
                secondes = int(float(reponse.entetes.get("retry-after", "600")))
            except ValueError:
                secondes = 600
            self.reveil_pas_avant = maintenant + timedelta(seconds=max(60, min(secondes, 7200)))
            log.warning("Trop de réveils pour l'heure (code 429) : nouvel essai dans %d s.", secondes)
        elif reponse.code == 400:
            self.reveil_pas_avant = maintenant + timedelta(minutes=30)
            log.error("Réveil refusé (code 400) : %s. La tâche est peut-être en pause.", detail)
        else:
            self.echecs_reveil += 1
            attente = min(30, 2 ** min(self.echecs_reveil, 5))
            self.reveil_pas_avant = maintenant + timedelta(minutes=attente)
            log.warning("Réveil pas parti (code %s), nouvel essai dans %d min : %s", reponse.code, attente, detail)

    # -- statut

    def publier(self, maintenant: datetime, local: datetime | None) -> None:
        r = self.reglages
        soucis = problemes(r)
        if self.refus_github is not None and self.refus_github == r["cle_github"]:
            etat = "clé GitHub refusée"
        elif self.refus_claude is not None and self.refus_claude == r["cle_claude"] + r["adresse_claude"]:
            etat = "clé Claude refusée"
        elif not r["cle_github"] and not r["cle_claude"]:
            etat = "clés à saisir"
        elif not r["cle_github"] and action_reglee(r):
            etat = "clé GitHub à saisir"
        elif not r["cle_claude"] and reveil_regle(r):
            etat = "clé Claude à saisir"
        elif soucis or not (action_reglee(r) or reveil_regle(r)):
            etat = "réglages incomplets"
        elif local is None:
            etat = "fuseau horaire inconnu"
        else:
            etat = "prêt"
        action = self.etat.d.get("action") or {}
        prochaine = None
        if local and action_reglee(r):
            heure, minute = (int(x) for x in r["heure_action"].split(":"))
            moment = local.replace(hour=heure, minute=minute, second=0, microsecond=0)
            if self.etat.d.get("action_jour") == local.date().isoformat() or local >= moment + FENETRE_ACTION:
                moment += timedelta(days=1)
            prochaine = moment.isoformat(timespec="minutes")
        reveil = self.etat.d.get("dernier_reveil") or {}
        attente = self.a_envoyer(maintenant)
        if not attente:
            self.statut.attributs.pop("reveil_attente", None)
        fin_pause = dans_pause(local, r["pauses"]) if local else None
        self.statut.mettre(
            etat,
            cle_github="à saisir" if not r["cle_github"] else self.cle_github_etat,
            cle_github_expire=self.cle_github_expire,
            cle_claude="à saisir" if not r["cle_claude"] else (
                "refusée" if etat == "clé Claude refusée" else "saisie"),
            action_github=r["action_github"] or None,
            action_heure=r["heure_action"] or None,
            action_prochaine=prochaine,
            action_derniere=action.get("lancee"),
            action_resultat=action.get("resultat"),
            action_lien=action.get("lien"),
            liste=r["liste"] or None,
            demandes_en_attente=len(self.etat.d["demandes"]),
            demandes_a_envoyer=len(attente),
            reveil_dernier=reveil.get("heure"),
            reveil_demandes=reveil.get("demandes"),
            reveil_session=reveil.get("session"),
            reveils_aujourd_hui=self.reveils_du_jour(local) if local else None,
            plafond_jour=r["plafond_jour"],
            pause=f"jusqu'à {fin_pause}" if fin_pause else None,
            reglages_a_revoir=soucis or None,
            probleme=self.dernier_probleme,
            fuseau=str(self.fuseau) if self.fuseau else None,
        )
        self.statut.publier()

    # -- un tour

    def tour(self) -> None:
        maintenant = self.horloge()
        self.traiter_entree(maintenant)
        self.relire_reglages(maintenant)
        local = self.heure_locale(maintenant)
        self.dernier_probleme = None
        try:
            self.verifier_github(maintenant)
            if local is not None and self.action_due(local):
                if not self.action_pas_avant or maintenant >= self.action_pas_avant:
                    self.lancer_action(maintenant)
            if local is not None:
                self.cloturer_action(local)
            self.suivre_action(maintenant)
        except Exception:  # noqa: BLE001
            log.exception("Souci du côté de l'action GitHub")
        try:
            self.suivre_liste(maintenant)
            self.peut_etre_reveille(maintenant, local)
        except Exception:  # noqa: BLE001
            log.exception("Souci du côté de la liste")
        self.etat.sauver()
        self.publier(maintenant, local)


def attendre(file: queue.Queue, secondes: float) -> None:
    """Attend, mais repart tout de suite si quelque chose arrive sur l'entrée standard."""
    fin = time.monotonic() + secondes
    while time.monotonic() < fin and file.empty():
        time.sleep(min(1.0, max(0.0, fin - time.monotonic())))


def principal() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%d/%m %H:%M:%S")
    memoire = Memoire()
    log.addHandler(memoire)
    DATA.mkdir(parents=True, exist_ok=True)
    reveil = Reveil(Statut(memoire))

    def arreter(*_):
        reveil.etat.sauver(force=True)
        sys.exit(0)

    signal.signal(signal.SIGTERM, arreter)
    threading.Thread(target=ecouter_entree, args=(reveil.file,), daemon=True).start()
    log.info("Réveil de Claude %s démarré.", VERSION)
    while True:
        try:
            reveil.tour()
        except Exception:  # noqa: BLE001
            log.exception("Erreur pendant un tour")
        attendre(reveil.file, TICK)


if __name__ == "__main__":
    principal()
