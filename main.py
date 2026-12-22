import asyncio
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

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
from stockage import STOCKAGE, CreneauPris, Proprio
from telnyx_signature import deja_vu, evenement_verifie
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


def jours_de_conservation() -> int:
    """RETENTION_DAYS, lu au démarrage : une valeur illisible (« 30d ») arrête le démarrage au
    lieu de désactiver la purge sans rien dire, comme avant."""
    brute = (os.environ.get("RETENTION_DAYS") or "0").strip()
    if not brute.isdigit():
        raise RuntimeError(f"RETENTION_DAYS must be a whole number of days, got {brute!r}")
    return int(brute)


async def purger_transcriptions() -> None:
    """Efface les transcriptions plus vieilles que RETENTION_DAYS jours (le résumé reste).
    Sans la variable, rien n'est effacé : la durée de conservation est une décision du cabinet."""
    jours = jours_de_conservation()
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


def _signaler_echec(tache: asyncio.Task) -> None:
    if not tache.cancelled() and tache.exception() is not None:
        logging.getLogger(__name__).error("Tâche de fond arrêtée : %r", tache.exception())


@asynccontextmanager
async def lifespan(_app: FastAPI):
    jours_de_conservation()  # échoue tout de suite si la valeur est illisible
    await asyncio.to_thread(STOCKAGE.preparer)  # connexion à la base et schéma (rien en mémoire)
    tache = asyncio.create_task(prechauffer_salutation())
    index = asyncio.create_task(indexer_connaissances())
    chaud = asyncio.create_task(rag.garder_au_chaud())  # première recherche à 0,2 s au lieu de 1,7 s
    purge = asyncio.create_task(purger_transcriptions())
    purge.add_done_callback(_signaler_echec)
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
# Délais qui n'attendent pas : l'avis de réclamation contre une collectivité (90 jours à New York,
# GML 50-e) et la prescription (3 ans, CPLR 214). L'agent ne calcule aucun délai pour l'appelant ;
# ces seuils ne servent qu'à mettre le dossier en haut de la pile du cabinet.
ENTITE_PUBLIQUE_JOURS = 120
PRESCRIPTION_PROCHE_JOURS = 912  # environ deux ans et demi
HORIZON_RESERVATION_JOURS = 90
ENTITE_PUBLIQUE = re.compile(
    r"\b(city|county|town|village|state(?! farm)|government|federal|municipal|public|MTA|NYCT|NYCHA"
    r"|transit|bus|subway|school|board of education|DOE|police|NYPD|sheriff|fire department|FDNY"
    r"|department|DOT|parks|sanitation|post office|USPS|port authority|housing authority"
    r"|ciudad|condado|estado|escuela|polic[ií]a|autob[uú]s|metro)\b",
    re.IGNORECASE,
)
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
    # Facultative : un appelant qui ne sait plus (« sometime last summer ») ne doit pas pousser
    # le modèle à inventer une date, qui servirait ensuite à l'urgence et aux délais.
    accident_date: date | None = None
    accident_date_note: str | None = Field(default=None, max_length=200)
    accident_type: AccidentType
    injured: bool
    has_insurance: bool | None = None
    accident_location: str | None = Field(default=None, max_length=300)
    injury_details: str | None = Field(default=None, max_length=2000)
    # Partie adverse (conducteur, magasin, employeur, ville…) : sans elle, pas de vérification
    # de conflit d'intérêts avant que l'avocat parle à l'appelant.
    other_party: str | None = Field(default=None, max_length=300)
    language: Literal["en", "es", "other"] = "en"
    # Quand l'appelant n'est pas la victime (un parent pour son enfant, un proche) : son nom à
    # lui et le lien. caller_name reste la personne blessée.
    contact_name: str | None = Field(default=None, max_length=120)
    relationship: str | None = Field(default=None, max_length=60)
    call_id: str | None = Field(default=None, max_length=200)  # relie le dossier au résumé de l'appel

    @field_validator("phone")
    @classmethod
    def _telephone(cls, valeur: str) -> str:
        return _valider_telephone(valeur)

    @field_validator("accident_date")
    @classmethod
    def _pas_dans_le_futur(cls, valeur: date | None) -> date | None:
        if valeur is None:
            return None
        if valeur > aujourdhui_ny():
            raise ValueError("accident_date cannot be in the future")
        if valeur.year < 1950:
            raise ValueError("accident_date is too far in the past")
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
    # Posés par la passerelle d'après l'appel en cours (agent_vocal), jamais par le modèle.
    call_id: str | None = Field(default=None, max_length=200)
    caller_number: str | None = Field(default=None, max_length=40)

    @field_validator("phone")
    @classmethod
    def _telephone(cls, valeur: str) -> str:
        return _valider_telephone(valeur)


