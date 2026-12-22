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


VALIDITE_URL_FLUX = 300  # secondes : Telnyx ouvre le flux juste après le décrochage
DUREE_MAX_APPEL = 45 * 60  # au-delà, l'appel est raccroché côté passerelle (ligne oubliée, robot)

# Numéro de l'appelant par appel, gardé ici au lieu de l'URL du flux : uvicorn journalise l'URL
# des WebSockets, et le numéro y apparaissait en clair (encodé %2B1…, que le masquage ne voyait
# pas). Une seule copie de la passerelle (voir README) : la mémoire du processus suffit.
_APPELANTS: dict[str, tuple[str, float]] = {}
_FLUX_OUVERTS: dict[str, float] = {}


def _oublier_anciens(maintenant: float) -> None:
    for table in (_APPELANTS, _FLUX_OUVERTS):
        for cle in [c for c, v in table.items() if (v[1] if isinstance(v, tuple) else v) < maintenant - 3600]:
            table.pop(cle, None)


def signature_flux(call_control_id: str, expire: int) -> str:
    """Signature de l'URL du flux audio : seul Telnyx, qui la reçoit de nous après un webhook
    signé, peut ouvrir /telnyx/media pour cet appel, une seule fois et avant `expire`. Avant,
    une URL captée restait valable pour toujours et une seconde connexion écrasait la
    transcription du vrai appel. La clé dérive de TELNYX_API_KEY : identique sur toutes les copies."""
    cle = hashlib.sha256(b"telnyx-media|" + os.environ.get("TELNYX_API_KEY", "").encode()).digest()
    return hmac.new(cle, f"{call_control_id}|{expire}".encode(), hashlib.sha256).hexdigest()


def url_flux(call_control_id: str, appelant: str = "") -> str:
    maintenant = time.time()
    _oublier_anciens(maintenant)
    _APPELANTS[call_control_id] = (appelant, maintenant)
    expire = int(maintenant) + VALIDITE_URL_FLUX
    requete = urlencode({"call": call_control_id, "exp": expire, "sig": signature_flux(call_control_id, expire)})
    return f"wss://{os.environ['PUBLIC_HOST']}/telnyx/media?{requete}"


def flux_autorise(call_control_id: str, expire: str, signature: str) -> bool:
    """Signature valide, pas expirée, et premier usage de cette URL."""
    if not call_control_id or not os.environ.get("TELNYX_API_KEY") or not expire.isdigit():
        return False
    if not hmac.compare_digest(signature.encode(), signature_flux(call_control_id, int(expire)).encode()):
        return False
    maintenant = time.time()
    if int(expire) < maintenant or call_control_id in _FLUX_OUVERTS:
        return False
    _FLUX_OUVERTS[call_control_id] = maintenant
    return True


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


SILENCE_RELANCE = 15  # secondes sans un mot de l'appelant, l'agent ne parlant pas
AU_REVOIR = "I haven't heard anything, so I'll end the call now. Please call back anytime. Goodbye."
AU_REVOIR_ES = "No le escucho, así que voy a terminar la llamada. Puede volver a llamar cuando quiera. Adiós."


async def raccrocher(call_control_id: str) -> None:
    entetes = {"Authorization": f"Bearer {os.environ.get('TELNYX_API_KEY', '')}"}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(f"{TELNYX_API}/calls/{call_control_id}/actions/hangup", json={}, headers=entetes)
    except httpx.HTTPError as erreur:
        logger.warning("Raccrochage impossible : %r", erreur)


