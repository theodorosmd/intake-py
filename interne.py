"""Routes internes : appelées par l'agent vocal (même processus), jamais depuis Internet.

Sur Azure, l'ingress publie toute l'application : sans ce contrôle, n'importe qui pouvait
réserver tous les créneaux ou créer de faux dossiers via /intake et /consultations.
L'agent joint l'en-tête `X-Internal-Token` à chaque appel d'outil. Sans INTERNAL_TOKEN, le jeton
est tiré au hasard au démarrage : cela suffit tant que l'agent appelle sa propre copie
(GATEWAY_URL vaut 127.0.0.1 par défaut), même avec plusieurs copies derrière l'ingress.

Le même en-tête part vers summary-worker (/summarize). Si le worker définit INTERNAL_TOKEN, la
gateway doit avoir la même valeur : un jeton tiré au hasard serait refusé (401) et chaque appel
finirait en résumé « failed » (la transcription, elle, reste gardée).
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
