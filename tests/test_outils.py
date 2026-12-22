from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import calendrier
import main
from main import app, aujourdhui_ny

client = TestClient(app)


@pytest.fixture(autouse=True)
def agenda_vide():
    main.STOCKAGE.vider()


def prochain(jour_semaine):
    jour = aujourdhui_ny() + timedelta(days=7)
    while jour.weekday() != jour_semaine:
        jour += timedelta(days=1)
    return jour


def reserver(jour, phone="+15551234567", heure=None):
    demande = {
        "caller_name": "John Miller",
        "phone": phone,
        "preferred_date": jour.isoformat(),
    }
    if heure is not None:
        demande["preferred_hour"] = heure
    return client.post("/consultations", json=demande)


def test_intake_renvoie_un_numero_de_dossier():
    r = client.post(
        "/intake",
        json={
            "caller_name": "John Miller",
            "phone": "+15551234567",
            "accident_date": (aujourdhui_ny() - timedelta(days=2)).isoformat(),
            "accident_type": "car",
            "injured": True,
            "accident_location": "I-95, Bronx",
            "injury_details": "neck pain",
        },
    )
    assert r.status_code == 200
    case_id = r.json()["case_id"]
    assert main.STOCKAGE.dossier(case_id)["accident_location"] == "I-95, Bronx"


def test_reserve_le_premier_creneau_du_jour():
    lundi = prochain(0)
    r = reserver(lundi)
    assert r.json()["status"] == "booked"
    creneau = datetime.fromisoformat(r.json()["slot"])
    assert creneau.date() == lundi
    assert creneau.hour == 10


def test_deux_personnes_n_ont_pas_le_meme_creneau():
    lundi = prochain(0)
    premier = reserver(lundi, phone="+15550000001").json()["slot"]
    second = reserver(lundi, phone="+15550000002").json()["slot"]
    assert premier != second
    assert datetime.fromisoformat(second).hour == 14


def test_meme_appelant_deplace_sa_reservation():
    lundi = prochain(0)
    reserver(lundi)
    data = reserver(lundi + timedelta(days=1)).json()
    assert data["status"] == "rescheduled"
    assert data["previous_slot_spoken"] is not None
    assert len(main.STOCKAGE.rendez_vous()) == 1


def test_meme_numero_ecrit_differemment():
    lundi = prochain(0)
    reserver(lundi, phone="+1 555 123 4567")
    reserver(lundi, phone="555-123-4567", heure=14)
    reserver(lundi, phone="15551234567", heure=16)
    assert len(main.STOCKAGE.rendez_vous()) == 1


def test_une_heure_hors_creneaux_est_refusee_avec_des_propositions():
    lundi = prochain(0)
    r = reserver(lundi, heure=15)
    assert r.status_code == 422
    assert "10 AM, 2 PM or 4 PM" in r.json()["detail"] and "Nearest free slots" in r.json()["detail"]


def test_le_samedi_est_refuse_avec_les_creneaux_suivants():
    samedi = prochain(5)
    r = reserver(samedi)
    assert r.status_code == 409
    assert "closed" in r.json()["detail"] and "Monday" in r.json()["detail"]


def test_un_jour_ferie_est_refuse():
    # Le prochain jour férié de semaine (les réservations vont jusqu'à 90 jours).
    jour = aujourdhui_ny() + timedelta(days=1)
    while jour.weekday() > 4 or calendrier.ouvre(jour):
        jour += timedelta(days=1)
    assert (jour - aujourdhui_ny()).days <= 90
    assert reserver(jour, heure=10).status_code == 409


def test_le_creneau_demande_et_pris_n_est_pas_remplace_par_un_autre():
    lundi = prochain(0)
    reserver(lundi, phone="+15550000001", heure=14)
    r = reserver(lundi, phone="+15550000002", heure=14)
    assert r.status_code == 409
    assert "not available" in r.json()["detail"]
    assert len(main.STOCKAGE.rendez_vous()) == 1


def test_redemander_le_meme_creneau_ne_le_deplace_pas():
    lundi = prochain(0)
    premier = reserver(lundi, heure=14).json()
    second = reserver(lundi, heure=14).json()
    assert second["status"] == "unchanged" and second["slot"] == premier["slot"]
    assert reserver(lundi).json()["status"] == "unchanged"  # sans heure : ce jour-là, déjà pris


def test_une_date_passee_est_refusee():
    assert reserver(aujourdhui_ny() - timedelta(days=1)).status_code == 422


def test_un_numero_illisible_est_refuse():
    assert reserver(prochain(0), phone="I don't give it").status_code == 422


def test_les_routes_internes_refusent_internet():
    r = client.post("/consultations", headers={"X-Internal-Token": "faux"}, json={
        "caller_name": "John", "phone": "+15551234567", "preferred_date": prochain(0).isoformat(),
    })
    assert r.status_code == 403
    assert client.get("/docs").status_code == 404


def test_date_manquante_refusee():
    r = client.post("/consultations", json={"caller_name": "John", "phone": "+1555"})
    assert r.status_code == 422


def test_livez_ne_touche_pas_a_la_base(monkeypatch):
    def base_en_panne():
        raise RuntimeError("down")

    monkeypatch.setattr(main.STOCKAGE, "verifier", base_en_panne, raising=False)
    assert client.get("/livez").json() == {"status": "ok"}


def test_retention_illisible_arrete_le_demarrage(monkeypatch):
    monkeypatch.setenv("RETENTION_DAYS", "30d")
    with pytest.raises(RuntimeError):
        main.jours_de_conservation()
    monkeypatch.setenv("RETENTION_DAYS", "30")
    assert main.jours_de_conservation() == 30
