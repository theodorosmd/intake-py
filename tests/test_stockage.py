"""Le même contrat pour les deux stockages. Postgres n'est testé que si TEST_DATABASE_URL est
défini (la CI démarre une vraie base ; en local, sans base, ces cas sont sautés)."""

import os
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from stockage import CreneauPris, Memoire, Postgres, Proprio

NEW_YORK = ZoneInfo("America/New_York")
URL = os.environ.get("TEST_DATABASE_URL")


def P(tel: str) -> Proprio:
    return Proprio(None, tel)


@pytest.fixture(params=["memoire", "postgres"])
def stockage(request):
    if request.param == "memoire":
        s = Memoire()
    elif URL:
        s = Postgres(URL)
    else:
        pytest.skip("TEST_DATABASE_URL absent")
    s.preparer()
    s.vider()
    yield s
    s.vider()
    s.fermer()


def creneau(jours: int, heure: int = 10) -> datetime:
    jour = datetime.now(NEW_YORK).date() + timedelta(days=jours)
    return datetime(jour.year, jour.month, jour.day, heure, tzinfo=NEW_YORK)


def test_dossiers_du_plus_recent_au_plus_ancien(stockage):
    stockage.enregistrer_dossier("a", {"caller_name": "John"})
    stockage.enregistrer_dossier("b", {"caller_name": "Ann"})
    assert [case_id for case_id, _ in stockage.dossiers()] == ["b", "a"]
    assert stockage.dossier("a") == {"caller_name": "John"}
    assert stockage.dossier("absent") is None


def test_reserver_puis_deplacer_le_meme_numero(stockage):
    assert stockage.reserver(P("15551234567"), "John", creneau(3)) is None
    ancien = stockage.reserver(P("15551234567"), "John", creneau(4))
    assert ancien == creneau(3)
    assert stockage.rendez_vous() == [(creneau(4), "John")]
    assert stockage.creneaux_pris() == {creneau(4)}


def test_un_creneau_pris_est_refuse(stockage):
    stockage.reserver(P("15551234567"), "John", creneau(3))
    with pytest.raises(CreneauPris):
        stockage.reserver(P("15559876543"), "Ann", creneau(3))
    # Le refus ne doit rien avoir défait : John garde son rendez-vous
    assert stockage.rendez_vous() == [(creneau(3), "John")]


def test_un_refus_ne_supprime_pas_l_ancien_rendez_vous(stockage):
    stockage.reserver(P("15551234567"), "John", creneau(3))
    stockage.reserver(P("15559876543"), "Ann", creneau(4))
    with pytest.raises(CreneauPris):
        stockage.reserver(P("15559876543"), "Ann", creneau(3))
    assert stockage.rendez_vous() == [(creneau(3), "John"), (creneau(4), "Ann")]


def test_deux_reservations_simultanees_un_seul_gagnant(stockage):
    resultats: list[str] = []

    def reserver(tel: str) -> None:
        try:
            stockage.reserver(P(tel), tel, creneau(5))
            resultats.append("ok")
        except CreneauPris:
            resultats.append("pris")

    fils = [threading.Thread(target=reserver, args=(f"1555000000{i}",)) for i in range(4)]
    for f in fils:
        f.start()
    for f in fils:
        f.join()
    assert sorted(resultats) == ["ok", "pris", "pris", "pris"]
    assert len(stockage.rendez_vous()) == 1


def test_les_resumes_sont_remplaces_par_appel(stockage):
    stockage.enregistrer_resume("v3:a", {"call_id": "v3:a", "injured": False})
    stockage.enregistrer_resume("v3:a", {"call_id": "v3:a", "injured": True})
    assert stockage.resumes() == [{"call_id": "v3:a", "injured": True}]


def test_les_dates_reviennent_a_l_heure_de_new_york(stockage):
    stockage.reserver(P("15551234567"), "John", creneau(3, 14))
    (slot, _), = stockage.rendez_vous()
    assert slot.astimezone(NEW_YORK).hour == 14
    assert slot.utcoffset() == creneau(3, 14).utcoffset()


# --- Suivi par le cabinet (tableau de bord) ---


