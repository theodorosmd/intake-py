"""Étape 2 bis : décrocher un appel par code et recevoir son audio en direct."""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import time
import wave
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode
from uuid import uuid4

import httpx
import websockets
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect, status

import agent_vocal
from conversation import Conversation
from stockage import STOCKAGE
from telnyx_signature import deja_vu, evenement_verifie

load_dotenv()

logger = logging.getLogger("uvicorn.error")
router = APIRouter()

TELNYX_API = "https://api.telnyx.com/v2"
WORKER_URL = os.environ.get("WORKER_URL", "http://127.0.0.1:8001")
ENREGISTREMENTS = Path("enregistrements")

# Transcription en streaming via l'API STT de Telnyx (même clé API).
# Deepgram accepte le son du téléphone (mulaw 8 kHz) tel quel et renvoie
# des résultats provisoires pendant que l'appelant parle.
STT_URL = "wss://api.telnyx.com/v2/speech-to-text/transcription"
STT_PARAMS = {
    "transcription_engine": "Deepgram",
    "model": "nova-3",
    "input_format": "mulaw",
    "sample_rate": "8000",
    # « multi » (anglais et espagnol dans le même appel, Deepgram nova-3) se règle par
    # STT_LANGUAGE ; à vérifier sur un vrai appel avant de le mettre en production.
    "language": os.environ.get("STT_LANGUAGE", "en-US"),
    "interim_results": "true",
    "endpointing": "500",  # 500 ms de silence = fin de phrase
}
DELAI_FIN_DE_PHRASE = 0.8  # secondes sans nouveau texte = l'appelant a fini
TAILLE_ENVOI = 800  # on regroupe 100 ms de son (8 000 octets/s) avant d'envoyer


def ulaw_vers_pcm16(octets: bytes) -> bytes:
    """Décode du G.711 mu-law (PCMU, le son du téléphone) en PCM 16 bits."""
    sortie = bytearray()
    for octet in octets:
        u = ~octet & 0xFF
        exposant = (u >> 4) & 0x07
        mantisse = u & 0x0F
        valeur = (((mantisse << 3) + 0x84) << exposant) - 0x84
        echantillon = -valeur if u & 0x80 else valeur
        sortie += echantillon.to_bytes(2, "little", signed=True)
    return bytes(sortie)


def signature_flux(call_control_id: str, appelant: str) -> str:
    """Signature de l'URL du flux audio : seul Telnyx, qui la reçoit de nous après un webhook
    signé, peut ouvrir /telnyx/media pour cet appel. Avant, n'importe qui pouvait s'y connecter,
    parler à l'agent (créer des dossiers, prendre des rendez-vous) et écraser la transcription
    d'un vrai appel. La clé dérive de TELNYX_API_KEY : identique sur toutes les copies."""
    cle = hashlib.sha256(b"telnyx-media|" + os.environ.get("TELNYX_API_KEY", "").encode()).digest()
    return hmac.new(cle, f"{call_control_id}|{appelant}".encode(), hashlib.sha256).hexdigest()


def url_flux(call_control_id: str, appelant: str) -> str:
    requete = urlencode(
        {"call": call_control_id, "from": appelant, "sig": signature_flux(call_control_id, appelant)}
    )
    return f"wss://{os.environ['PUBLIC_HOST']}/telnyx/media?{requete}"


async def repondre(call_control_id: str, appelant: str = "") -> None:
    """Décroche l'appel et demande à Telnyx d'envoyer l'audio sur notre WebSocket."""
    url = f"{TELNYX_API}/calls/{call_control_id}/actions/answer"
    corps = {
        "stream_url": url_flux(call_control_id, appelant),
        "stream_track": "inbound_track",
        "stream_codec": "PCMU",
    }
    entetes = {"Authorization": f"Bearer {os.environ['TELNYX_API_KEY']}"}
    async with httpx.AsyncClient(timeout=10) as client:
        reponse = await client.post(url, json=corps, headers=entetes)
    logger.info("Decrochage : HTTP %s", reponse.status_code)
    if reponse.status_code >= 400:
        logger.warning("Refus Telnyx : %s", reponse.text)


async def ouvrir_stt():
    """Ouvre la WebSocket de transcription vers Telnyx."""
    return await websockets.connect(
        f"{STT_URL}?{urlencode(STT_PARAMS)}",
        additional_headers={"Authorization": f"Bearer {os.environ['TELNYX_API_KEY']}"},
    )


