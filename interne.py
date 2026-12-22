"""Routes internes : appelées par l'agent vocal (même processus), jamais depuis Internet.

Sur Azure, l'ingress publie toute l'application : sans ce contrôle, n'importe qui pouvait
réserver tous les créneaux ou créer de faux dossiers via /intake et /consultations.
L'agent joint l'en-tête `X-Internal-Token` à chaque appel d'outil. Le jeton est tiré au
hasard au démarrage (l'agent tourne dans le même processus) ; INTERNAL_TOKEN le fixe si
l'agent appelle une autre copie de la gateway.
"""

import hmac
import os
import secrets
from typing import Annotated

from fastapi import Header, HTTPException

ENTETE = "X-Internal-Token"
JETON = os.environ.get("INTERNAL_TOKEN") or secrets.token_urlsafe(32)


def verifier(x_internal_token: Annotated[str, Header()] = "") -> None:
    if not hmac.compare_digest(x_internal_token.encode(), JETON.encode()):
        raise HTTPException(status_code=403, detail="Internal route")
