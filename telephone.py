"""Un numéro de téléphone, une seule forme : E.164 (« +15551234567 »).

L'agent note le numéro tel qu'il est dicté (« 555-123-4567 », « +1 (555) 123 4567 »), le
tableau de bord le recopie autrement : sans forme unique, la même personne avait deux
rendez-vous, et l'annulation n'en retirait qu'un. Tous les chemins passent par `e164`.
"""

import re

_ETRANGER = re.compile(r"^\+(\d{8,15})$")


def e164(numero: str) -> str | None:
    """Forme E.164 du numéro, ou None s'il ne ressemble pas à un numéro.

    Un numéro sans indicatif est américain (10 chiffres, ou 11 commençant par 1).
    Un numéro étranger doit être dicté avec son « + » et son indicatif.
    """
    brut = numero.strip()
    chiffres = "".join(c for c in brut if c.isdigit())
    if len(chiffres) == 10 and chiffres[0] not in "01":
        return "+1" + chiffres
    if len(chiffres) == 11 and chiffres.startswith("1") and chiffres[1] not in "01":
        return "+" + chiffres
    compact = "+" + chiffres if brut.startswith("+") else ""
    if compact and not compact.startswith("+1") and _ETRANGER.match(compact):
        return compact
    return None


def cle(numero: str) -> str:
    """Clé de rendez-vous : la forme E.164, ou les chiffres seuls pour un numéro ancien
    déjà enregistré sous une autre forme (lecture seulement)."""
    return e164(numero) or "".join(c for c in numero if c.isdigit())