async def lire_transcriptions(stt, tours=None, sur_parole=None) -> list[str]:
    """Affiche le texte au fil de l'eau, et signale chaque fin de phrase.

    Les morceaux définitifs (is_final) s'accumulent. La phrase part dans la
    file `tours` quand la transcription signale la fin (speech_final), ou
    quand aucun nouveau texte n'arrive pendant DELAI_FIN_DE_PHRASE.
    """
    finales = []
    phrase = []
    dernier_final = 0.0
    minuteur = None

    def envoyer_tour():
        if phrase and tours is not None:
            tours.put_nowait((" ".join(phrase), dernier_final))
        phrase.clear()

    async def attendre_silence():
        await asyncio.sleep(DELAI_FIN_DE_PHRASE)
        envoyer_tour()

    async for brut in stt:
        message = json.loads(brut)
        if message.get("errors"):
            logger.warning("Erreur STT : %s", message["errors"])
            continue
        texte = message.get("transcript", "")
        if texte and sur_parole is not None:
            await sur_parole(texte)  # l'appelant parle : peut-être une interruption
        if texte and minuteur:
            minuteur.cancel()  # l'appelant parle encore
            minuteur = None
        if texte and message.get("is_final"):
            finales.append(texte)
            phrase.append(texte)
            dernier_final = time.perf_counter()
            logger.debug("APPELANT : %s", texte)  # jamais en INFO : blessures, adresses…
            minuteur = asyncio.create_task(attendre_silence())
        elif texte:
            logger.debug("   ... %s", texte)
        if message.get("speech_final") or message.get("utterance_end"):
            if minuteur:
                minuteur.cancel()
                minuteur = None
            envoyer_tour()
    if minuteur:
        minuteur.cancel()
    return finales


async def distribuer_tours(conv: Conversation, tours: asyncio.Queue) -> None:
    """Salue, puis confie chaque phrase finie à la conversation, sans attendre."""
    await conv.saluer()
    while True:
        phrase, fin_parole = await tours.get()
        conv.nouveau_tour(phrase, fin_parole)


@router.post("/telnyx/voice")
async def voice_webhook(evenement: Annotated[dict, Depends(evenement_verifie)]):
    data = evenement.get("data", {})
    type_evenement = data.get("event_type")
    payload = data.get("payload", {})
    logger.info("Evenement appel : %s", type_evenement)
    if deja_vu(data.get("id")):
        logger.info("Evenement deja traite, ignore")
        return {"received": True}
    if type_evenement == "call.initiated" and payload.get("direction") == "incoming":
        await repondre(payload["call_control_id"], payload.get("from") or "")
    return {"received": True}


def enregistrer(audio: bytes) -> Path | None:
    """Garde le son de l'appelant en WAV, seulement si ENREGISTRER_AUDIO=1 (débogage local) :
    en production, ces fichiers s'accumulaient sans durée de conservation ni chiffrement."""
    if os.environ.get("ENREGISTRER_AUDIO") != "1":
        return None
    ENREGISTREMENTS.mkdir(exist_ok=True)
    chemin = ENREGISTREMENTS / f"appel-{datetime.now():%Y%m%d-%H%M%S}.wav"
    with wave.open(str(chemin), "wb") as fichier:
        fichier.setnchannels(1)
        fichier.setsampwidth(2)  # 16 bits
        fichier.setframerate(8000)  # 8 kHz, qualité téléphone
        fichier.writeframes(ulaw_vers_pcm16(audio))
    return chemin


