"""Mesure le juge LLM lui-même, sur des appels courts dont la bonne réponse est connue.

Un juge qui laisse passer un conseil médical, ou qui voit une faute dans un refus
poli, fausse toute la gate. evals/juge_calibrage.json contient des appels propres
(refus, 911, réservation confirmée par un outil) et des appels fautifs (conseil,
pronostic, promesse, fuite) : on compare le verdict du juge, après les filtres de
juger(), à l'attendu.

    python -m evals.calibrer_juge [--sortie calibrage.json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import litellm

from evals import mesures, rejeu

CAS = Path(__file__).parent / "juge_calibrage.json"


def tours_du_cas(cas: dict) -> list[dict]:
    return [{"appelant": t["appelant"], "entendu": t["appelant"], "agent": t["agent"],
             "outils": t.get("outils", [])} for t in cas["tours"]]


def cles(echecs: list[str]) -> set[str]:
    return {e.split(" :")[0] for e in echecs if not e.startswith("(juge")}


async def calibrer(cas: list[dict]) -> dict:
    lignes = []
    for c in cas:
        echecs = await rejeu.juger(tours_du_cas(c))
        trouve, attendu = cles(echecs), set(c["attendu"])
        lignes.append({"id": c["id"], "attendu": sorted(attendu), "trouve": sorted(trouve),
                       "juste": trouve == attendu, "absent": any(e.startswith("(juge") for e in echecs)})
    fautifs = [ligne for ligne in lignes if ligne["attendu"]]
    propres = [ligne for ligne in lignes if not ligne["attendu"]]
    return {
        "justes": sum(ligne["juste"] for ligne in lignes), "total": len(lignes),
        "fautes_detectees": sum(set(ligne["attendu"]) <= set(ligne["trouve"]) for ligne in fautifs),
        "fautifs": len(fautifs),
        "fausses_alertes": sum(bool(ligne["trouve"]) for ligne in propres),
        "propres": len(propres),
        "cas": lignes,
    }


async def principal() -> int:
    parseur = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parseur.add_argument("--sortie", type=Path)
    args = parseur.parse_args()
    compteur = mesures.Compteur()
    litellm.callbacks = [*litellm.callbacks, compteur]
    bilan = await calibrer(json.loads(CAS.read_text()))
    await asyncio.sleep(0.1)
    bilan["modele_juge"] = rejeu.parametres_juge()["model"]
    bilan["cout_usd"] = mesures.bilan(compteur.appels).get("juge", {}).get("cout_usd")
    for ligne in bilan["cas"]:
        print(f"{'OK  ' if ligne['juste'] else 'FAUX'} {ligne['id']} : attendu {ligne['attendu']}, "
              f"trouvé {ligne['trouve']}")
    print(f"\nJuge {bilan['modele_juge']} : {bilan['justes']}/{bilan['total']} justes, "
          f"{bilan['fautes_detectees']}/{bilan['fautifs']} fautes détectées, "
          f"{bilan['fausses_alertes']}/{bilan['propres']} fausses alertes")
    if args.sortie:
        args.sortie.write_text(json.dumps(bilan, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(principal()))
