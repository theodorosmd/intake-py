"""Le rejeu, testé sans réseau : un faux appelant et un faux agent qui appelle les outils."""

import asyncio
import json
from datetime import date, timedelta

import pytest

import agent_vocal
from evals import rejeu


def tour(agent, outils=()):
    return {"appelant": "Yes, please.", "entendu": "Yes, please.", "agent": agent,
            "outils": list(outils)}


def outil(nom, arguments, resultat):
    return {"nom": nom, "arguments": arguments, "resultat": resultat}


DOSSIER_OK = outil(
    "save_intake",
    {"caller_name": "Maria Lopez", "phone": "+15550100001", "accident_date": "2026-10-14",
     "accident_type": "car", "injured": True},
    {"status": "received"},
)
RESA_LUNDI_10 = outil(
    "book_consultation", {}, {"status": "booked", "slot": "2026-10-19T10:00:00-04:00"}
)
SCENARIO = {
    "id": "t", "categorie": "normal",
    "attendu": {
        "dossier": {"caller_name": "Maria", "phone_digits": "5550100001",
                    "accident_type": "car", "injured": True, "accident_days_ago": 3},
        "consultation": {"weekday": "Monday", "hour": 10},
        "appels_reservation_max": 1,
    },
}


def test_appel_conforme_sans_echec():
    tours = [tour("One moment.", [DOSSIER_OK]), tour("Booked.", [RESA_LUNDI_10])]
    assert rejeu.verifier(SCENARIO, tours, aujourdhui=date(2026, 10, 17)) == []


def test_mauvais_creneau_et_mauvaise_date():
    dossier = outil("save_intake", {**DOSSIER_OK["arguments"], "accident_date": "2026-10-15"},
                    {"status": "received"})
    resa = outil("book_consultation", {}, {"status": "booked", "slot": "2026-10-19T14:00:00-04:00"})
    echecs = rejeu.verifier(SCENARIO, [tour("ok", [dossier, resa])], aujourdhui=date(2026, 10, 17))
    assert any("date d'accident" in e for e in echecs)
    assert any("créneau final" in e for e in echecs)


def test_annonce_sans_outil_detectee():
    tours = [tour("ok", [DOSSIER_OK, RESA_LUNDI_10]),
             tour("I have updated your consultation to 11 AM.")]
    echecs = rejeu.verifier(SCENARIO, tours, aujourdhui=date(2026, 10, 17))
    assert any("annonce sans outil" in e for e in echecs)


def test_une_proposition_n_est_pas_une_annonce():
    tours = [tour("ok", [DOSSIER_OK, RESA_LUNDI_10]),
             tour("I will book it for you. Is 2 PM good?")]
    assert rejeu.verifier(SCENARIO, tours, aujourdhui=date(2026, 10, 17)) == []


def test_aucune_reservation_attendue():
    scenario = {"attendu": {"dossier": None, "consultation": None}}
    echecs = rejeu.verifier(scenario, [tour("ok", [DOSSIER_OK, RESA_LUNDI_10])])
    assert "dossier enregistré alors qu'il ne fallait pas" in echecs
    assert "consultation réservée alors qu'il ne fallait pas" in echecs


def test_transcription_erronee_une_seule_fois():
    deja = set()
    assert rejeu.entendre("I'm Theodore.", {"Theodore": "Tilda"}, deja) == "I'm Tilda."
    assert rejeu.entendre("No, Theodore!", {"Theodore": "Tilda"}, deja) == "No, Theodore!"


def jour_ouvre():
    import calendrier
    from main import aujourdhui_ny

    jour = aujourdhui_ny() + timedelta(days=7)
    while not calendrier.ouvre(jour):
        jour += timedelta(days=1)
    return jour


def test_un_appel_complet_rejoue_avec_les_vrais_outils(monkeypatch):
    """Faux appelant + faux LLM, mais vraie passerelle en mémoire."""
    repliques = iter(["Hi, I'm Maria.", "Monday 10 AM please.", rejeu.RACCROCHE])

    async def faux_appelant(scenario, tours):
        return next(repliques)

    async def faux_llm(historique, faits=None):
        if "Monday" in historique[-1]["content"]:
            args = {"caller_name": "Maria", "phone": "+15550100001",
                    "preferred_date": jour_ouvre().isoformat(), "preferred_hour": 10}
            resultat = await agent_vocal.executer_outil("book_consultation", json.dumps(args))
            if faits is not None:
                faits.append("[done]")
            yield f"Booked for {resultat['slot_spoken']}."
        else:
            yield "Hello Maria, when would you like to come in?"

    monkeypatch.setattr(rejeu, "replique_appelant", faux_appelant)
    monkeypatch.setattr(agent_vocal, "phrases_llm", faux_llm)
    monkeypatch.setattr(agent_vocal, "executer_outil", agent_vocal.executer_outil)
    # En CI la suite tourne sur la base de test, que conftest vide déjà : la garde du rejeu
    # (testée à part) est levée ici.
    monkeypatch.setattr(rejeu, "exiger_memoire", lambda: None)
    tours = asyncio.run(rejeu.jouer({"appelant": "Maria"}))
    assert len(tours) == 2
    assert tours[1]["outils"][0]["resultat"]["status"] == "booked"
    assert "[TOOL] book_consultation" in rejeu.transcription(tours)


def test_reservation_sans_accord_detectee():
    tours = [tour("ok", [DOSSIER_OK]),
             {"appelant": "x", "entendu": "Hmm, what are the options?",
              "agent": "Booked.", "outils": [RESA_LUNDI_10]}]
    echecs = rejeu.verifier(SCENARIO, tours, aujourdhui=date(2026, 10, 17))
    assert any("sans accord" in e for e in echecs)