async def distribuer_tours(conv: Conversation, tours: asyncio.Queue, id_appel: str = "") -> None:
    """Salue, puis confie chaque phrase finie à la conversation, sans attendre.

    Un appelant silencieux (ligne coupée sans raccrocher, téléphone posé) est relancé une fois,
    puis l'appel se termine : avant, la ligne restait ouverte jusqu'à la durée maximale."""
    await conv.saluer()
    relance = False
    while True:
        try:
            phrase, fin_parole = await asyncio.wait_for(tours.get(), timeout=SILENCE_RELANCE)
        except TimeoutError:
            if conv.occupe():
                continue  # l'agent parle ou réfléchit : ce n'est pas un silence de l'appelant
            if not relance:
                relance = True
                await conv.dire(conv.phrase(agent_vocal.RELANCE, agent_vocal.RELANCE_ES), "relance")
                continue
            await conv.dire(conv.phrase(AU_REVOIR, AU_REVOIR_ES), "au-revoir")
            await asyncio.sleep(6)  # le temps que la phrase soit jouée
            if id_appel:
                await raccrocher(id_appel)
            return
        relance = False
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
    if not flux_autorise(appel, ws.query_params.get("exp", ""), ws.query_params.get("sig", "")):
        logger.warning("Flux audio refuse : signature absente, invalide, expiree ou deja utilisee")
        await ws.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    appelant = _APPELANTS.get(appel, ("", 0))[0]
    await ws.accept()
    garder_audio = os.environ.get("ENREGISTRER_AUDIO") == "1"  # sinon, rien n'est gardé en mémoire
    audio = bytearray()
    tampon = bytearray()
    paquets = 0
    octets = 0
    stt = None
    lecteur = None
    tours = asyncio.Queue()
    conv = Conversation(ws)
    agent = None
    id_appel = appel
    debut = time.monotonic()
    try:
        while True:
            if time.monotonic() - debut > DUREE_MAX_APPEL:
                logger.warning("Appel coupe apres %d minutes", DUREE_MAX_APPEL // 60)
                break
            message = await ws.receive_json()
            evenement = message.get("event")
            if evenement == "start":
                logger.info("Stream demarre : %s", (message.get("start") or {}).get("media_format"))
                # La tâche de l'agent copie le contexte à sa création : elle connaît l'appel.
                agent_vocal.APPEL_EN_COURS.set(id_appel)
                agent_vocal.APPELANT_EN_COURS.set(appelant)
                agent = asyncio.create_task(distribuer_tours(conv, tours, id_appel))
                try:
                    stt = await ouvrir_stt()
                    lecteur = asyncio.create_task(
                        lire_transcriptions(stt, tours, conv.appelant_parle)
                    )
                except (OSError, websockets.WebSocketException) as erreur:
                    logger.warning("Transcription indisponible : %s", erreur)
                    # Sans transcription, l'agent n'entend rien : il le dit au lieu d'un silence.
                    asyncio.create_task(conv.dire(agent_vocal.PANNE_ECOUTE, "panne"))  # avant tout échange : en anglais
            elif evenement == "media":
                morceau = base64.b64decode(message["media"]["payload"])
                paquets += 1
                octets += len(morceau)
                if garder_audio:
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
    except Exception as erreur:  # noqa: BLE001 - trame illisible : on termine l'appel proprement
        logger.warning("Flux audio interrompu : %s", type(erreur).__name__)
    finally:
        # Quoi qu'il arrive (trame invalide, coupure), l'agent s'arrête, la transcription se
        # ferme et l'appel est gardé : avant, une seule trame illisible sautait tout cela.
        if agent:
            agent.cancel()
        try:
            await conv.terminer()
        except Exception:  # noqa: BLE001
            logger.warning("Fin de conversation incomplete")
        logger.info("%d paquets, %.1f s d'audio", paquets, octets / 8000)
        if audio and (chemin := enregistrer(bytes(audio))):
            logger.info("Audio enregistre : %s", chemin)
        finales = []
        if stt:
            finales = await terminer_stt(stt, lecteur, tampon)
        await resumer_appel(id_appel, transcription_de(conv, finales), appelant)


def transcription_de(conv: Conversation, finales: list[str]) -> str:
    """Les deux voix (« Caller: » / « Agent: ») : seules, les réponses de l'appelant ne disaient
    pas à quoi elles répondaient (« Were you hurt? » / « Yes. »). Sans tour d'appelant, le texte
    brut de la transcription."""
    lignes = [
        f"{'Caller' if m['role'] == 'user' else 'Agent'}: {m['content'].strip()}"
        for m in conv.historique
        if m["role"] in ("user", "assistant") and (m.get("content") or "").strip()
    ]
    if any(ligne.startswith("Caller:") for ligne in lignes):
        return "\n".join(lignes)
    return " ".join(finales)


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
            # 45 s : plus que le délai du worker (15 s, une tentative) et du proxy LiteLLM ; avant,
            # la passerelle relançait pendant que le worker travaillait encore (dépense doublée).
            async with httpx.AsyncClient(timeout=45) as http:
                reponse = await http.post(
                    f"{WORKER_URL}/summarize",
                    json={"call_id": base["call_id"], "text": texte},
                    headers={"X-Internal-Token": os.environ.get("INTERNAL_TOKEN", "")},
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