def raison_urgence(c: IntakeCase) -> str | None:
    """Pourquoi un dossier passe devant les autres, ou None.

    - recent_injury : blessé, accident de moins de 14 jours ;
    - public_entity : la partie adverse semble être une collectivité (avis de réclamation court) ;
    - limitations : accident de plus de deux ans et demi (prescription de 3 ans à New York) ;
    - unknown_date : blessé, date inconnue (aucun délai ne peut être écarté).
    """
    if c.accident_date is None:
        return "unknown_date" if c.injured else None
    jours = (aujourdhui_ny() - c.accident_date).days
    if c.injured and jours < URGENCE_JOURS:
        return "recent_injury"
    if c.other_party and ENTITE_PUBLIQUE.search(c.other_party) and jours <= ENTITE_PUBLIQUE_JOURS:
        return "public_entity"
    if jours >= PRESCRIPTION_PROCHE_JOURS:
        return "limitations"
    return None


def is_urgent(c: IntakeCase) -> bool:
    return raison_urgence(c) is not None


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


@app.get("/livez")
def livez():
    """Vivant, sans toucher à la base : la sonde de vie (liveness) ne doit pas redémarrer la
    passerelle, et couper les appels en cours, parce que la base a un hoquet."""
    return {"status": "ok"}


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
    raison = raison_urgence(case)
    donnees = case.model_dump(mode="json", exclude_none=True)
    # Un même appel n'a qu'un dossier : si l'agent corrige et réenregistre, on met à jour
    # (atomiquement : deux enregistrements simultanés ne créent plus deux dossiers).
    if case.call_id:
        case_id = STOCKAGE.enregistrer_dossier_d_appel(case.call_id, uuid.uuid4().hex, donnees)
    else:
        case_id = uuid.uuid4().hex
        STOCKAGE.enregistrer_dossier(case_id, donnees)
    # Un rendez-vous pris avant l'enregistrement (au nom du numéro) passe au dossier.
    STOCKAGE.rattacher(case.phone, case_id)
    logger.info("Dossier %s enregistre | urgence=%s", case_id, raison)
    return {
        "status": "received",
        "case_id": case_id,
        "caller_name": case.caller_name,
        "urgent": raison is not None,
    }


def _proprio(demande: ConsultationRequest, case_id: str | None) -> Proprio:
    """À qui sera le rendez-vous, et l'appelant a-t-il le droit de toucher celui qui existe.

    Le dossier de l'appel en cours s'il existe ; sinon le numéro donné. Dans ce dernier cas, un
    rendez-vous déjà pris sous ce numéro ne se déplace que si le réseau présente ce numéro, ou si
    le nom correspond : avant, citer le numéro d'un autre suffisait à déplacer son rendez-vous
    et à entendre la date de sa consultation."""
    if case_id:
        return Proprio(case_id, demande.phone)
    if demande.call_id and (du_dossier := STOCKAGE.dossier_par_appel(demande.call_id)):
        return Proprio(du_dossier, demande.phone)
    if demande.call_id is None and demande.caller_number is None:
        # Pas un appel en cours (assistant MCP du cabinet) : le dossier de ce numéro, s'il est seul.
        dossiers = [i for i, d in STOCKAGE.dossiers() if d.get("phone") == demande.phone]
        if len(dossiers) == 1:
            return Proprio(dossiers[0], demande.phone)
    proprio = Proprio(None, demande.phone)
    if demande.caller_number is not None and STOCKAGE.rendez_vous_de(proprio) is not None:
        nom = STOCKAGE.nom_du_rendez_vous(proprio) or ""
        meme_ligne = telephone.e164(demande.caller_number or "") == demande.phone
        if not meme_ligne and nom.casefold().strip() != demande.caller_name.casefold().strip():
            raise HTTPException(
                status_code=409,
                detail=(
                    "A consultation is already booked under this phone number for someone else. "
                    "For privacy it cannot be changed on this call: tell the caller the firm will "
                    "call them back to arrange it."
                ),
            )
    return proprio


