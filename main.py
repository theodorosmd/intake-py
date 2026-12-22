import asyncio
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

import httpx
from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator
from starlette.routing import Route

import calendrier
import confidentialite
import interne
import mcp_outils
import rag
import staff_api
import telephone
from stockage import STOCKAGE, CreneauPris
from telnyx_signature import evenement_verifie
from telnyx_stream import router as telnyx_router

confidentialite.installer()  # noms et numéros masqués dans tous les journaux


async def prechauffer_salutation() -> None:
    """Synthétise la salutation dès le démarrage : le premier appel n'attend plus ~3 s."""
    import agent_vocal

    try:
        await agent_vocal.synthese_vocale(agent_vocal.SALUTATION)
    except Exception as erreur:  # noqa: BLE001 — pas bloquant : elle sera faite au premier appel
        logging.getLogger(__name__).warning("Salutation non préparée : %r", erreur)


async def indexer_connaissances() -> None:
    """Met à jour la base de connaissances au démarrage, sans retarder les appels."""
    try:
        await rag.indexer(STOCKAGE)
    except Exception as erreur:  # noqa: BLE001 — l'agent fonctionne sans, il dira qu'il ne sait pas
        logging.getLogger(__name__).warning("Base de connaissances non indexée : %r", erreur)


async def purger_transcriptions() -> None:
    """Efface les transcriptions plus vieilles que RETENTION_DAYS jours (le résumé reste).
    Sans la variable, rien n'est effacé : la durée de conservation est une décision du cabinet."""
    jours = int(os.environ.get("RETENTION_DAYS") or 0)
    if jours <= 0:
        return
    while True:
        try:
            limite = datetime.now(NEW_YORK) - timedelta(days=jours)
            nb = await asyncio.to_thread(STOCKAGE.purger_transcriptions, limite)
            logging.getLogger(__name__).info("Transcriptions effacees (plus de %d jours) : %d", jours, nb)
        except Exception as erreur:  # noqa: BLE001 — on réessaiera demain
            logging.getLogger(__name__).warning("Purge impossible : %r", erreur)
        await asyncio.sleep(24 * 3600)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await asyncio.to_thread(STOCKAGE.preparer)  # connexion à la base et schéma (rien en mémoire)
    tache = asyncio.create_task(prechauffer_salutation())
    index = asyncio.create_task(indexer_connaissances())
    chaud = asyncio.create_task(rag.garder_au_chaud())  # première recherche à 0,2 s au lieu de 1,7 s
    purge = asyncio.create_task(purger_transcriptions())
    async with POINT_MCP.demarrer():  # le serveur MCP de /mcp vit avec l'application
        yield
    tache.cancel()
    index.cancel()
    chaud.cancel()
    purge.cancel()
    await asyncio.to_thread(STOCKAGE.fermer)


# La documentation interactive liste les routes internes : fermée sauf demande explicite.
_DOCS = os.environ.get("API_DOCS") == "1"
app = FastAPI(
    title="call-gateway",
    lifespan=lifespan,
    docs_url="/docs" if _DOCS else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _DOCS else None,
)
logger = logging.getLogger("uvicorn.error")

AccidentType = Literal["car", "slip_and_fall", "work", "other"]
URGENCE_JOURS = 14
WORKER_URL = os.environ.get("WORKER_URL", "http://127.0.0.1:8001")
NEW_YORK = ZoneInfo("America/New_York")
HEURES_CRENEAUX = [10, 14, 16]
ESSAIS_RESERVATION = 3  # si deux appelants visent le même créneau au même instant


def aujourdhui_ny() -> date:
    """La date du jour à New York : le conteneur tourne en UTC, un dossier saisi à 21 h
    (heure de New York) changeait de jour et perdait son urgence un jour trop tôt."""
    return datetime.now(NEW_YORK).date()


def _valider_telephone(valeur: str) -> str:
    forme = telephone.e164(valeur)
    if forme is None:
        raise ValueError("phone must be a 10-digit US number, or an international number starting with +")
    return forme


