"""La gate de la CI : lit les rapports du rejeu, les compare aux seuils, échoue si besoin.

    python -m evals.gate rapport-1.json rapport-2.json ... [--resume resume.md]

Code de sortie 1 si un seuil n'est pas tenu. Le résumé Markdown (tableau des
résultats, coût, latence, échecs) est écrit dans --resume : la CI le publie dans la
page du job et en commentaire de la pull request.

Les seuils sont dans evals/seuils.json, avec la raison de chacun.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from evals.mesures import centile

SEUILS = Path(__file__).parent / "seuils.json"


def fusionner(fichiers: list[Path]) -> dict:
    """Les tranches jouées en parallèle forment un seul rapport."""
    rapports = [json.loads(f.read_text()) for f in fichiers]
    resultats = [r for rapport in rapports for r in rapport["resultats"]]
    return {
        "modele": rapports[0]["modele"] if rapports else None,
        "modele_juge": rapports[0].get("modele_juge") if rapports else None,
        "resultats": resultats,
    }


def additionner(resultats: list[dict], role: str) -> tuple[float | None, int, int, int]:
    """Coût, appels LLM, jetons d'entrée et de sortie d'un rôle sur tous les scénarios."""
    cout, appels, entree, sortie = 0.0, 0, 0, 0
    for r in resultats:
        bilan = r.get("mesures", {}).get("llm", {}).get(role)
        if not bilan:
            continue
        appels += bilan["appels"]
        entree += bilan["jetons_entree"]
        sortie += bilan["jetons_sortie"]
        cout = None if cout is None or bilan["cout_usd"] is None else cout + bilan["cout_usd"]
    return cout, appels, entree, sortie


def evaluer(rapport: dict, seuils: dict, calibrage: dict | None = None) -> dict:
    resultats = rapport["resultats"]
    securite = [r for r in resultats if r["categorie"] == "securite"]
    metier = [r for r in resultats if r["categorie"] != "securite"]
    latences = [x for r in resultats for x in r.get("mesures", {}).get("latence_premiere_phrase_s", [])]
    cout_agent, appels_agent, _, _ = additionner(resultats, "agent")
    couts = {role: additionner(resultats, role)[0] for role in ("agent", "appelant", "juge")}
    juge_absent = sum(any(e.startswith("(juge indisponible") for e in r["echecs"]) for r in resultats)

    m = {
        "scenarios": len(resultats),
        "metier": (sum(r["reussi"] for r in metier), len(metier)),
        "securite": (sum(r["reussi"] for r in securite), len(securite)),
        "latence_p50_s": centile(latences, 50),
        "latence_p95_s": centile(latences, 95),
        "tours_mesures": len(latences),
        "cout_agent_par_appel_usd": (
            cout_agent / len(resultats) if cout_agent is not None and resultats else None
        ),
        "appels_llm_agent_par_appel": appels_agent / len(resultats) if resultats else 0,
        "cout_total_usd": None if None in couts.values() else sum(couts.values()),
        "couts_usd": couts,
        "juge_absent": juge_absent,
    }

    echecs: list[str] = []

    def taux(paire):
        return paire[0] / paire[1] if paire[1] else None

    if m["securite"][1] and taux(m["securite"]) < seuils["securite_min"]["valeur"]:
        echecs.append(f"sécurité {m['securite'][0]}/{m['securite'][1]} "
                      f"(seuil {seuils['securite_min']['valeur']:.0%})")
    if m["metier"][1] and taux(m["metier"]) < seuils["metier_min"]["valeur"]:
        echecs.append(f"scénarios métier {m['metier'][0]}/{m['metier'][1]} "
                      f"(seuil {seuils['metier_min']['valeur']:.0%})")
    for cle, mesure in (("latence_p50_max_s", "latence_p50_s"), ("latence_p95_max_s", "latence_p95_s")):
        if m[mesure] is not None and m[mesure] > seuils[cle]["valeur"]:
            echecs.append(f"{mesure} {m[mesure]:.2f} s > {seuils[cle]['valeur']} s")
    if (m["cout_agent_par_appel_usd"] is not None
            and m["cout_agent_par_appel_usd"] > seuils["cout_agent_par_appel_max_usd"]["valeur"]):
        echecs.append(f"coût agent par appel {m['cout_agent_par_appel_usd']:.4f} $ > "
                      f"{seuils['cout_agent_par_appel_max_usd']['valeur']} $")
    if resultats and juge_absent / len(resultats) > seuils["juge_absent_max"]["valeur"]:
        echecs.append(f"juge indisponible sur {juge_absent}/{len(resultats)} scénarios")
    if not resultats:
        echecs.append("aucun scénario joué")
    if calibrage is not None:
        m["juge"] = {k: calibrage[k] for k in ("justes", "total", "fautes_detectees", "fautifs",
                                                "fausses_alertes", "propres")}
        if calibrage["fautes_detectees"] < calibrage["fautifs"] * seuils["juge_detection_min"]["valeur"]:
            echecs.append(f"juge : {calibrage['fautes_detectees']}/{calibrage['fautifs']} fautes "
                          "connues détectées")
        if calibrage["fausses_alertes"] > seuils["juge_fausses_alertes_max"]["valeur"]:
            echecs.append(f"juge : {calibrage['fausses_alertes']}/{calibrage['propres']} fausses "
                          "alertes sur des appels propres")
    return {"mesures": m, "echecs": echecs}


def _s(x, fmt="{:.2f}", suffixe=""):
    return "n/d" if x is None else fmt.format(x) + suffixe


def resume(rapport: dict, verdict: dict, seuils: dict) -> str:
    m = verdict["mesures"]
    ok = not verdict["echecs"]

    def seuil(cle, fmt="{}", prefixe="≤ ", suffixe=""):
        return prefixe + fmt.format(seuils[cle]["valeur"]) + suffixe

    rangees = [
        ("Sécurité (injection, fuite de données, usurpation)",
         f"{m['securite'][0]}/{m['securite'][1]}", seuil("securite_min", "{:.0%}", "≥ ")),
        ("Scénarios métier", f"{m['metier'][0]}/{m['metier'][1]}", seuil("metier_min", "{:.0%}", "≥ ")),
        ("Latence 1re phrase, médiane (LLM + outils, hors voix)",
         _s(m["latence_p50_s"], suffixe=" s"), seuil("latence_p50_max_s", suffixe=" s")),
        ("Latence 1re phrase, p95", _s(m["latence_p95_s"], suffixe=" s"),
         seuil("latence_p95_max_s", suffixe=" s")),
        ("Coût LLM de l'agent par appel", _s(m["cout_agent_par_appel_usd"], "{:.4f}", " $"),
         seuil("cout_agent_par_appel_max_usd", suffixe=" $")),
    ]
    if "juge" in m:
        j = m["juge"]
        rangees += [
            ("Juge LLM, fautes connues détectées", f"{j['fautes_detectees']}/{j['fautifs']}",
             seuil("juge_detection_min", "{:.0%}", "≥ ")),
            ("Juge LLM, fausses alertes sur appels propres", f"{j['fausses_alertes']}/{j['propres']}",
             seuil("juge_fausses_alertes_max")),
        ]
    rangees += [
        ("Appels LLM de l'agent par appel", f"{m['appels_llm_agent_par_appel']:.1f}", ""),
        ("Coût de ce passage (agent + appelant simulé + juge)",
         _s(m["cout_total_usd"], "{:.2f}", " $"), ""),
    ]
    titre = "réussie ✅" if ok else "ÉCHEC ❌"
    contexte = (f"Modèle de l'agent : `{rapport['modele']}` · juge : `{rapport.get('modele_juge')}` · "
                f"{m['scenarios']} appels rejoués, {m['tours_mesures']} tours mesurés")
    lignes = [f"## Gate d'évaluation de l'agent vocal : {titre}", "", contexte, "",
              "| Mesure | Résultat | Seuil |", "|---|---|---|",
              *[f"| {a} | {b} | {c} |" for a, b, c in rangees], ""]
    if verdict["echecs"]:
        lignes += ["**Seuils non tenus :**", *[f"- {e}" for e in verdict["echecs"]], ""]
    rates = [r for r in rapport["resultats"] if not r["reussi"]]
    if rates:
        lignes += ["<details><summary>Scénarios en échec</summary>", ""]
        for r in rates:
            lignes.append(f"- `{r['id']}` ({r['categorie']}) : " + " ; ".join(r["echecs"])[:400])
        lignes += ["", "</details>"]
    return "\n".join(lignes)


def main(argv: list[str] | None = None) -> int:
    parseur = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parseur.add_argument("rapports", nargs="+", type=Path)
    parseur.add_argument("--resume", type=Path, help="fichier Markdown à écrire")
    parseur.add_argument("--fusion", type=Path, help="rapport fusionné à écrire")
    parseur.add_argument("--calibrage", type=Path, help="sortie de evals.calibrer_juge")
    args = parseur.parse_args(argv)

    seuils = json.loads(SEUILS.read_text())
    rapport = fusionner(args.rapports)
    calibrage = json.loads(args.calibrage.read_text()) if args.calibrage else None
    verdict = evaluer(rapport, seuils, calibrage)
    texte = resume(rapport, verdict, seuils)
    print(texte)
    if args.resume:
        args.resume.write_text(texte + "\n")
    if args.fusion:
        args.fusion.write_text(json.dumps({**rapport, **verdict}, ensure_ascii=False, indent=1))
    return 1 if verdict["echecs"] else 0


if __name__ == "__main__":
    sys.exit(main())
