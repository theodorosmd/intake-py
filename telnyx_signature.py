"""Vérifie qu'un webhook vient bien de Telnyx (signature Ed25519).

Telnyx signe « {horodatage}|{corps brut} » avec une clé privée à lui ; on vérifie avec la clé
publique de notre compte (portail Telnyx, Keys & Credentials, Public Key). Sans cette
vérification, n'importe qui peut poster un faux événement sur l'URL publique.

Variables : TELNYX_PUBLIC_KEY (obligatoire, base64). WEBHOOK_SIGNATURE_OFF=1 désactive la
vérification pour déboguer en local uniquement.
"""

import base64
import binascii
import json
import logging
import os
import time

from fastapi import HTTPException, Request
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

logger = logging.getLogger("uvicorn.error")

TOLERANCE_SECONDES = 300  # au-delà, la requête est rejetée (rejeu d'une capture ancienne)
_VUS: dict[str, float] = {}  # identifiant d'événement -> instant de réception


def deja_vu(identifiant: str | None, maintenant: float | None = None) -> bool:
    """Un événement signé peut être rejoué tel quel pendant TOLERANCE_SECONDES, et Telnyx renvoie
    lui-même un webhook resté sans réponse : on ne traite qu'une fois chaque identifiant.
    (Mémoire du processus : avec plusieurs copies, un rejeu sur une autre copie passerait.)"""
    if not identifiant:
        return False
    instant = maintenant if maintenant is not None else time.time()
    for ancien in [i for i, t in _VUS.items() if instant - t > 2 * TOLERANCE_SECONDES]:
        del _VUS[ancien]
    if identifiant in _VUS:
        return True
    _VUS[identifiant] = instant
    return False


class SignatureInvalide(Exception):
    """La requête ne prouve pas qu'elle vient de Telnyx."""


def verifier(
    corps: bytes,
    signature: str | None,
    horodatage: str | None,
    cle_publique: str,
    maintenant: float | None = None,
) -> None:
    """Lève SignatureInvalide si la signature, la clé ou l'horodatage ne conviennent pas."""
    if not signature or not horodatage:
        raise SignatureInvalide("missing signature headers")
    try:
        age = abs((maintenant if maintenant is not None else time.time()) - int(horodatage))
    except ValueError as erreur:
        raise SignatureInvalide("unreadable timestamp") from erreur
    if age > TOLERANCE_SECONDES:
        raise SignatureInvalide("timestamp too old")
    try:
        cle = VerifyKey(base64.b64decode(cle_publique))
        cle.verify(horodatage.encode() + b"|" + corps, base64.b64decode(signature))
    except (BadSignatureError, binascii.Error, ValueError) as erreur:
        raise SignatureInvalide("invalid signature") from erreur


async def evenement_verifie(request: Request) -> dict:
    """Dépendance FastAPI : renvoie l'événement JSON, seulement si Telnyx l'a signé."""
    corps = await request.body()
    if os.getenv("WEBHOOK_SIGNATURE_OFF") == "1":
        logger.error("WEBHOOK_SIGNATURE_OFF=1 : signature Telnyx non verifiee (local seulement)")
    else:
        cle = os.getenv("TELNYX_PUBLIC_KEY")
        if not cle:
            logger.error("TELNYX_PUBLIC_KEY absente : webhook refusé")
            raise HTTPException(status_code=503, detail="signature check not configured")
        try:
            verifier(
                corps,
                request.headers.get("telnyx-signature-ed25519"),
                request.headers.get("telnyx-timestamp"),
                cle,
            )
        except SignatureInvalide as erreur:
            logger.warning("Webhook refusé : %s", erreur)
            raise HTTPException(status_code=401, detail="invalid signature") from erreur
    try:
        return json.loads(corps)
    except ValueError as erreur:
        raise HTTPException(status_code=400, detail="invalid JSON") from erreur
