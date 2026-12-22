import pytest

import interne
from stockage import STOCKAGE


@pytest.fixture(autouse=True)
def _sans_verification_de_signature(monkeypatch):
    """Les tests existants postent des événements sans signature ; ceux de la signature la rétablissent."""
    monkeypatch.setenv("WEBHOOK_SIGNATURE_OFF", "1")


@pytest.fixture(scope="session", autouse=True)
def _stockage_pret():
    """Avec DATABASE_URL, toute la suite tourne sur Postgres : on ouvre la base une fois."""
    STOCKAGE.preparer()
    STOCKAGE.vider()
    yield


@pytest.fixture(autouse=True)
def _jeton_interne(monkeypatch):
    """Les routes internes (/intake, /consultations…) demandent le jeton de l'agent : les tests
    jouent l'agent. Ceux qui vérifient le refus retirent l'en-tête eux-mêmes."""
    from fastapi.testclient import TestClient

    import main

    origine = TestClient.request

    def avec_jeton(self, method, url, *args, headers=None, **kwargs):
        headers = {interne.ENTETE: interne.JETON, **(headers or {})}
        return origine(self, method, url, *args, headers=headers, **kwargs)

    monkeypatch.setattr(TestClient, "request", avec_jeton)
    yield main
