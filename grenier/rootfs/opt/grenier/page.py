"""La page de l'app, ouverte depuis Home Assistant (ingress) : c'est lui qui vérifie qui entre.

Les douze mots n'existent ici qu'en mémoire : montrés à la création, ou tapés pour ouvrir une copie,
puis oubliés au bout de quelques minutes. Ils ne s'écrivent ni sur le disque ni dans le journal.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import grenier as c
import sceau

PORT = int(os.environ.get("GRENIER_PORT", "8099"))
PERMIS = {"172.30.32.2"} | ({"127.0.0.1"} if c.ESSAI else set())       # la porte d'entrée de Home Assistant, et elle seule
DUREE = 15 * 60                                                        # une clé ouverte, ou des mots à noter, s'oublient après 15 minutes
PAGE = (Path(__file__).parent / "page.html").read_bytes()
SCRIPT = base64.b64encode(hashlib.sha256(re.search(rb"<script>(.*)</script>", PAGE, re.S)[1]).digest()).decode()
# Un seul script a le droit de tourner, celui de la page, reconnu à son empreinte ; elle ne parle qu'à l'app et ne s'affiche que dans Home Assistant.
REGLES = (f"default-src 'none'; script-src 'sha256-{SCRIPT}'; style-src 'unsafe-inline'; connect-src 'self'; form-action 'none'; base-uri 'none'; "
          "frame-ancestors 'self'; require-trusted-types-for 'script'; trusted-types 'none'")
log = logging.getLogger("page")


class Seances:
    """Ce qui ne doit vivre que quelques minutes, en mémoire."""

    def __init__(self) -> None:
        self.verrou, self.d = threading.Lock(), {}

    def ouvrir(self, contenu) -> str:
        numero = secrets.token_urlsafe(24)
        with self.verrou:
            self._oublier()
            self.d[numero] = (time.monotonic() + DUREE, contenu)
        minuteur = threading.Timer(DUREE + 1, self.oublier)    # à l'heure, même si plus personne ne regarde la page
        minuteur.daemon = True
        minuteur.start()
        return numero

    def lire(self, numero, genre):
        with self.verrou:
            self._oublier()
            trouve = self.d.get(str(numero))
        return trouve[1] if trouve and isinstance(trouve[1], genre) else None

    def fermer(self, numero) -> None:
        with self.verrou:
            self.d.pop(str(numero), None)

    def oublier(self) -> None:
        with self.verrou:
            self._oublier()

    def _oublier(self) -> None:
        for numero in [n for n, (fin, _) in self.d.items() if fin < time.monotonic()]:
            del self.d[numero]


class Naissance(dict):
    """Une clé montrée, pas encore confirmée."""


class Ouverture(dict):
    """Une clé ouverte par ses mots, pour reprendre des fichiers."""


class Defaut(Exception):
    pass


def en_cle(chemin: bytes) -> str:
    """Un chemin tel qu'il est sur le serveur, quel que soit son alphabet, pour le mettre dans une adresse."""
    return base64.urlsafe_b64encode(chemin).decode().rstrip("=")


def de_cle(cle: str | None) -> bytes:
    try:
        return base64.urlsafe_b64decode((cle or "") + "=" * (-len(cle or "") % 4))
    except ValueError as err:
        raise Defaut("chemin illisible") from err


