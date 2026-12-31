"""Le sceau du grenier : la clé en douze mots, et les fichiers scellés.

La clé privée tient dans douze mots français (128 bits tirés au hasard, liste et contrôle de
la norme BIP 39). L'app ne garde que la clé publique qui en découle : elle sait dire au serveur
pour qui chiffrer, pas ouvrir ce qu'elle reçoit.

Un fichier scellé (P-256, HKDF-SHA256, AES-256-GCM) :

    "GRE1"                       4 octets
    clé publique éphémère        65 octets, non compressée, une par fichier
    morceaux                     1 Mo de contenu au plus, puis 16 octets de contrôle

    clé AES   = HKDF(secret partagé, sel = éphémère + clé publique, info = "grenier v1")
    nonce     = numéro du morceau (8 octets) + trois zéros + 1 pour le dernier morceau, 0 sinon

Le nonce du dernier morceau empêche de raccourcir un fichier sans que cela se voie.
"""

from __future__ import annotations

import difflib
import hashlib
import os
import struct
import unicodedata
from pathlib import Path
from typing import BinaryIO, Iterator

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIE = b"GRE1"
MORCEAU = 1 << 20
ENTETE = 69
ORDRE = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551     # nombre de clés de P-256
NOMBRE_MOTS = 12


class MotsFaux(ValueError):
    """Les mots donnés ne forment pas une clé : le message dit pourquoi, sans les répéter tous."""


class SceauFaux(ValueError):
    """Le fichier scellé est abîmé, coupé, ou scellé pour une autre clé."""


def sans_accent(mot: str) -> str:
    mot = unicodedata.normalize("NFKD", mot.lower().replace("œ", "oe").replace("æ", "ae"))
    return "".join(c for c in mot if c.isalpha() and c.isascii())


LISTE = [unicodedata.normalize("NFC", m) for m in
         (Path(__file__).parent / "mots.txt").read_text(encoding="utf-8").split()]
RANG = {sans_accent(m): i for i, m in enumerate(LISTE)}
if len(LISTE) != 2048 or len(RANG) != 2048:
    raise RuntimeError("liste de mots abîmée")


def mots_de(entropie: bytes) -> list[str]:
    controle = hashlib.sha256(entropie).digest()[0] >> 4
    nombre = int.from_bytes(entropie, "big") << 4 | controle
    return [LISTE[nombre >> 11 * (NOMBRE_MOTS - 1 - i) & 2047] for i in range(NOMBRE_MOTS)]


def mots_nouveaux() -> list[str]:
    return mots_de(os.urandom(16))


def entropie_de(texte: str) -> bytes:
    """Les 16 octets derrière douze mots tapés à la main : accents, majuscules et ponctuation ne comptent pas."""
    mots = [m for m in (sans_accent(x) for x in texte.replace(",", " ").replace(";", " ").split()) if m]
    if len(mots) != NOMBRE_MOTS:
        raise MotsFaux(f"Il faut douze mots, il y en a {len(mots)}.")
    nombre = 0
    for i, mot in enumerate(mots, 1):
        rang = RANG.get(mot)
        if rang is None:
            proche = difflib.get_close_matches(mot, RANG, n=1, cutoff=0.7)
            suite = f" Peut-être « {LISTE[RANG[proche[0]]]} » ?" if proche else ""
            raise MotsFaux(f"Le mot n° {i} n'est pas dans la liste.{suite}")
        nombre = nombre << 11 | rang
    entropie = (nombre >> 4).to_bytes(16, "big")
    if nombre & 15 != hashlib.sha256(entropie).digest()[0] >> 4:
        raise MotsFaux("Ces douze mots ne vont pas ensemble : un mot est faux, ou deux sont inversés.")
    return entropie


def cle_privee(entropie: bytes) -> ec.EllipticCurvePrivateKey:
    large = HKDF(algorithm=hashes.SHA256(), length=48, salt=b"grenier v1", info=b"cle privee").derive(entropie)
    return ec.derive_private_key(int.from_bytes(large, "big") % (ORDRE - 1) + 1, ec.SECP256R1())


def cle_d_un_instant() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def point(cle: ec.EllipticCurvePrivateKey | ec.EllipticCurvePublicKey) -> bytes:
    publique = cle.public_key() if isinstance(cle, ec.EllipticCurvePrivateKey) else cle
    return publique.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def empreinte(publique: bytes) -> str:
    return hashlib.sha256(publique).hexdigest()[:16]


def taille_scellee(taille: int) -> int:
    return ENTETE + taille + 16 * max(1, (taille + MORCEAU - 1) // MORCEAU)


def _cle_aes(secret: bytes, ephemere: bytes, publique: bytes) -> AESGCM:
    return AESGCM(HKDF(algorithm=hashes.SHA256(), length=32, salt=ephemere + publique, info=b"grenier v1").derive(secret))


def _nonce(numero: int, dernier: bool) -> bytes:
    return struct.pack(">Q", numero) + b"\0\0\0" + (b"\1" if dernier else b"\0")


def lire_exact(flux: BinaryIO, nombre: int) -> bytes:
    """Lit nombre octets, moins seulement si le flux finit avant."""
    morceaux, reste = [], nombre
    while reste:
        lu = flux.read(reste)
        if not lu:
            break
        morceaux.append(lu)
        reste -= len(lu)
    return b"".join(morceaux)


def ouvrir(flux: BinaryIO, privee: ec.EllipticCurvePrivateKey) -> Iterator[bytes]:
    """Le contenu d'un fichier scellé, morceau par morceau. Un défaut lève SceauFaux avant de rendre le morceau en cause."""
    entete = lire_exact(flux, ENTETE)
    if len(entete) != ENTETE or entete[:4] != MAGIE:
        raise SceauFaux("ce n'est pas un fichier scellé")
    try:
        ephemere = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), entete[4:])
    except ValueError as err:
        raise SceauFaux("en-tête abîmé") from err
    aes = _cle_aes(privee.exchange(ec.ECDH(), ephemere), entete[4:], point(privee))
    numero, bloc = 0, lire_exact(flux, MORCEAU + 16)
    while True:
        suivant = lire_exact(flux, MORCEAU + 16) if len(bloc) == MORCEAU + 16 else b""
        if len(bloc) < 16:
            raise SceauFaux("fichier coupé")
        try:
            clair = aes.decrypt(_nonce(numero, not suivant), bloc, None)
        except InvalidTag as err:
            raise SceauFaux("contenu abîmé, coupé ou scellé pour une autre clé") from err
        yield clair
        if not suivant:
            return
        numero, bloc = numero + 1, suivant


def sceller(contenu: bytes, publique: bytes) -> bytes:
    """Le même sceau que celui du serveur. Sert aux essais."""
    ephemere = cle_d_un_instant()
    destinataire = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), publique)
    aes = _cle_aes(ephemere.exchange(ec.ECDH(), destinataire), point(ephemere), publique)
    morceaux = [contenu[i:i + MORCEAU] for i in range(0, len(contenu), MORCEAU)] or [b""]
    return MAGIE + point(ephemere) + b"".join(
        aes.encrypt(_nonce(n, n == len(morceaux) - 1), m, None) for n, m in enumerate(morceaux))