@app.post("/consultations", dependencies=[Depends(interne.verifier)])
def book_consultation(demande: ConsultationRequest, case_id: str | None = None):
    """Réserve exactement le créneau demandé, ou refuse en proposant les plus proches.

    Avant, la route prenait « le premier créneau libre après » : une demande pour 11 h
    devenait 14 h, et l'agent l'annonçait sans que l'appelant l'ait choisi.
    Sans heure, le premier créneau libre de ce jour-là. Redemander le créneau déjà réservé
    ne change rien (un nouvel essai réseau ne déplace plus le rendez-vous).
    """
    maintenant = datetime.now(NEW_YORK)
    jour = demande.preferred_date
    if jour < maintenant.date():
        raise HTTPException(status_code=422, detail="preferred_date is in the past")
    if jour > maintenant.date() + timedelta(days=HORIZON_RESERVATION_JOURS):
        raise HTTPException(
            status_code=422,
            detail=f"Consultations can be booked up to {HORIZON_RESERVATION_JOURS} days ahead.",
        )
    if demande.preferred_hour is not None and demande.preferred_hour not in HEURES_CRENEAUX:
        raise HTTPException(
            status_code=422,
            detail="Consultations start at 10 AM, 2 PM or 4 PM New York time. " + _propositions(jour),
        )
    proprio = _proprio(demande, case_id)
    actuel = STOCKAGE.rendez_vous_de(proprio)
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
            ancien = STOCKAGE.reserver(proprio, demande.caller_name, nouveau)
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
async def call_ended(c: CallEnded):
    """Fin d'appel venue d'un autre canal que le flux Telnyx : même chemin que le flux (la
    transcription est gardée d'abord, puis résumée). Avant, cette route ne gardait rien et
    perdait l'appel si le worker était indisponible."""
    import telnyx_stream

    await telnyx_stream.resumer_appel(c.call_id, c.transcript)
    resume = await asyncio.to_thread(STOCKAGE.resume, c.call_id) or {}
    if resume.get("status") != "done":
        raise HTTPException(status_code=502, detail="summary-worker unavailable; transcript kept")
    return {"status": "summarized", "call_id": c.call_id, "summary": resume}


@app.post("/telnyx/webhook")
def telnyx_webhook(event: Annotated[dict, Depends(evenement_verifie)]):
    data = event.get("data", {})
    payload = data.get("payload", {})
    if deja_vu(data.get("id")):
        return {"received": True, "duplicate": True}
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


def _reserver(
    caller_name: str, phone: str, preferred_date: date, preferred_hour: int | None,
    case_id: str | None = None,
) -> dict:
    """Réservation par le cabinet (tableau de bord : `case_id` connu) ou l'assistant MCP (le
    dossier est retrouvé par le numéro, s'il n'y en a qu'un)."""
    demande = ConsultationRequest(
        caller_name=caller_name, phone=phone, preferred_date=preferred_date, preferred_hour=preferred_hour
    )
    try:
        return book_consultation(demande, case_id)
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


def _raison_urgence(dossier: dict) -> str | None:
    """Urgence d'un dossier enregistré. Un ancien dossier qui ne passe plus la validation
    (numéro illisible, saisi avant les règles actuelles) reste lisible : on calcule sans elle."""
    try:
        brute = dossier.get("accident_date")
        return raison_urgence(IntakeCase.model_construct(
            injured=bool(dossier.get("injured")),
            accident_date=date.fromisoformat(brute) if brute else None,
            other_party=dossier.get("other_party"),
        ))
    except (TypeError, ValueError):
        return None


def _est_urgent(dossier: dict) -> bool:
    return _raison_urgence(dossier) is not None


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
        raison_urgence=_raison_urgence,
        reserver=_reserver,
        valider=_valider_dossier,
        nouvel_id=lambda: uuid.uuid4().hex,
        aujourdhui=aujourdhui_ny,
    )
)
