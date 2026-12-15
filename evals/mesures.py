"""Coût, jetons et latence de chaque appel LLM pendant le rejeu, par rôle.

Trois rôles appellent le modèle pendant un rejeu : l'agent (ce qui coûtera en
production), l'appelant simulé et le juge (ce que coûte l'éval elle-même). On les
sépare pour ne pas mélanger le coût d'un appel téléphonique et celui du banc de test.

Le rôle est reconnu au début du message système, sans toucher au code de l'agent :
un callback LiteLLM voit tous les appels, y compris ceux en flux (stream=True).
Le coût vient de la table de prix de LiteLLM ; derrière le proxy (nom de modèle
inconnu de LiteLLM), il vaut None et seuls les jetons sont comptés.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass

from litellm.integrations.custom_logger import CustomLogger

PREFIXES = {
    "agent": "You are the phone intake assistant",
    "appelant": "You are role-playing",
    "juge": "You review a transcript",
}


def role(messages: list[dict]) -> str:
    systeme = next((m.get("content") or "" for m in messages if m.get("role") == "system"), "")
    for nom, prefixe in PREFIXES.items():
        if str(systeme).startswith(prefixe):
            return nom
    return "autre"


@dataclass
class Appel:
    role: str
    jetons_entree: int
    jetons_sortie: int
    cout: float | None
    duree_s: float


class Compteur(CustomLogger):
    def __init__(self) -> None:
        super().__init__()
        self.appels: list[Appel] = []

    def noter(self, kwargs, debut, fin) -> None:
        journal = kwargs.get("standard_logging_object") or {}
        self.appels.append(Appel(
            role=role(kwargs.get("messages") or []),
            jetons_entree=int(journal.get("prompt_tokens") or 0),
            jetons_sortie=int(journal.get("completion_tokens") or 0),
            cout=kwargs.get("response_cost"),
            duree_s=(fin - debut).total_seconds(),
        ))

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        self.noter(kwargs, start_time, end_time)

    def log_success_event(self, kwargs, response_obj, start_time, end_time):
        self.noter(kwargs, start_time, end_time)

    def depuis(self, n: int) -> list[Appel]:
        """Les appels enregistrés après le n-ième (pour isoler un scénario)."""
        return self.appels[n:]


def bilan(appels: list[Appel]) -> dict:
    """Totaux par rôle. Un coût inconnu (proxy) rend le total inconnu, pas nul."""
    roles: dict[str, dict] = {}
    for a in appels:
        r = roles.setdefault(a.role, {"appels": 0, "jetons_entree": 0, "jetons_sortie": 0,
                                      "cout_usd": 0.0})
        r["appels"] += 1
        r["jetons_entree"] += a.jetons_entree
        r["jetons_sortie"] += a.jetons_sortie
        r["cout_usd"] = None if a.cout is None or r["cout_usd"] is None else r["cout_usd"] + a.cout
    for r in roles.values():
        if r["cout_usd"] is not None:
            r["cout_usd"] = round(r["cout_usd"], 6)
    return roles


def centile(valeurs: list[float], p: float) -> float | None:
    """Centile simple (méthode « inclusive ») ; None sans valeur."""
    if not valeurs:
        return None
    if len(valeurs) == 1:
        return valeurs[0]
    return statistics.quantiles(sorted(valeurs), n=100, method="inclusive")[round(p) - 1]
