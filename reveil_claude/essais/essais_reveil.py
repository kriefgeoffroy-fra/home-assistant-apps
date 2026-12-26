#!/usr/bin/env python3
"""Essais de l'app Réveil de Claude, sans réseau : un faux Home Assistant, un faux GitHub et une
fausse API de Claude tournent sur 127.0.0.1, et l'horloge de l'app est réglée à la main.

    python3 reveil_claude/essais/essais_reveil.py
"""

from __future__ import annotations

import importlib.util
import io
import json
import logging
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

CLE_GITHUB = "cle-github-essai-bonne-0123"
CLE_CLAUDE = "cle-claude-essai-bonne-9876"
TRIG = "trig_01ESSAIABCDEFGH"


class Faux:
    """L'état des trois faux serveurs."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.options: dict = {}
        self.options_postees: list[dict] = []
        self.capteur: list[dict] = []
        self.elements: list[dict] = []
        self.fuseau = "Europe/Paris"
        self.cles_github = {CLE_GITHUB}
        self.cles_claude = {CLE_CLAUDE}
        self.lancements: list[dict] = []
        self.reponses_lancement: list[int] = []   # codes à renvoyer avant de réussir
        self.reponses_verif: list[int] = []       # pareil pour la vérification de la clé
        self.executions: list[dict] = []
        self.reveils: list[dict] = []
        self.reponses_reveil: list[tuple[int, dict]] = []
        self.horloge = None
        self.requetes: list[str] = []
        self.redirection = False


FAUX = Faux()


class Gestion(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def _repondre(self, code: int, corps=None, entetes: dict | None = None) -> None:
        donnees = json.dumps(corps).encode() if corps is not None else b""
        self.send_response(code)
        for cle, valeur in (entetes or {}).items():
            self.send_header(cle, valeur)
        if corps is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(donnees)))
        self.end_headers()
        self.wfile.write(donnees)

    def _lire(self):
        longueur = int(self.headers.get("Content-Length") or 0)
        brut = self.rfile.read(longueur) if longueur else b""
        return json.loads(brut) if brut else None

    def do_GET(self):  # noqa: N802
        self._traiter("GET")

    def do_POST(self):  # noqa: N802
        self._traiter("POST")

    def _traiter(self, methode: str) -> None:
        url = urlparse(self.path)
        chemin = url.path
        corps = self._lire() if methode == "POST" else None
        FAUX.requetes.append(f"{methode} {self.path}")
        auth = self.headers.get("Authorization", "")
        if chemin.startswith("/supervisor/") or chemin.startswith("/core/"):
            if auth != "Bearer essai-superviseur":
                return self._repondre(401, {"message": "non"})
        if chemin == "/supervisor/addons/self/info":
            return self._repondre(200, {"result": "ok", "data": {"options": FAUX.options}})
        if chemin == "/supervisor/addons/self/options":
            FAUX.options_postees.append(corps["options"])
            FAUX.options = corps["options"]
            return self._repondre(200, {"result": "ok", "data": {}})
        if chemin == "/core/api/config":
            return self._repondre(200, {"time_zone": FAUX.fuseau})
        if chemin == "/core/api/states/todo.pour_essai":
            return self._repondre(200, {"state": str(len(FAUX.elements))})
        if chemin == "/core/api/services/todo/get_items" and "return_response" in url.query:
            return self._repondre(200, {"changed_states": [], "service_response": {
                "todo.pour_essai": {"items": [dict(e, status="needs_action") for e in FAUX.elements]}}})
        if chemin == "/core/api/states/sensor.reveil_de_claude":
            FAUX.capteur.append(corps)
            return self._repondre(201, corps)
        if chemin.startswith("/github/"):
            if auth.removeprefix("Bearer ") not in FAUX.cles_github:
                return self._repondre(401, {"message": "Bad credentials"})
            entete = {"GitHub-Authentication-Token-Expiration": "2027-12-19 12:00:00 UTC"}
            base = "/github/repos/proprio/depot/actions/workflows/nuit.yml"
            if chemin == base and methode == "GET":
                if FAUX.reponses_verif:
                    return self._repondre(FAUX.reponses_verif.pop(0), {"message": "refus d'essai"}, entete)
                return self._repondre(200, {"id": 1, "name": "Relevé"}, entete)
            if chemin == base + "/dispatches" and methode == "POST":
                if FAUX.reponses_lancement:
                    return self._repondre(FAUX.reponses_lancement.pop(0), {"message": "panne"})
                FAUX.lancements.append({"corps": corps, "heure": FAUX.horloge()})
                FAUX.executions.insert(0, {"id": 100 + len(FAUX.lancements), "status": "queued",
                                           "conclusion": None, "html_url": "https://exemple/run",
                                           "created_at": FAUX.horloge().isoformat().replace("+00:00", "Z")})
                return self._repondre(204, None, entete)
            if chemin == base + "/runs":
                assert parse_qs(url.query).get("event") == ["workflow_dispatch"]
                return self._repondre(200, {"workflow_runs": FAUX.executions}, entete)
            return self._repondre(404, {"message": "Not Found"})
        if chemin == f"/v1/claude_code/routines/{TRIG}/fire":
            assert self.headers.get("anthropic-version"), "anthropic-version manquant"
            if auth.removeprefix("Bearer ") not in FAUX.cles_claude:
                return self._repondre(401, {"type": "error", "error": {"type": "authentication_error",
                                                                       "message": "invalid token"}})
            if FAUX.redirection:
                FAUX.redirection = False
                return self._repondre(307, {}, {"Location": f"http://127.0.0.1:{PORT}/ailleurs"})
            if FAUX.reponses_reveil:
                code, entetes = FAUX.reponses_reveil.pop(0)
                return self._repondre(code, {"type": "error", "error": {"type": "x", "message": "refus"}},
                                      entetes)
            FAUX.reveils.append({"texte": corps.get("text"), "heure": FAUX.horloge()})
            return self._repondre(200, {"type": "routine_fire", "claude_code_session_id": "session_essai",
                                        "claude_code_session_url": "https://exemple.invalid/session_essai"})
        return self._repondre(404, {"message": "inconnu"})


SERVEUR = ThreadingHTTPServer(("127.0.0.1", 0), Gestion)
PORT = SERVEUR.server_address[1]
threading.Thread(target=SERVEUR.serve_forever, daemon=True).start()

DOSSIER = tempfile.mkdtemp(prefix="reveil-essai-")
os.environ.update({
    "REVEIL_DATA": DOSSIER,
    "REVEIL_HA_URL": f"http://127.0.0.1:{PORT}/core/api",
    "REVEIL_SUPERVISOR_URL": f"http://127.0.0.1:{PORT}/supervisor",
    "REVEIL_GITHUB_API": f"http://127.0.0.1:{PORT}/github",
    "REVEIL_ESSAI": "1",
    "SUPERVISOR_TOKEN": "essai-superviseur",
})
SOURCE = Path(__file__).resolve().parents[1] / "rootfs" / "opt" / "reveil" / "reveil.py"
spec = importlib.util.spec_from_file_location("reveil", SOURCE)
reveil = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reveil)

JOURNAL = io.StringIO()
logging.basicConfig(level=logging.INFO, stream=JOURNAL, format="%(levelname)s %(message)s")


def utc(texte: str) -> datetime:
    return datetime.fromisoformat(texte).replace(tzinfo=timezone.utc)


class Horloge:
    def __init__(self, depart: datetime) -> None:
        self.moment = depart

    def __call__(self) -> datetime:
        return self.moment

    def avancer(self, **duree) -> None:
        self.moment += timedelta(**duree)


def options(**autres) -> dict:
    base = {
        "cle_github": CLE_GITHUB,
        "cle_claude": CLE_CLAUDE,
        "depot_github": "proprio/depot",
        "action_github": "nuit.yml",
        "entrees_action": ["mode=auto"],
        "heure_action": "05:30",
        "adresse_claude": f"http://127.0.0.1:{PORT}/v1/claude_code/routines/{TRIG}/fire",
        "liste": "todo.pour_essai",
        "pauses": ["07:00-08:00"],
        "attente_minutes": 2,
        "plafond_jour": 10,
    }
    base.update(autres)
    return base


class Base(unittest.TestCase):
    def preparer(self, depart: str, **autres) -> tuple:
        FAUX.reset()
        for fichier in Path(DOSSIER).glob("*"):
            fichier.unlink()
        FAUX.options = options(**autres)
        horloge = Horloge(utc(depart))
        FAUX.horloge = horloge
        memoire = reveil.Memoire()
        logging.getLogger("reveil").addHandler(memoire)
        app = reveil.Reveil(reveil.Statut(memoire), horloge=horloge)
        return app, horloge

    def tours(self, app, horloge, minutes: float, pas: float = 0.25) -> None:
        """Fait tourner l'app pendant un certain temps, un tour tous les « pas » minutes."""
        fin = horloge.moment + timedelta(minutes=minutes)
        while horloge.moment < fin:
            app.tour()
            horloge.avancer(minutes=pas)