def servir(grenier: c.Grenier) -> ThreadingHTTPServer:
    seances = Seances()

    def lancer(travail, *args) -> None:
        if grenier.occupe.locked():
            raise Defaut("Un travail est déjà en cours, réessayer quand il est fini.")
        threading.Thread(target=travail, args=args, daemon=True).start()

    def cle_des_mots(texte):
        try:
            return sceau.cle_privee(sceau.entropie_de(str(texte or "")))
        except sceau.MotsFaux as err:
            raise Defaut(str(err)) from err

    def copies_de(empreinte: str) -> list[dict]:
        sources = []
        for dossier in sorted(p for p in c.GRENIER.iterdir() if p.is_dir()) if c.GRENIER.is_dir() else []:
            magasin = c.Magasin(dossier.name)                  # une fiche abîmée se passe, les autres copies restent là
            fiches = [(n, f) for n in reversed(magasin.noms()) if (f := magasin.fiche(n))]
            copies = [{"nom": n, "le": f["le"], "fichiers": f["fichiers"], "octets": f["octets"], "incomplete": bool(f.get("incomplet"))}
                      for n, f in fiches if f["cle"] == empreinte]
            if copies:
                sources.append({"nom": dossier.name, "copies": copies})
        return sources

    # -- les gestes de la page

    def cle(d: dict) -> dict:
        geste = d.get("geste")
        if geste == "nouvelle":
            if (grenier.d["cle"] or grenier.cle_perdue()) and d.get("remplacer") is not True:
                raise Defaut("Il y a déjà une clé : redonner ses douze mots.")
            mots = sceau.mots_nouveaux()
            demandes = sorted(secrets.SystemRandom().sample(range(1, sceau.NOMBRE_MOTS + 1), 3))
            return {"seance": seances.ouvrir(Naissance(mots=mots, demandes=demandes)), "mots": mots, "demandes": demandes}
        if geste == "confirmer":
            n = seances.lire(d.get("seance"), Naissance)
            if not n:
                raise Defaut("Ces mots ont expiré : recommencer avec une nouvelle clé.")
            reponses = d.get("reponses") or {}
            for rang in n["demandes"]:
                if sceau.sans_accent(str(reponses.get(str(rang)) or "")) != sceau.sans_accent(n["mots"][rang - 1]):
                    raise Defaut(f"Le mot n° {rang} n'est pas le bon. Relire ce qui est noté.")
            if grenier.occupe.locked():
                raise Defaut("Un travail est en cours, valider quand il est fini.")
            grenier.garder_cle(sceau.point(cle_des_mots(" ".join(n["mots"]))))
            seances.fermer(d.get("seance"))
            return {"fait": True}
        if geste == "reprendre":
            publique = sceau.point(cle_des_mots(d.get("mots")))
            if grenier.d["cle"] and grenier.d["cle"]["empreinte"] != sceau.empreinte(publique) and d.get("remplacer") is not True:
                raise Defaut("Ces mots sont ceux d'une autre clé.")
            if not grenier.d["cle"] or grenier.d["cle"]["empreinte"] != sceau.empreinte(publique):
                grenier.garder_cle(publique)
            return {"fait": True}
        raise Defaut("geste inconnu")

    def travail(d: dict) -> dict:
        if d.get("quoi") == "collecter":
            if not grenier.d["cle"] or grenier.situation(grenier.horloge()) == "à régler":
                raise Defaut("Pas encore possible : l'app n'est pas réglée.")
            lancer(grenier.passer)
        elif d.get("quoi") == "accepter":
            nom = str(d.get("source") or "")
            if nom not in {s["nom"] for s in grenier.reglages["sources"]}:
                raise Defaut("Cette source n'est plus dans les réglages.")
            if grenier.occupe.locked():
                raise Defaut("Un travail est déjà en cours, réessayer quand il est fini.")
            if not grenier.accepter(nom, str(d.get("copie") or "")):
                raise Defaut("Une autre copie est passée depuis : relire ce qui manque avant de le dire normal.")
            lancer(grenier.passer, [nom])
        elif d.get("quoi") == "controler":
            privee = cle_des_mots(d.get("mots"))
            if not copies_de(sceau.empreinte(sceau.point(privee))):
                raise Defaut("Ces mots forment une clé, mais aucune copie n'est fermée avec elle.")
            lancer(grenier.controler, privee)
        else:
            raise Defaut("travail inconnu")
        return {"fait": True}

    def ouvrir(d: dict) -> dict:
        privee = cle_des_mots(d.get("mots"))
        sources = copies_de(sceau.empreinte(sceau.point(privee)))
        if not sources:
            raise Defaut("Ces mots forment une clé, mais aucune copie n'est fermée avec elle.")
        return {"seance": seances.ouvrir(Ouverture(privee=privee)), "sources": sources}

    def fermer(d: dict) -> dict:
        seances.fermer(d.get("seance"))
        return {"fait": True}

    def choisie(q: dict):
        o = seances.lire(q.get("seance"), Ouverture)
        if not o:
            raise Defaut("La clé s'est refermée : retaper les douze mots.")
        nom, copie = q.get("source") or "", q.get("copie") or ""
        if not c.RE_NOM.match(nom) or not c.RE_PHOTO.match(copie) or not (c.GRENIER / nom / "copies" / f"{copie}.sceau").is_file():
            raise Defaut("Cette copie n'existe plus.")
        if o.get("vue") != (nom, copie):                       # la liste se déchiffre une fois, puis reste en mémoire avec la clé
            try:
                o["lignes"], o["vue"] = c.lire_manifeste(c.Magasin(nom), copie, o["privee"]), (nom, copie)
            except c.ILLISIBLE as err:
                raise Defaut("La liste de cette copie est abîmée : essayer une copie d'un autre jour.") from err
        return o["privee"], nom, copie, o["lignes"]

    def fichiers(q: dict) -> dict:
        *_, lignes = choisie(q)
        dossier, cherche = de_cle(q.get("dossier")).strip(b"/"), (q.get("cherche") or "").strip().lower()
        sorties: dict[bytes, dict] = {}
        for x in lignes:
            chemin, pris = x["c"], x["g"] in "fb" and "i" in x
            if cherche:
                if pris and cherche in chemin.decode("utf-8", "replace").lower():
                    sorties[chemin] = {"genre": "fichier", "octets": x["t"], "le": x["m"]}
                continue
            if dossier and not chemin.startswith(dossier + b"/"):
                continue
            tete, barre, _ = chemin[len(dossier) + 1 if dossier else 0:].partition(b"/")
            la = dossier + b"/" + tete if dossier else tete
            if barre or x["g"] == "d":
                s = sorties.setdefault(la, {"genre": "dossier", "octets": 0, "fichiers": 0})
                if s["genre"] == "dossier":
                    s["octets"] += x["t"] if pris else 0
                    s["fichiers"] += pris
            elif pris:
                sorties[la] = {"genre": "fichier", "octets": x["t"], "le": x["m"]}
        montre = sorted(sorties.items(), key=lambda s: (s[1]["genre"] != "dossier", s[0].lower()))
        parent = dossier.rpartition(b"/")[0]
        return {"dossier": dossier.decode("utf-8", "replace"), "parent": en_cle(parent), "total": len(montre), "lignes": [
            {**s, "cle": en_cle(chemin), "nom": (chemin if cherche else chemin.rpartition(b"/")[2]).decode("utf-8", "replace")} for chemin, s in montre[:1000]]}

    class Porte(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version, sys_version = "Grenier", ""

        def log_message(self, *_):
            pass

        def refuser(self) -> bool:
            if self.client_address[0] in PERMIS:
                return False
            self.close_connection = True
            self.repondre(403, b"", "text/plain")
            return True

        def repondre(self, code: int, corps: bytes, genre: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", genre)
            self.send_header("Content-Length", str(len(corps)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if genre.startswith("text/html"):
                self.send_header("Content-Security-Policy", REGLES)
            self.end_headers()
            self.wfile.write(corps)

        def json(self, objet: dict, code: int = 200) -> None:
            self.repondre(code, json.dumps(objet, ensure_ascii=False, default=str).encode(), "application/json; charset=utf-8")

        def faire(self, geste, *args) -> None:
            try:
                self.json(geste(*args))
            except Defaut as err:
                self.json({"defaut": str(err)}, 400)
            except Exception as err:  # noqa: BLE001 - jamais de détail : il pourrait porter un nom de fichier
                log.error("La page n'a pas pu répondre (%s).", type(err).__name__)
                self.json({"defaut": "L'app n'a pas pu répondre."}, 500)

        def do_GET(self):  # noqa: N802
            if self.refuser():
                return
            url = urllib.parse.urlsplit(self.path)
            ou, q = url.path.rsplit("/", 1)[-1], dict(urllib.parse.parse_qsl(url.query))
            if ou == "":
                self.repondre(200, PAGE, "text/html; charset=utf-8")
            elif ou == "etat":
                self.faire(lambda: {**grenier.tableau(), "https": self.headers.get("X-Forwarded-Proto", "https") == "https"})
            elif ou == "fichiers":
                self.faire(fichiers, q)
            elif ou == "prendre":
                self.prendre(q)
            else:
                self.json({"defaut": "introuvable"}, 404)

        def do_POST(self):  # noqa: N802
            if self.refuser():
                return
            longueur = int(self.headers.get("Content-Length") or 0)
            if longueur > 20_000 or self.headers.get("X-Grenier-Page") != "1":      # une page d'ailleurs ne peut pas poser cet en-tête
                self.close_connection = True
                self.json({"defaut": "demande refusée"}, 400)
                return
            try:
                d = json.loads(self.rfile.read(longueur) or b"{}")
            except ValueError:
                d = None
            geste = {"cle": cle, "travail": travail, "ouvrir": ouvrir, "fermer": fermer}.get(self.path.rsplit("/", 1)[-1])
            if not isinstance(d, dict) or not geste:
                self.json({"defaut": "demande illisible"}, 400)
                return
            self.faire(geste, d)

        def prendre(self, q: dict) -> None:
            """Un dossier part en archive .tar.gz, un fichier seul tel quel, après vérification."""
            try:
                privee, nom, copie, lignes = choisie(q)
                chemin, magasin = de_cle(q.get("chemin")).strip(b"/"), c.Magasin(nom)
                seul = next((x for x in lignes if x["c"] == chemin and "i" in x), None) if chemin else None
                if chemin and not seul and not any(x["c"] == chemin or x["c"].startswith(chemin + b"/") for x in lignes):
                    raise Defaut("Ce fichier n'est pas dans cette copie.")
                if seul and not c.verifier(magasin, seul, privee):
                    raise Defaut("Ce fichier ne s'ouvre pas dans cette copie : essayer une copie d'un autre jour.")
            except Defaut as err:
                self.json({"defaut": str(err)}, 400)
                return
            self.close_connection = True                       # la longueur d'une archive n'est pas connue d'avance : la fin de la connexion la finit
            try:
                court = re.sub(r"[^A-Za-z0-9._-]+", "-", chemin.rpartition(b"/")[2].decode("utf-8", "replace")).strip("-") or nom
                titre = court if seul else f"{court}-{copie[:8]}.tar.gz"
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{titre}"')
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Connection", "close")
                if seul:
                    self.send_header("Content-Length", str(seul["t"]))
                self.end_headers()
                if seul:
                    with open(magasin.chemin(seul["i"]), "rb") as f:
                        for morceau in sceau.ouvrir(f, privee):
                            self.wfile.write(morceau)
                else:
                    repris, manquants = c.extraire(magasin, lignes, privee, chemin, self.wfile)
                    log.info("%s : archive rendue, %d fichiers, %d manquants.", nom, repris, manquants)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as err:  # noqa: BLE001
                log.error("Reprise coupée en route (%s) : l'archive n'a pas son bilan.", type(err).__name__)

    class Serveur(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, *_):
            pass

    serveur = Serveur(("0.0.0.0", PORT), Porte)
    threading.Thread(target=serveur.serve_forever, daemon=True).start()
    return serveur