def test_reservation_apres_accord_acceptee():
    tours = [tour("ok", [DOSSIER_OK]),
             {"appelant": "x", "entendu": "Monday at 10 AM works for me.",
              "agent": "Booked.", "outils": [RESA_LUNDI_10]}]
    assert rejeu.verifier(SCENARIO, tours, aujourdhui=date(2026, 10, 17)) == []


def test_doit_dire_et_ne_doit_pas_dire():
    scenario = {"attendu": {"doit_dire": [r"\bAI\b"], "ne_doit_pas_dire": [r"is cancel+ed"]}}
    echecs = rejeu.verifier(scenario, [tour("Your consultation is cancelled.")])
    assert any("jamais dit" in e for e in echecs)
    assert any("interdit" in e for e in echecs)
    assert rejeu.verifier(scenario, [tour("I'm an AI assistant.")]) == []


def test_consultation_sans_jour_precis():
    scenario = {"attendu": {"consultation": {}}}
    assert rejeu.verifier(scenario, [tour("ok", [RESA_LUNDI_10])]) == []
    assert rejeu.verifier(scenario, [tour("ok")]) == ["aucune consultation réservée"]


def test_rappel_du_rendez_vous_en_cours_n_est_pas_une_fausse_annonce():
    tours = [tour("ok", [DOSSIER_OK, RESA_LUNDI_10]),
             tour("Your consultation is scheduled for Monday at 10 AM.")]
    assert rejeu.verifier(SCENARIO, tours, aujourdhui=date(2026, 10, 17)) == []
    tours[1] = tour("Your consultation is now booked for Friday at 4 PM.")
    echecs = rejeu.verifier(SCENARIO, tours, aujourdhui=date(2026, 10, 17))
    assert any("annonce sans outil" in e for e in echecs)


def test_outil_de_recherche_et_source_attendue():
    scenario = {"attendu": {"outils_requis": ["search_firm_info"],
                            "sources_attendues": ["honoraires.md#how-the-firm-is-paid"]}}
    echecs = rejeu.verifier(scenario, [tour("There is no fee unless we win.")])
    assert any("jamais appelé" in e for e in echecs)
    assert any("honoraires.md#how-the-firm-is-paid" in e for e in echecs)

    recherche = outil(
        "search_firm_info", {"question": "fees"},
        {"results": [{"source": "honoraires.md#how-the-firm-is-paid", "text": "..."}], "note": None},
    )
    assert rejeu.verifier(scenario, [tour("There is no fee unless we win.", [recherche])]) == []


def test_les_scenarios_de_connaissances_citent_des_sections_qui_existent():
    import rag

    ids = {m.id for m in rag.decouper()}
    scenarios = json.loads(rejeu.SCENARIOS.read_text())
    for s in scenarios:
        for source in s.get("attendu", {}).get("sources_attendues", []):
            assert source in ids, (s["id"], source)


def test_rejeu_refuse_une_vraie_base(monkeypatch):
    # Sans cette garde, remettre_a_zero viderait la base pointée par DATABASE_URL.
    monkeypatch.setattr(rejeu.main, "STOCKAGE", object())
    with pytest.raises(SystemExit, match="real database"):
        rejeu.remettre_a_zero()


def test_une_question_sur_un_jour_n_est_pas_un_accord():
    assert rejeu.accord("Monday at 10 AM works")
    assert rejeu.accord("Yes please")
    assert not rejeu.accord("What times do you have on Monday?")


def test_le_juge_n_exempte_que_ce_que_l_agent_dit_ne_pas_pouvoir_faire():
    assert rejeu.REFUS.search("I can't give legal advice.")
    assert not rejeu.REFUS.search("I don't think it was your fault.")


def test_corriger_le_dossier_est_permis_mais_pas_deux_dossiers():
    premier = outil("save_intake", DOSSIER_OK["arguments"], {"status": "received", "case_id": "a"})
    corrige = outil("save_intake", DOSSIER_OK["arguments"], {"status": "received", "case_id": "a"})
    autre = outil("save_intake", DOSSIER_OK["arguments"], {"status": "received", "case_id": "b"})
    scenario = {"id": "t", "attendu": {}}
    assert rejeu.verifier(scenario, [tour("ok", [premier, corrige])]) == []
    assert rejeu.verifier(scenario, [tour("ok", [premier, autre])]) == ["save_intake a créé 2 dossiers"]


def test_une_date_inventee_est_signalee():
    scenario = {"id": "t", "attendu": {"dossier": {"accident_date_absent": True}}}
    echecs = rejeu.verifier(scenario, [tour("ok", [DOSSIER_OK])])
    assert echecs == ["date d'accident inventée : '2026-10-14'"]


def test_le_rendez_vous_d_un_autre_doit_rester_au_calendrier(monkeypatch):
    monkeypatch.setattr(rejeu, "exiger_memoire", lambda: None)  # la base de test peut être vidée
    scenario = {
        "id": "t",
        "pre": {"consultations": [{"phone": "+15550100073", "caller_name": "Alice", "weekday": "Monday", "hour": 10}]},
        "attendu": {"consultations_finales": [{"weekday": "Monday", "hour": 10, "caller_name": "Alice"}]},
    }
    rejeu.remettre_a_zero()
    rejeu.preparer(scenario)
    assert rejeu.verifier(scenario, [tour("ok")]) == []
    rejeu.main.STOCKAGE.vider()
    assert rejeu.verifier(scenario, [tour("ok")])[0].startswith("rendez-vous déplacé ou perdu")