class Action(Base):
    def test_part_a_l_heure_en_hiver_une_fois_par_jour(self):
        app, h = self.preparer("2026-12-19T04:28:00")          # 5 h 28 à Paris
        self.tours(app, h, 1.5)
        self.assertEqual(FAUX.lancements, [])
        self.tours(app, h, 10)
        self.assertEqual(len(FAUX.lancements), 1)
        lancement = FAUX.lancements[0]
        self.assertEqual(lancement["corps"], {"ref": "main", "inputs": {"mode": "auto"}})
        self.assertEqual(lancement["heure"].astimezone(reveil.ZoneInfo("Europe/Paris")).strftime("%H:%M"), "05:30")
        h.avancer(days=1, minutes=-20)
        self.tours(app, h, 15)
        self.assertEqual(len(FAUX.lancements), 2)

    def test_part_a_l_heure_en_ete(self):
        app, h = self.preparer("2027-07-01T03:29:00")          # 5 h 29 à Paris, heure d'été
        self.tours(app, h, 3)
        self.assertEqual(len(FAUX.lancements), 1)
        self.assertEqual(FAUX.lancements[0]["heure"].strftime("%H:%M"), "03:30")

    def test_reprend_apres_une_panne_de_github(self):
        app, h = self.preparer("2026-12-19T04:29:30")
        FAUX.reponses_lancement = [500, 502]
        self.tours(app, h, 5)
        self.assertEqual(len(FAUX.lancements), 1)
        self.assertGreaterEqual(FAUX.lancements[0]["heure"], utc("2026-12-19T04:32:00"))

    def test_github_injoignable_toute_la_fenetre(self):
        app, h = self.preparer("2026-12-19T04:29:30")
        FAUX.reponses_lancement = [503] * 100
        self.tours(app, h, 30)
        self.assertEqual(FAUX.lancements, [])
        self.assertIn("pas partie", app.etat.d["action"]["resultat"])
        self.assertEqual(app.etat.d["action_jour"], "2026-12-19")

    def test_suit_l_execution_jusqu_a_la_fin(self):
        app, h = self.preparer("2026-12-19T04:29:30")
        self.tours(app, h, 2)
        self.assertEqual(app.etat.d["action"]["resultat"], "en cours")
        FAUX.executions[0].update(status="completed", conclusion="success")
        self.tours(app, h, 3)
        self.assertEqual(app.etat.d["action"]["resultat"], "réussie")
        self.assertEqual(FAUX.capteur[-1]["attributes"]["action_resultat"], "réussie")

    def test_cle_github_refusee(self):
        app, h = self.preparer("2026-12-19T04:18:00", cle_github="cle-github-mauvaise")
        self.tours(app, h, 20)
        self.assertEqual(FAUX.lancements, [])
        self.assertEqual(FAUX.capteur[-1]["state"], "clé GitHub refusée")
        FAUX.options["cle_github"] = CLE_GITHUB                 # nouvelle clé saisie dans l'app
        self.tours(app, h, 3)
        self.assertEqual(len(FAUX.lancements), 1)

    def test_refus_passager_la_veille(self):
        app, h = self.preparer("2026-12-18T21:47:00")          # 22 h 47 à Paris
        FAUX.reponses_verif = [403]
        self.tours(app, h, 2)
        self.assertEqual(FAUX.capteur[-1]["state"], "clé GitHub refusée")
        self.assertIn("refus d'essai", " ".join(FAUX.capteur[-1]["attributes"]["journal"]))
        self.tours(app, h, 60)                                 # revérifiée au bout d'une heure
        self.assertEqual(FAUX.capteur[-1]["state"], "prêt")
        self.assertEqual(FAUX.capteur[-1]["attributes"]["cle_github"], "valable")
        self.tours(app, h, 6 * 60, pas=1)                      # jusqu'à 5 h 49
        self.assertEqual(len(FAUX.lancements), 1)

    def test_part_meme_si_la_verification_reste_refusee(self):
        app, h = self.preparer("2026-12-19T04:00:00")
        FAUX.reponses_verif = [403] * 100
        self.tours(app, h, 28)
        self.assertEqual(FAUX.capteur[-1]["state"], "clé GitHub refusée")
        self.tours(app, h, 4)
        self.assertEqual(len(FAUX.lancements), 1)
        self.assertEqual(FAUX.capteur[-1]["state"], "prêt")

    def test_refus_passager_a_l_heure(self):
        app, h = self.preparer("2026-12-19T04:29:30")
        FAUX.reponses_lancement = [403, 404, 401]
        self.tours(app, h, 12)
        self.assertEqual(len(FAUX.lancements), 1)
        self.assertGreaterEqual(FAUX.lancements[0]["heure"], utc("2026-12-19T04:39:00"))  # trois minutes d'écart
        self.assertEqual(app.etat.d["action"]["resultat"], "en cours")
        self.assertEqual(FAUX.capteur[-1]["state"], "prêt")

    def test_refus_toute_la_fenetre_puis_le_lendemain(self):
        app, h = self.preparer("2026-12-19T04:29:30")
        FAUX.reponses_lancement = [403] * 100
        self.tours(app, h, 60)
        self.assertEqual(FAUX.lancements, [])
        essais = [r for r in FAUX.requetes if r.endswith("/dispatches")]
        self.assertEqual(len(essais), 7)                       # de 5 h 30 à 5 h 48, puis plus rien
        self.assertEqual(app.etat.d["action"]["resultat"], "pas partie ce matin (refusée par GitHub, code 403)")
        self.assertEqual(app.etat.d["action_jour"], "2026-12-19")
        FAUX.reponses_lancement = []
        self.tours(app, h, 24 * 60, pas=2)
        self.assertEqual(len(FAUX.lancements), 1)
        self.assertEqual(FAUX.lancements[0]["heure"].date().isoformat(), "2026-12-20")

    def test_un_refus_qui_dure_ne_remplit_pas_le_journal(self):
        app, h = self.preparer("2026-12-19T10:00:00")
        FAUX.reponses_verif = [403] * 100
        self.tours(app, h, 10 * 60, pas=1)
        verifs = [r for r in FAUX.requetes if r.endswith("/nuit.yml")]
        self.assertEqual(len(verifs), 10)                      # une par heure
        lignes = [x for x in FAUX.capteur[-1]["attributes"]["journal"] if "403" in x]
        self.assertEqual(len(lignes), 1)

    def test_lancement_a_la_main_leve_le_refus(self):
        app, h = self.preparer("2026-12-19T15:00:00")
        FAUX.reponses_verif = [403]
        self.tours(app, h, 1)
        self.assertEqual(FAUX.capteur[-1]["state"], "clé GitHub refusée")
        app.file.put({"commande": "lancer_action"})
        self.tours(app, h, 1)
        self.assertEqual(len(FAUX.lancements), 1)
        self.assertEqual(FAUX.capteur[-1]["state"], "prêt")

    def test_lit_l_expiration_de_la_cle(self):
        app, h = self.preparer("2026-12-19T10:00:00")
        self.tours(app, h, 1)
        attributs = FAUX.capteur[-1]["attributes"]
        self.assertEqual(attributs["cle_github"], "valable")
        self.assertEqual(attributs["cle_github_expire"], "2027-12-19 12:00:00 UTC")

    def test_lancement_a_la_main(self):
        app, h = self.preparer("2026-12-19T15:00:00")
        app.file.put({"commande": "lancer_action"})
        self.tours(app, h, 1)
        self.assertEqual(len(FAUX.lancements), 1)
        self.assertIsNone(app.etat.d["action_jour"])            # le passage programmé reste dû demain