class IntakeCase(BaseModel):
    caller_name: str = Field(min_length=1, max_length=120)
    phone: str = Field(min_length=7, max_length=40)
    accident_date: date
    accident_type: AccidentType
    injured: bool
    has_insurance: bool | None = None
    accident_location: str | None = Field(default=None, max_length=300)
    injury_details: str | None = Field(default=None, max_length=2000)
    # Partie adverse (conducteur, magasin, employeur, ville…) : sans elle, pas de vérification
    # de conflit d'intérêts avant que l'avocat parle à l'appelant.
    other_party: str | None = Field(default=None, max_length=300)
    language: Literal["en", "es", "other"] = "en"
    call_id: str | None = Field(default=None, max_length=200)  # relie le dossier au résumé de l'appel

    @field_validator("phone")
    @classmethod
    def _telephone(cls, valeur: str) -> str:
        return _valider_telephone(valeur)

    @field_validator("accident_date")
    @classmethod
    def _pas_dans_le_futur(cls, valeur: date) -> date:
        if valeur > aujourdhui_ny():
            raise ValueError("accident_date cannot be in the future")
        return valeur


class CallEnded(BaseModel):
    call_id: str = Field(min_length=1, max_length=200)
    transcript: str = Field(min_length=1, max_length=60_000)


class KnowledgeQuery(BaseModel):
    question: str = Field(min_length=3, max_length=500)


class ConsultationRequest(BaseModel):
    caller_name: str = Field(min_length=1, max_length=120)
    phone: str = Field(min_length=7, max_length=40)
    preferred_date: date
    preferred_hour: int | None = Field(default=None, ge=0, le=23)

    @field_validator("phone")
    @classmethod
    def _telephone(cls, valeur: str) -> str:
        return _valider_telephone(valeur)


def is_urgent(c: IntakeCase) -> bool:
    jours_ecoules = (aujourdhui_ny() - c.accident_date).days
    return c.injured and jours_ecoules < URGENCE_JOURS


def a_voix_haute(creneau: datetime) -> str:
    return creneau.astimezone(NEW_YORK).strftime("%A, %B %d at %I %p").replace(" 0", " ")


def creneaux_du_jour(jour: date) -> list[datetime]:
    if not calendrier.ouvre(jour):
        return []
    return [datetime(jour.year, jour.month, jour.day, h, tzinfo=NEW_YORK) for h in HEURES_CRENEAUX]


def creneaux_libres(a_partir_du: date, nb: int = 3, liberes: frozenset = frozenset()) -> list[datetime]:
    """Les `nb` premiers créneaux libres à partir d'une date (jours fériés et week-ends exclus)."""
    maintenant = datetime.now(NEW_YORK)
    pris = STOCKAGE.creneaux_pris() - liberes
    jour = max(a_partir_du, maintenant.date())
    trouves: list[datetime] = []
    for _ in range(45):
        trouves += [c for c in creneaux_du_jour(jour) if c > maintenant and c not in pris]
        if len(trouves) >= nb:
            break
        jour += timedelta(days=1)
    return trouves[:nb]


def premier_creneau_libre(a_partir_du: date, heure_min: int | None = None) -> datetime:
    """Premier créneau libre à partir d'une date et d'une heure (outil MCP find_next_slot)."""
    for creneau in creneaux_libres(a_partir_du, nb=12):
        if creneau.date() > a_partir_du or heure_min is None or creneau.hour >= heure_min:
            return creneau
    raise HTTPException(status_code=409, detail="No free consultation slot in the next six weeks")


def _propositions(a_partir_du: date, liberes: frozenset = frozenset()) -> str:
    libres = creneaux_libres(a_partir_du, liberes=liberes)
    if not libres:
        return "No free slot in the next six weeks."
    return "Nearest free slots: " + "; ".join(a_voix_haute(c) for c in libres) + "."