def test_un_dossier_neuf_est_new_sans_avocat(stockage):
    stockage.enregistrer_dossier("a", {"caller_name": "John"})
    (ligne,) = stockage.dossiers_suivis()
    assert (ligne["case_id"], ligne["status"], ligne["assignee"]) == ("a", "new", None)
    assert ligne["data"] == {"caller_name": "John"}
    assert ligne["created_at"].tzinfo is not None


def test_suivi_mis_a_jour_champ_par_champ(stockage):
    stockage.enregistrer_dossier("a", {"caller_name": "John"})
    stockage.mettre_a_jour_suivi("a", {"assignee": "Dana Reyes"})
    stockage.mettre_a_jour_suivi("a", {"status": "contacted"})
    (ligne,) = stockage.dossiers_suivis()
    assert (ligne["status"], ligne["assignee"]) == ("contacted", "Dana Reyes")
    stockage.mettre_a_jour_suivi("a", {"assignee": None})
    assert stockage.dossiers_suivis()[0]["assignee"] is None
    assert stockage.dossiers_suivis()[0]["status"] == "contacted"


def test_notes_dans_l_ordre_et_par_dossier(stockage):
    stockage.enregistrer_dossier("a", {"caller_name": "John"})
    stockage.enregistrer_dossier("b", {"caller_name": "Ann"})
    stockage.ajouter_note("a", "note", "Maria", "staff", "Left a voicemail")
    stockage.ajouter_note("b", "note", "Maria", "staff", "Other case")
    stockage.ajouter_note("a", "event", "Dana", "attorney", "Status: New → Contacted")
    notes = stockage.notes("a")
    assert [n["body"] for n in notes] == ["Left a voicemail", "Status: New → Contacted"]
    assert notes[1]["kind"] == "event" and notes[1]["role"] == "attorney"


def test_rendez_vous_detailles_puis_annulation(stockage):
    stockage.reserver(P("15551234567"), "John", creneau(3))
    (rdv,) = stockage.rendez_vous_detailles()
    assert (rdv["slot"], rdv["caller_name"], rdv["phone_key"]) == (creneau(3), "John", "15551234567")
    assert rdv["booked_at"].tzinfo is not None
    assert stockage.annuler(P("15551234567")) == creneau(3)
    assert stockage.annuler(P("15551234567")) is None
    assert stockage.rendez_vous_detailles() == []
    assert stockage.creneaux_pris() == set()


def test_modifier_suivi_refuse_une_etape_perimee(stockage):
    stockage.enregistrer_dossier("a", {"caller_name": "John"})
    assert stockage.modifier_suivi("a", {"status": "contacted"}, [("Maria", "staff", "Status")], "new")
    assert not stockage.modifier_suivi("a", {"status": "declined"}, [("Dana", "attorney", "x")], "new")
    ligne = stockage.dossier_suivi("a")
    assert ligne["status"] == "contacted" and ligne["conflict_check"] == "pending"
    assert [n["body"] for n in stockage.notes("a")] == ["Status"]


def test_effacer_un_dossier_emporte_son_journal(stockage):
    stockage.enregistrer_dossier("a", {"caller_name": "John", "call_id": "v3:a"})
    stockage.ajouter_note("a", "note", "Maria", "staff", "hello")
    assert stockage.dossier_par_appel("v3:a") == "a"
    assert stockage.supprimer_dossier("a")
    assert stockage.dossier_suivi("a") is None and stockage.notes("a") == []
    assert not stockage.supprimer_dossier("a")


def test_purger_les_transcriptions_garde_le_resume(stockage):
    stockage.enregistrer_resume("v3:a", {"call_id": "v3:a", "transcript": "old", "injured": True})
    assert stockage.purger_transcriptions(datetime.now(NEW_YORK) - timedelta(days=1)) == 0
    assert stockage.purger_transcriptions(datetime.now(NEW_YORK) + timedelta(minutes=1)) == 1
    assert stockage.resume("v3:a") == {"call_id": "v3:a", "injured": True}
    assert stockage.resumes(transcriptions=False) == [{"call_id": "v3:a", "injured": True}]