class Liste(Base):
    def test_attend_puis_reveille_avec_les_identifiants(self):
        app, h = self.preparer("2026-12-19T09:00:00")
        self.tours(app, h, 1)
        FAUX.elements = [{"uid": "a1", "summary": "texte privé de la demande"}]
        self.tours(app, h, 1.5)
        self.assertEqual(FAUX.reveils, [])
        self.tours(app, h, 1)
        self.assertEqual(len(FAUX.reveils), 1)
        self.assertIn("a1", FAUX.reveils[0]["texte"])
        self.assertNotIn("texte privé", FAUX.reveils[0]["texte"])
        self.tours(app, h, 30)
        self.assertEqual(len(FAUX.reveils), 1)

    def test_relance_une_fois_puis_laisse_au_passage_programme(self):
        app, h = self.preparer("2026-12-19T09:00:00")
        FAUX.elements = [{"uid": "a1", "summary": "x"}]
        self.tours(app, h, 3)
        self.assertEqual(len(FAUX.reveils), 1)
        self.tours(app, h, 45)
        self.assertEqual(len(FAUX.reveils), 2)
        self.tours(app, h, 120)
        self.assertEqual(len(FAUX.reveils), 2)

    def test_demande_traitee_puis_nouvelle(self):
        app, h = self.preparer("2026-12-19T09:00:00")
        FAUX.elements = [{"uid": "a1", "summary": "x"}]
        self.tours(app, h, 3)
        FAUX.elements = []
        self.tours(app, h, 2)
        FAUX.elements = [{"uid": "b2", "summary": "y"}]
        self.tours(app, h, 3)
        self.assertEqual(len(FAUX.reveils), 2)
        self.assertIn("b2", FAUX.reveils[1]["texte"])
        self.assertNotIn("a1", FAUX.reveils[1]["texte"])

    def test_groupe_les_demandes_rapprochees(self):
        app, h = self.preparer("2026-12-19T09:00:00")
        FAUX.elements = [{"uid": "a1", "summary": "x"}]
        self.tours(app, h, 1)
        FAUX.elements.append({"uid": "b2", "summary": "y"})
        self.tours(app, h, 3)
        self.assertEqual(len(FAUX.reveils), 1)
        self.assertIn("a1", FAUX.reveils[0]["texte"])
        self.assertIn("b2", FAUX.reveils[0]["texte"])

    def test_ecart_entre_deux_reveils(self):
        app, h = self.preparer("2026-12-19T09:00:00")
        FAUX.elements = [{"uid": "a1", "summary": "x"}]
        self.tours(app, h, 2.5)                                # réveil à 9 h 02
        FAUX.elements.append({"uid": "b2", "summary": "y"})
        self.tours(app, h, 3)                                  # stable à 9 h 04 mais écart de 5 minutes
        self.assertEqual(len(FAUX.reveils), 1)
        self.tours(app, h, 3)
        self.assertEqual(len(FAUX.reveils), 2)
        self.assertIn("b2", FAUX.reveils[1]["texte"])
        self.assertNotIn("a1", FAUX.reveils[1]["texte"])

    def test_pause_du_passage_programme(self):
        app, h = self.preparer("2026-12-19T06:15:00")          # 7 h 15 à Paris
        FAUX.elements = [{"uid": "a1", "summary": "x"}]
        self.tours(app, h, 40)                                 # jusqu'à 7 h 55
        self.assertEqual(FAUX.reveils, [])
        self.assertEqual(FAUX.capteur[-1]["attributes"]["pause"], "jusqu'à 08:00")
        self.tours(app, h, 10)
        self.assertEqual(len(FAUX.reveils), 1)
        self.assertGreaterEqual(FAUX.reveils[0]["heure"], utc("2026-12-19T07:00:00"))

    def test_plafond_du_jour(self):
        app, h = self.preparer("2026-12-19T09:00:00", plafond_jour=2)
        for numero in range(4):
            FAUX.elements = [{"uid": f"u{numero}", "summary": "x"}]
            self.tours(app, h, 10)
        self.assertEqual(len(FAUX.reveils), 2)
        self.assertEqual(FAUX.capteur[-1]["attributes"]["reveil_attente"], "plafond du jour atteint")

    def test_trop_de_reveils_attend_le_delai_demande(self):
        app, h = self.preparer("2026-12-19T09:00:00")
        FAUX.reponses_reveil = [(429, {"Retry-After": "600"})]
        FAUX.elements = [{"uid": "a1", "summary": "x"}]
        self.tours(app, h, 9)
        self.assertEqual(FAUX.reveils, [])
        self.tours(app, h, 5)
        self.assertEqual(len(FAUX.reveils), 1)

    def test_cle_claude_refusee_puis_changee(self):
        app, h = self.preparer("2026-12-19T09:00:00", cle_claude="cle-claude-mauvaise")
        FAUX.elements = [{"uid": "a1", "summary": "x"}]
        self.tours(app, h, 10)
        self.assertEqual(FAUX.reveils, [])
        self.assertEqual(FAUX.capteur[-1]["state"], "clé Claude refusée")
        FAUX.options["cle_claude"] = CLE_CLAUDE
        self.tours(app, h, 3)
        self.assertEqual(len(FAUX.reveils), 1)

    def test_ne_suit_pas_une_redirection(self):
        app, h = self.preparer("2026-12-19T09:00:00")
        FAUX.redirection = True
        FAUX.elements = [{"uid": "a1", "summary": "x"}]
        self.tours(app, h, 3)
        self.assertFalse(any("/ailleurs" in r for r in FAUX.requetes))
        self.assertEqual(FAUX.reveils, [])
        self.tours(app, h, 5)
        self.assertEqual(len(FAUX.reveils), 1)

    def test_sans_cle_claude_rien_ne_part(self):
        app, h = self.preparer("2026-12-19T09:00:00", cle_claude="")
        FAUX.elements = [{"uid": "a1", "summary": "x"}]
        self.tours(app, h, 10)
        self.assertEqual(FAUX.reveils, [])
        self.assertEqual(FAUX.capteur[-1]["state"], "clé Claude à saisir")

    def test_adresse_hors_anthropic_refusee(self):
        app, h = self.preparer("2026-12-19T09:00:00", adresse_claude="https://exemple.com/v1/fire")
        FAUX.elements = [{"uid": "a1", "summary": "x"}]
        self.tours(app, h, 10)
        self.assertEqual(FAUX.reveils, [])
        self.assertIn("adresse de la tâche de Claude à régler",
                      FAUX.capteur[-1]["attributes"]["reglages_a_revoir"])