@app.get("/health")
def health():
    """Vivant et relié à sa base : une gateway sans base ne peut rien enregistrer."""
    try:
        STOCKAGE.dossier("__health__")
    except Exception as erreur:
        logger.warning("Base injoignable : %r", erreur)
        raise HTTPException(status_code=503, detail="database unreachable") from erreur
    return {"status": "ok"}


@app.post("/intake", dependencies=[Depends(interne.verifier)])
def receive_intake(case: IntakeCase):
    urgent = is_urgent(case)
    # Un même appel n'a qu'un dossier : si l'agent corrige et réenregistre, on met à jour.
    case_id = (case.call_id and STOCKAGE.dossier_par_appel(case.call_id)) or uuid.uuid4().hex
    STOCKAGE.enregistrer_dossier(case_id, case.model_dump(mode="json"))
    logger.info("Dossier %s enregistre | urgent=%s", case_id, urgent)
    return {
        "status": "received",
        "case_id": case_id,
        "caller_name": case.caller_name,
        "urgent": urgent,
    }


@app.post("/consultations", dependencies=[Depends(interne.verifier)])
def book_consultation(demande: ConsultationRequest):
    """Réserve exactement le créneau demandé, ou refuse en proposant les plus proches.

    Avant, la route prenait « le premier créneau libre après » : une demande pour 11 h
    devenait 14 h, et l'agent l'annonçait sans que l'appelant l'ait choisi.
    Sans heure, le premier créneau libre de ce jour-là. Redemander le créneau déjà réservé
    ne change rien (un nouvel essai réseau ne déplace plus le rendez-vous).
    """
    cle = demande.phone  # déjà en E.164
    maintenant = datetime.now(NEW_YORK)
    jour = demande.preferred_date
    if jour < maintenant.date():
        raise HTTPException(status_code=422, detail="preferred_date is in the past")
    if demande.preferred_hour is not None and demande.preferred_hour not in HEURES_CRENEAUX:
        raise HTTPException(
            status_code=422,
            detail="Consultations start at 10 AM, 2 PM or 4 PM New York time. " + _propositions(jour),
        )
    actuel = STOCKAGE.rendez_vous_de(cle)
    liberes = frozenset({actuel}) if actuel else frozenset()
    candidats = [
        c for c in creneaux_du_jour(jour)
        if c > maintenant and (demande.preferred_hour is None or c.hour == demande.preferred_hour)
    ]
    if actuel is not None and actuel in candidats:
        return {
            "status": "unchanged",
            "slot": actuel.isoformat(),
            "slot_spoken": a_voix_haute(actuel),
            "previous_slot_spoken": None,
        }
    if not calendrier.ouvre(jour):
        raise HTTPException(
            status_code=409,
            detail=f"The firm is closed on {jour:%A, %B} {jour.day}. " + _propositions(jour, liberes),
        )
    ancien = None
    for _ in range(ESSAIS_RESERVATION):
        pris = STOCKAGE.creneaux_pris() - liberes
        libres = [c for c in candidats if c not in pris]
        if not libres:
            raise HTTPException(
                status_code=409,
                detail="That time is not available. " + _propositions(jour, liberes),
            )
        nouveau = libres[0]
        try:
            ancien = STOCKAGE.reserver(cle, demande.caller_name, nouveau)
            break
        except CreneauPris:
            logger.warning("Creneau %s pris entre-temps, nouvel essai", nouveau.isoformat())
    else:
        raise HTTPException(status_code=409, detail="That time was just taken. " + _propositions(jour))
    logger.info("Consultation %s le %s", "deplacee" if ancien else "reservee", nouveau.isoformat())
    return {
        "status": "rescheduled" if ancien else "booked",
        "slot": nouveau.isoformat(),
        "slot_spoken": a_voix_haute(nouveau),
        "previous_slot_spoken": a_voix_haute(ancien) if ancien else None,
    }