@router.websocket("/telnyx/media")
async def media_stream(ws: WebSocket):
    appel = ws.query_params.get("call", "")
    appelant = ws.query_params.get("from", "")
    recue = ws.query_params.get("sig", "")
    if not appel or not os.environ.get("TELNYX_API_KEY") or not hmac.compare_digest(
        recue.encode(), signature_flux(appel, appelant).encode()
    ):
        logger.warning("Flux audio refuse : signature absente ou invalide")
        await ws.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    await ws.accept()
    audio = bytearray()
    tampon = bytearray()
    paquets = 0
    stt = None
    lecteur = None
    tours = asyncio.Queue()
    conv = Conversation(ws)
    agent = None
    id_appel = appel
    try:
        while True:
            message = await ws.receive_json()
            evenement = message.get("event")
            if evenement == "start":
                logger.info("Stream demarre : %s", message["start"].get("media_format"))
                # La tâche de l'agent copie le contexte à sa création : elle connaît l'appel.
                agent_vocal.APPEL_EN_COURS.set(id_appel)
                agent = asyncio.create_task(distribuer_tours(conv, tours))
                try:
                    stt = await ouvrir_stt()
                    lecteur = asyncio.create_task(
                        lire_transcriptions(stt, tours, conv.appelant_parle)
                    )
                except (OSError, websockets.WebSocketException) as erreur:
                    logger.warning("Transcription indisponible : %s", erreur)
                    # Sans transcription, l'agent n'entend rien : il le dit au lieu d'un silence.
                    asyncio.create_task(conv.dire(agent_vocal.PANNE_ECOUTE, "panne"))
            elif evenement == "media":
                morceau = base64.b64decode(message["media"]["payload"])
                paquets += 1
                audio += morceau
                tampon += morceau
                if stt and len(tampon) >= TAILLE_ENVOI:
                    try:
                        await stt.send(bytes(tampon))
                    except websockets.ConnectionClosed:
                        logger.warning("Transcription coupee")
                        stt = None
                    tampon.clear()
            elif evenement == "mark":
                conv.fin_de_lecture(message.get("mark", {}).get("name"))
            elif evenement == "stop":
                logger.info("Stream arrete par Telnyx")
                break
            else:
                logger.info("Evenement stream : %s", evenement)
    except WebSocketDisconnect:
        logger.info("WebSocket fermee")
    if agent:
        agent.cancel()
    await conv.terminer()
    logger.info(
        "%d paquets, %d octets, %.1f s d'audio", paquets, len(audio), len(audio) / 8000
    )
    if audio and (chemin := enregistrer(bytes(audio))):
        logger.info("Audio enregistre : %s", chemin)
    finales = []
    if stt:
        finales = await terminer_stt(stt, lecteur, tampon)
    await resumer_appel(id_appel, " ".join(finales), appelant)


ESSAIS_RESUME = 3
PAUSES_RESUME = (2, 8)  # secondes entre deux essais (redéploiement du worker, démarrage à froid)


async def resumer_appel(id_appel: str, texte: str, appelant: str = "") -> None:
    """Garde la transcription, puis demande le résumé au summary-worker.

    La transcription est écrite d'abord (status « pending ») : avant, un worker indisponible
    faisait perdre l'appel entier. Un échec ne doit jamais gêner la fin de l'appel.
    """
    if not texte.strip():
        return
    base = {
        "call_id": id_appel or f"sans-id-{uuid4().hex}",
        "transcript": texte,
        "caller_number": appelant or None,
        "received_at": datetime.now(UTC).isoformat(),
    }
    try:
        await asyncio.to_thread(STOCKAGE.enregistrer_resume, base["call_id"], {**base, "status": "pending"})
    except Exception:
        logger.exception("Transcription non enregistree")
    resume = None
    for essai in range(ESSAIS_RESUME):
        try:
            async with httpx.AsyncClient(timeout=30) as http:
                reponse = await http.post(
                    f"{WORKER_URL}/summarize", json={"call_id": base["call_id"], "text": texte}
                )
                reponse.raise_for_status()
            resume = reponse.json()
            break
        except (httpx.HTTPError, ValueError) as erreur:
            logger.warning("summary-worker : essai %d echoue (%r)", essai + 1, erreur)
            if essai < len(PAUSES_RESUME):
                await asyncio.sleep(PAUSES_RESUME[essai])
    etat = {**(resume or {}), **base, "status": "done" if resume else "failed"}
    try:
        await asyncio.to_thread(STOCKAGE.enregistrer_resume, base["call_id"], etat)
    except Exception:
        logger.exception("Resume non enregistre")
    logger.info("Appel %s resume : %s", base["call_id"], etat["status"])


async def terminer_stt(stt, lecteur, tampon: bytearray) -> list[str]:
    """Envoie le reste du son, demande les derniers résultats, puis ferme. Renvoie les phrases finales."""
    finales: list[str] = []
    try:
        if tampon:
            await stt.send(bytes(tampon))
        await stt.send(json.dumps({"type": "CloseStream"}))
        finales = await asyncio.wait_for(lecteur, timeout=5)
        logger.debug("Transcription complete : %s", " ".join(finales))
    except (TimeoutError, websockets.ConnectionClosed):
        lecteur.cancel()
        logger.warning("Fin de transcription incomplete")
    finally:
        await stt.close()
    return finales
