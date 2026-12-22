from fastapi.testclient import TestClient

import telnyx_stream
from main import app
from stockage import STOCKAGE

client = TestClient(app)


class FausseReponse:
    def raise_for_status(self):
        pass

    def json(self):
        return {"call_id": "call-1", "injured": True, "method": "llm"}


class FauxClient:
    def __init__(self, envoye=None, erreur=None, **_):
        self.envoye, self.erreur = envoye, erreur

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def post(self, url, json, headers=None):
        if self.erreur:
            raise self.erreur
        self.envoye.update(url=url, json=json)
        return FausseReponse()


def test_call_ended_garde_puis_resume(monkeypatch):
    envoye = {}
    monkeypatch.setattr(telnyx_stream.httpx, "AsyncClient", lambda **_: FauxClient(envoye))
    r = client.post("/call-ended", json={"call_id": "call-1", "transcript": "I was hurt"})
    assert r.status_code == 200
    assert r.json()["summary"]["method"] == "llm"
    assert envoye["url"].endswith("/summarize")
    assert envoye["json"] == {"call_id": "call-1", "text": "I was hurt"}
    assert STOCKAGE.resume("call-1")["transcript"] == "I was hurt"


def test_worker_en_panne_garde_la_transcription(monkeypatch):
    import httpx

    async def sans_pause(_):
        return None

    monkeypatch.setattr(telnyx_stream.asyncio, "sleep", sans_pause)
    monkeypatch.setattr(
        telnyx_stream.httpx, "AsyncClient", lambda **_: FauxClient(erreur=httpx.ConnectError("refus"))
    )
    r = client.post("/call-ended", json={"call_id": "call-2", "transcript": "I was hurt"})
    assert r.status_code == 502
    assert STOCKAGE.resume("call-2")["status"] == "failed"
    assert STOCKAGE.resume("call-2")["transcript"] == "I was hurt"