@app.post("/knowledge/search", dependencies=[Depends(interne.verifier)])
async def search_knowledge(q: KnowledgeQuery):
    """Recherche dans les informations du cabinet (outil search_firm_info de l'agent)."""
    try:
        return await rag.rechercher(STOCKAGE, q.question)
    except Exception as erreur:
        logger.warning("Recherche impossible : %r", erreur)
        raise HTTPException(status_code=503, detail="knowledge search unavailable") from erreur


@app.post("/call-ended", dependencies=[Depends(interne.verifier)])
def call_ended(c: CallEnded):
    debut = time.perf_counter()
    try:
        reponse = httpx.post(
            f"{WORKER_URL}/summarize",
            json={"call_id": c.call_id, "text": c.transcript},
            timeout=30,
        )
        reponse.raise_for_status()
    except httpx.HTTPError as erreur:
        logger.warning("summary-worker injoignable : %r", erreur)
        raise HTTPException(
            status_code=502, detail="summary-worker unavailable"
        ) from erreur
    duree_ms = round((time.perf_counter() - debut) * 1000)
    return {
        "status": "summarized",
        "call_id": c.call_id,
        "summary": reponse.json(),
        "worker_ms": duree_ms,
    }


@app.post("/telnyx/webhook")
def telnyx_webhook(event: Annotated[dict, Depends(evenement_verifie)]):
    data = event.get("data", {})
    payload = data.get("payload", {})
    logger.info(
        "Telnyx %s | de %s vers %s | call_control_id=%s",
        data.get("event_type"),
        payload.get("from"),
        payload.get("to"),
        payload.get("call_control_id"),
    )
    return {"received": True}
app.include_router(telnyx_router)


# ---------- Serveur MCP : les mêmes données, interrogées depuis un assistant IA ----------


def _creneau_libre(preferred_date: date, preferred_hour: int | None) -> dict:
    try:
        creneau = premier_creneau_libre(preferred_date, preferred_hour)
    except HTTPException as erreur:
        raise ValueError(erreur.detail) from erreur
    return {"slot": creneau.isoformat(), "slot_spoken": a_voix_haute(creneau)}


def _reserver(caller_name: str, phone: str, preferred_date: date, preferred_hour: int | None) -> dict:
    try:
        return book_consultation(
            ConsultationRequest(
                caller_name=caller_name,
                phone=phone,
                preferred_date=preferred_date,
                preferred_hour=preferred_hour,
            )
        )
    except HTTPException as erreur:
        raise ValueError(erreur.detail) from erreur


def _valider_dossier(donnees: dict) -> dict:
    """Règles d'un dossier (celles de l'agent) pour une saisie ou une correction à la main."""
    from pydantic import ValidationError

    try:
        return IntakeCase(**donnees).model_dump(mode="json")
    except ValidationError as erreur:
        raise ValueError(
            "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in erreur.errors())
        ) from erreur


def _est_urgent(dossier: dict) -> bool:
    """Urgence d'un dossier enregistré. Un ancien dossier qui ne passe plus la validation
    (numéro illisible, saisi avant les règles actuelles) reste lisible : on calcule sans elle."""
    try:
        return is_urgent(IntakeCase.model_construct(
            injured=bool(dossier.get("injured")),
            accident_date=date.fromisoformat(dossier["accident_date"]),
        ))
    except (KeyError, TypeError, ValueError):
        return False


MCP = mcp_outils.creer_serveur(
    stockage=STOCKAGE,
    rechercher=lambda question: rag.rechercher(STOCKAGE, question),
    est_urgent=_est_urgent,
    creneau_libre=_creneau_libre,
    reserver=_reserver,
)
POINT_MCP = mcp_outils.PointAccesMCP(MCP)
app.router.routes.append(Route("/mcp", POINT_MCP))


# ---------- API du tableau de bord du cabinet (application web intake-desk) ----------

app.include_router(
    staff_api.creer_routeur(
        stockage=STOCKAGE,
        est_urgent=_est_urgent,
        reserver=_reserver,
        valider=_valider_dossier,
        nouvel_id=lambda: uuid.uuid4().hex,
        aujourdhui=aujourdhui_ny,
    )
)