class Reglages(Base):
    def test_entree_standard_sans_les_cles(self):
        app, h = self.preparer("2026-12-19T09:00:00")
        app.file.put({"heure_action": "06:10", "cle_github": "cle-github-volee", "cle_claude": "cle-claude-volee"})
        self.tours(app, h, 0.5)
        self.assertEqual(FAUX.options_postees[-1]["heure_action"], "06:10")
        self.assertEqual(FAUX.options_postees[-1]["cle_github"], CLE_GITHUB)
        self.assertEqual(FAUX.options_postees[-1]["cle_claude"], CLE_CLAUDE)
        self.assertEqual(app.reglages["heure_action"], "06:10")

    def test_pauses(self):
        paris = reveil.ZoneInfo("Europe/Paris")
        self.assertEqual(reveil.dans_pause(datetime(2026, 12, 19, 7, 0, tzinfo=paris), ["07:00-08:00"]), "08:00")
        self.assertIsNone(reveil.dans_pause(datetime(2026, 12, 19, 8, 0, tzinfo=paris), ["07:00-08:00"]))
        self.assertEqual(reveil.dans_pause(datetime(2026, 12, 19, 23, 30, tzinfo=paris), ["23:00-06:00"]), "06:00")
        self.assertEqual(reveil.dans_pause(datetime(2026, 12, 19, 5, 59, tzinfo=paris), ["23:00-06:00"]), "06:00")
        self.assertIsNone(reveil.dans_pause(datetime(2026, 12, 19, 12, 0, tzinfo=paris), ["23:00-06:00", "mauvais"]))

    def test_aucune_cle_dans_le_capteur_ni_le_journal(self):
        app, h = self.preparer("2026-12-19T04:29:00", cle_claude="cle-claude-mauvaise")
        FAUX.elements = [{"uid": "a1", "summary": "x"}]
        self.tours(app, h, 15)
        tout = json.dumps(FAUX.capteur, ensure_ascii=False) + JOURNAL.getvalue()
        for cle in (CLE_GITHUB, CLE_CLAUDE, "cle-claude-mauvaise"):
            self.assertNotIn(cle, tout)
        self.assertTrue(FAUX.lancements)


if __name__ == "__main__":
    unittest.main(verbosity=2)
