"""API du tableau de bord du cabinet : avocats et secrétariat suivent les dossiers pris au téléphone.

L'application web (dépôt ai-labs, dossier intake-desk) l'appelle depuis son serveur, jamais depuis
le navigateur : le jeton reste côté serveur. Chaque requête porte :

- `Authorization: Bearer <STAFF_API_TOKEN>` ; sans jeton configuré, tout est refusé (503) ;
- `X-Staff-User` (encodé en pourcentage, pour les noms hors ASCII) et `X-Staff-Role`
  (attorney | staff), lectures comprises : l'application web a authentifié la personne, la
  passerelle applique les droits du rôle, inscrit les écritures au journal et trace les lectures.

Modèle de confiance : le jeton est partagé entre l'application web et la passerelle. Qui le
détient peut se déclarer avocat ; il ne doit donc jamais quitter ces deux serveurs.

Règles métier :
- seul un avocat accepte (`retained`) ou refuse (`declined`) un dossier, et seul un avocat le
  rouvre ensuite ; accepter demande une vérification de conflit « clear » ; refuser demande un motif ;
- chaque changement (étape, avocat, faits, rendez-vous) laisse une ligne dans le journal ;
- deux modifications simultanées : la seconde reçoit 409 au lieu d'écraser la première ; les faits,
  l'étape et le journal s'écrivent dans une seule transaction ;
- changer la partie adverse ou le nom remet la vérification de conflit à « pending » ;
- une fois le dossier accepté ou refusé, seul un avocat touche au conflit et à la lettre ;
- un rendez-vous appartient au dossier (pas au numéro) ; refuser le dossier l'annule, et un dossier
  refusé ne prend pas de rendez-vous.
"""

import hmac
import logging
import os
from collections.abc import Callable
from datetime import date, datetime
from typing import Annotated, Any, Literal
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

import telephone
from stockage import Proprio, Stockage

logger = logging.getLogger("uvicorn.error")

Statut = Literal["new", "contacted", "consult_booked", "retained", "declined"]
Role = Literal["attorney", "staff"]
Conflit = Literal["pending", "clear", "conflict"]
STATUTS_AVOCAT = {"retained", "declined"}
NEW_YORK = ZoneInfo("America/New_York")
LIBELLES = {
    "new": "New",
    "contacted": "Contacted",
    "consult_booked": "Consultation booked",
    "retained": "Retained",
    "declined": "Declined",
}
LIBELLES_CONFLIT = {"pending": "pending", "clear": "clear", "conflict": "conflict found"}
# Faits du dossier modifiables depuis le tableau de bord, avec leur libellé dans le journal.
FAITS = {
    "caller_name": "Name",
    "phone": "Phone",
    "accident_date": "Accident date",
    "accident_type": "Accident type",
    "injured": "Injured",
    "has_insurance": "Insurance",
    "accident_location": "Location",
    "injury_details": "What happened",
    "other_party": "Other party",
    "language": "Language",
    "accident_date_note": "Accident date note",
    "contact_name": "Caller (if not the injured person)",
    "relationship": "Relationship",
}


def cle_tel(phone: str) -> str:
    """Clé de rendez-vous d'un numéro (E.164) : voir telephone.py."""
    return telephone.cle(phone)


def a_voix_haute(creneau: datetime) -> str:
    """« Monday, November 3 at 2 PM », heure du cabinet (même tournure que main.a_voix_haute)."""
    return creneau.astimezone(NEW_YORK).strftime("%A, %B %d at %I %p").replace(" 0", " ")


def verifier_jeton(authorization: Annotated[str, Header()] = "") -> None:
    attendu = os.environ.get("STAFF_API_TOKEN", "")
    if not attendu:
        raise HTTPException(status_code=503, detail="Staff API disabled")
    if not hmac.compare_digest(authorization.encode(), f"Bearer {attendu}".encode()):
        raise HTTPException(status_code=401, detail="Invalid token")


class Auteur(BaseModel):
    nom: str
    role: Role


def auteur(
    # 120 caractères une fois décodés ; encodés en pourcentage, jusqu'à 12 octets chacun.
    x_staff_user: Annotated[str, Header(min_length=1, max_length=1500)],
    x_staff_role: Annotated[Role, Header()],
) -> Auteur:
    nom = unquote(x_staff_user).strip()
    if not nom or len(nom) > 120:
        raise HTTPException(status_code=422, detail="X-Staff-User must be 1 to 120 characters")
    return Auteur(nom=nom, role=x_staff_role)


Qui = Annotated[Auteur, Depends(auteur)]


class Strict(BaseModel):
    # Un champ mal orthographié (« stauts ») renvoyait 200 sans rien changer.
    model_config = ConfigDict(extra="forbid")


class Faits(Strict):
    caller_name: str | None = Field(default=None, min_length=1, max_length=120)
    phone: str | None = Field(default=None, max_length=40)
    accident_date: date | None = None
    accident_date_note: str | None = Field(default=None, max_length=200)
    accident_type: Literal["car", "slip_and_fall", "work", "other"] | None = None
    injured: bool | None = None
    has_insurance: bool | None = None
    accident_location: str | None = Field(default=None, max_length=300)
    injury_details: str | None = Field(default=None, max_length=2000)
    other_party: str | None = Field(default=None, max_length=300)
    language: Literal["en", "es", "other"] | None = None
    contact_name: str | None = Field(default=None, max_length=120)
    relationship: str | None = Field(default=None, max_length=60)


class MiseAJour(Strict):
    status: Statut | None = None
    # Chaîne vide = retirer l'avocat ; absent = ne pas toucher.
    assignee: str | None = Field(default=None, max_length=120)
    conflict_check: Conflit | None = None
    # Obligatoire pour refuser un dossier : il figure au journal et dans la lettre de refus.
    reason: str | None = Field(default=None, max_length=500)
    letter_sent: bool | None = None  # lettre de non-représentation envoyée
    facts: Faits | None = None
    # Étape lue par l'écran au moment du clic : si elle a changé entre-temps, 409.
    expected_status: Statut | None = None


class Note(Strict):
    body: str = Field(min_length=1, max_length=4000)


class DemandeRendezVous(Strict):
    preferred_date: date
    preferred_hour: int | None = Field(default=None, ge=0, le=23)


class NouveauDossier(Faits):
    caller_name: str = Field(min_length=1, max_length=120)
    phone: str = Field(max_length=40)
    accident_type: Literal["car", "slip_and_fall", "work", "other"]
    injured: bool
    call_id: str | None = Field(default=None, max_length=200)


def _affiche(valeur: Any) -> str:
    if isinstance(valeur, bool):
        return "yes" if valeur else "no"
    return "—" if valeur in (None, "") else str(valeur)


def creer_routeur(
    *,
    stockage: Stockage,
    est_urgent: Callable[[dict], bool],
    raison_urgence: Callable[[dict], str | None],
    reserver: Callable[..., dict[str, Any]],
    valider: Callable[[dict], dict],
    nouvel_id: Callable[[], str],
    aujourdhui: Callable[[], date],
) -> APIRouter:
    """`valider` applique les règles d'un dossier de l'agent (IntakeCase) et renvoie sa forme
    normalisée ; `aujourdhui` donne la date du jour à New York."""
    routeur = APIRouter(
        prefix="/staff", dependencies=[Depends(verifier_jeton), Depends(auteur)], tags=["staff"]
    )

    def rendez_vous_par_dossier() -> dict[str, dict]:
        return {r["case_id"]: r for r in stockage.rendez_vous_detailles() if r.get("case_id")}

    def proprio(ligne: dict) -> Proprio:
        return Proprio(ligne["case_id"], cle_tel(ligne["data"].get("phone", "")))

    def jours_depuis(accident: str | None) -> int | None:
        try:
            return (aujourdhui() - date.fromisoformat(accident)).days if accident else None
        except ValueError:
            return None

    def presenter(ligne: dict, rdv: dict[str, dict], appels: set[str]) -> dict:
        dossier = ligne["data"]
        consultation = rdv.get(ligne["case_id"])
        return {
            "case_id": ligne["case_id"],
            "language": "en",
            **dossier,
            "urgent": est_urgent(dossier),
            "urgency_reason": raison_urgence(dossier),
            "days_since_accident": jours_depuis(dossier.get("accident_date")),
            "status": ligne["status"],
            "assignee": ligne["assignee"],
            "conflict_check": ligne.get("conflict_check") or "pending",
            "letter_sent_at": ligne.get("letter_sent_at"),
            "created_at": ligne["created_at"],
            "updated_at": ligne["updated_at"],
            "consultation": (
                {"slot": consultation["slot"], "booked_at": consultation["booked_at"]}
                if consultation
                else None
            ),
            "has_call_summary": dossier.get("call_id") in appels,
        }

    def ligne_du_dossier(case_id: str) -> dict:
        ligne = stockage.dossier_suivi(case_id)
        if ligne is None:
            raise HTTPException(status_code=404, detail="Unknown case")
        return ligne

    def detail(case_id: str) -> dict:
        ligne = ligne_du_dossier(case_id)
        call_id = ligne["data"].get("call_id")
        resume = stockage.resume(call_id) if call_id else None
        cas = presenter(ligne, rendez_vous_par_dossier(), {call_id} if resume else set())
        cas["call_summary"] = resume
        cas["notes"] = stockage.notes(case_id)
        return cas

    def appliquer(
        ligne: dict, changements: dict, evenements: list[str], qui: Auteur, faits: dict | None = None
    ) -> None:
        ok = stockage.modifier_suivi(
            ligne["case_id"], changements, [(qui.nom, qui.role, e) for e in evenements],
            statut_attendu=ligne["status"], faits=faits,
        )
        if not ok:
            raise HTTPException(
                status_code=409, detail="Someone else changed this case. Reload and try again."
            )

    @routeur.get("/cases")
    def lister_dossiers(qui: Qui, limit: Annotated[int, Query(ge=1, le=2000)] = 500) -> list[dict]:
        rdv = rendez_vous_par_dossier()
        appels = {r["call_id"] for r in stockage.resumes(transcriptions=False) if r.get("call_id")}
        logger.info("Liste des dossiers lue par %s (%s)", qui.nom, qui.role)
        return [presenter(ligne, rdv, appels) for ligne in stockage.dossiers_suivis(limit)]

    @routeur.post("/cases", status_code=201)
    def creer_dossier(nouveau: NouveauDossier, qui: Qui) -> dict:
        """Dossier saisi à la main (visite au cabinet, appel manqué rappelé)."""
        try:
            donnees = valider(nouveau.model_dump(mode="json", exclude_none=True))
        except ValueError as erreur:
            raise HTTPException(status_code=422, detail=str(erreur)) from erreur
        if nouveau.call_id and stockage.dossier_par_appel(nouveau.call_id):
            # Avant, ce POST remplaçait en silence le dossier de l'agent (même un dossier accepté).
            raise HTTPException(
                status_code=409, detail="This call already has a case. Open it and correct the details."
            )
        case_id = nouvel_id()
        stockage.enregistrer_dossier(case_id, donnees)
        stockage.rattacher(donnees["phone"], case_id)
        stockage.ajouter_note(case_id, "event", qui.nom, qui.role, "Case entered by hand")
        return detail(case_id)

    @routeur.get("/cases/{case_id}")
    def lire_dossier(case_id: str, qui: Qui) -> dict:
        logger.info("Dossier %s lu par %s (%s)", case_id, qui.nom, qui.role)
        return detail(case_id)

    @routeur.patch("/cases/{case_id}")
    def modifier_dossier(case_id: str, maj: MiseAJour, qui: Qui) -> dict:
        actuel = ligne_du_dossier(case_id)
        if maj.expected_status is not None and maj.expected_status != actuel["status"]:
            raise HTTPException(
                status_code=409, detail="Someone else changed this case. Reload and try again."
            )
        changements: dict[str, Any] = {}
        journal: list[str] = []
        faits_changes: dict | None = None
        ferme = actuel["status"] in STATUTS_AVOCAT

        if maj.facts is not None:
            demandes = maj.facts.model_dump(mode="json", exclude_unset=True)
            avant = actuel["data"]
            try:
                apres = valider({**avant, **demandes})
            except ValueError as erreur:
                raise HTTPException(status_code=422, detail=str(erreur)) from erreur
            modifies = [k for k in FAITS if apres.get(k) != avant.get(k)]
            if modifies:
                # Seuls les champs changés : fusionnés dans la transaction, sous verrou.
                faits_changes = {k: apres.get(k) for k in modifies}
                journal += [
                    f"{FAITS[k]}: {_affiche(avant.get(k))} → {_affiche(apres.get(k))}" for k in modifies
                ]
                actuel = {**actuel, "data": apres}
                # La vérification de conflit portait sur l'ancienne partie adverse (ou l'ancien nom).
                if {"other_party", "caller_name"} & set(modifies) and actuel.get("conflict_check") == "clear":
                    if actuel["status"] == "retained" and qui.role != "attorney":
                        raise HTTPException(
                            status_code=403,
                            detail="Only an attorney can change the parties of a retained case",
                        )
                    changements["conflict_check"] = "pending"
                    journal.append("Conflict check reset to pending: the parties changed")
                    actuel = {**actuel, "conflict_check": "pending"}

        if maj.conflict_check is not None and maj.conflict_check != (actuel.get("conflict_check") or "pending"):
            if ferme and qui.role != "attorney":
                raise HTTPException(
                    status_code=403,
                    detail="Only an attorney can change the conflict check of a retained or declined case",
                )
            restera_retenu = (maj.status or actuel["status"]) == "retained"
            if restera_retenu and maj.conflict_check != "clear":
                raise HTTPException(
                    status_code=409,
                    detail="This case is retained. An attorney must review the conflict and change the stage first.",
                )
            changements["conflict_check"] = maj.conflict_check
            journal.append(f"Conflict check: {LIBELLES_CONFLIT[maj.conflict_check]}")

        if maj.status is not None and maj.status != actuel["status"]:
            if qui.role != "attorney" and (maj.status in STATUTS_AVOCAT or actuel["status"] in STATUTS_AVOCAT):
                raise HTTPException(
                    status_code=403,
                    detail="Only an attorney can retain, decline or reopen a case",
                )
            conflit = changements.get("conflict_check") or actuel.get("conflict_check") or "pending"
            if maj.status == "retained" and conflit != "clear":
                raise HTTPException(
                    status_code=422, detail="Clear the conflict check before retaining the case"
                )
            if maj.status == "declined" and not (maj.reason or "").strip():
                raise HTTPException(status_code=422, detail="A reason is required to decline a case")
            changements["status"] = maj.status
            ligne = f"Status: {LIBELLES[actuel['status']]} → {LIBELLES[maj.status]}"
            if maj.status == "declined":
                ligne += f" (reason: {maj.reason.strip()})"
            journal.append(ligne)

        if maj.letter_sent is not None:
            if ferme and qui.role != "attorney":
                raise HTTPException(
                    status_code=403, detail="Only an attorney can record the non-engagement letter"
                )
            if maj.letter_sent and not actuel.get("letter_sent_at"):
                changements["letter_sent_at"] = datetime.now(NEW_YORK)
                journal.append("Non-engagement letter sent")
            elif not maj.letter_sent and actuel.get("letter_sent_at"):
                changements["letter_sent_at"] = None
                journal.append("Non-engagement letter marked as not sent")

        if maj.assignee is not None:
            nouvel_avocat = maj.assignee.strip() or None
            if nouvel_avocat != actuel["assignee"]:
                if ferme and qui.role != "attorney":
                    raise HTTPException(
                        status_code=403,
                        detail="Only an attorney can reassign a retained or declined case",
                    )
                changements["assignee"] = nouvel_avocat
                journal.append(f"Assigned to {nouvel_avocat}" if nouvel_avocat else "Unassigned")

        # Refuser un dossier annule son rendez-vous : il restait au calendrier.
        rdv_annule = None
        if changements.get("status") == "declined":
            rdv_annule = stockage.rendez_vous_de(proprio(actuel))
            if rdv_annule is not None:
                journal.append(f"Consultation of {a_voix_haute(rdv_annule)} cancelled (case declined)")

        if changements or journal:
            appliquer(actuel, changements, journal, qui, faits_changes)
        if rdv_annule is not None:
            stockage.annuler(proprio(actuel))
        return detail(case_id)

    @routeur.delete("/cases/{case_id}", status_code=204)
    def supprimer_dossier(case_id: str, qui: Qui) -> Response:
        """Effacement à la demande (droit à l'effacement, appel par erreur) : le dossier, son
        journal, son rendez-vous, le résumé et la transcription de l'appel. Avocat seulement."""
        if qui.role != "attorney":
            raise HTTPException(status_code=403, detail="Only an attorney can delete a case")
        ligne = ligne_du_dossier(case_id)
        # Le rendez-vous du dossier part avec lui (il appartient au dossier, pas au numéro : celui
        # d'un autre dossier au même numéro reste). Les appels effacés : celui du dossier, et ceux
        # du même numéro qui n'ont mené à aucun dossier (messages laissés par la même personne).
        telephone_du_dossier = cle_tel(ligne["data"].get("phone", ""))
        appels_avec_dossier = {d.get("call_id") for _, d in stockage.dossiers() if d.get("call_id")}
        a_effacer = {ligne["data"].get("call_id")} | {
            r["call_id"]
            for r in stockage.resumes(transcriptions=False)
            if r.get("call_id")
            and r.get("call_id") not in appels_avec_dossier
            and telephone_du_dossier
            and cle_tel(r.get("caller_number") or "") == telephone_du_dossier
        }
        stockage.supprimer_dossier(case_id)
        for call_id in a_effacer - {None}:
            stockage.supprimer_resume(call_id)
        logger.info("Dossier %s efface par %s", case_id, qui.nom)
        return Response(status_code=204)

    @routeur.post("/cases/{case_id}/notes", status_code=201)
    def noter(case_id: str, note: Note, qui: Qui) -> dict:
        ligne_du_dossier(case_id)
        return stockage.ajouter_note(case_id, "note", qui.nom, qui.role, note.body.strip())

    @routeur.post("/cases/{case_id}/consultation")
    def reserver_pour_le_dossier(case_id: str, demande: DemandeRendezVous, qui: Qui) -> dict:
        ligne = ligne_du_dossier(case_id)
        dossier = ligne["data"]
        if ligne["status"] == "declined":
            raise HTTPException(
                status_code=409, detail="This case was declined. An attorney must reopen it before booking."
            )
        try:
            resultat = reserver(
                dossier["caller_name"], dossier["phone"], demande.preferred_date, demande.preferred_hour,
                case_id=case_id,
            )
        except ValueError as erreur:
            raise HTTPException(status_code=409, detail=str(erreur)) from erreur
        if resultat.get("status") != "unchanged":
            quand = resultat["slot_spoken"]
            texte = (
                f"Consultation moved to {quand} (was {resultat['previous_slot_spoken']})"
                if resultat.get("previous_slot_spoken")
                else f"Consultation booked for {quand}"
            )
            changements = {"status": "consult_booked"} if ligne["status"] in ("new", "contacted") else {}
            evenement = [(qui.nom, qui.role, texte)]
            # L'étape lue avant la réservation : si un avocat l'a changée entre-temps (refus),
            # on n'écrase pas sa décision ; la réservation est seulement inscrite au journal.
            if not stockage.modifier_suivi(case_id, changements, evenement, statut_attendu=ligne["status"]):
                stockage.modifier_suivi(case_id, {}, evenement)
        return {"booking": resultat, "case": detail(case_id)}

    @routeur.delete("/cases/{case_id}/consultation")
    def annuler_rendez_vous(case_id: str, qui: Qui) -> dict:
        ligne = ligne_du_dossier(case_id)
        ancien = stockage.annuler(proprio(ligne))
        if ancien is None:
            raise HTTPException(status_code=404, detail="No consultation for this case")
        changements = {"status": "contacted"} if ligne["status"] == "consult_booked" else {}
        evenement = [(qui.nom, qui.role, f"Consultation of {a_voix_haute(ancien)} cancelled")]
        if not stockage.modifier_suivi(case_id, changements, evenement, statut_attendu=ligne["status"]):
            stockage.modifier_suivi(case_id, {}, evenement)
        return detail(case_id)

    @routeur.get("/consultations")
    def lister_rendez_vous() -> list[dict]:
        return [
            {
                "slot": r["slot"],
                "caller_name": r["caller_name"],
                "booked_at": r["booked_at"],
                "case_id": r.get("case_id"),
            }
            for r in stockage.rendez_vous_detailles()
        ]

    @routeur.get("/calls")
    def lister_appels(limit: Annotated[int, Query(ge=1, le=2000)] = 500) -> list[dict]:
        par_appel = {
            l["data"]["call_id"]: l["case_id"]
            for l in stockage.dossiers_suivis()
            if l["data"].get("call_id")
        }
        return [
            {**r, "case_id": par_appel.get(r.get("call_id"))}
            for r in stockage.resumes(transcriptions=False, limite=limit)
        ]

    @routeur.get("/calls/{call_id}")
    def lire_appel(call_id: str, qui: Qui) -> dict:
        resume = stockage.resume(call_id)
        if resume is None:
            raise HTTPException(status_code=404, detail="Unknown call")
        logger.info("Appel %s lu par %s (%s)", call_id, qui.nom, qui.role)
        return {**resume, "case_id": stockage.dossier_par_appel(call_id)}

    @routeur.get("/overview")
    def vue_d_ensemble() -> dict:
        lignes = stockage.dossiers_suivis()
        maintenant = datetime.now().astimezone()
        par_statut = {s: 0 for s in LIBELLES}
        for l in lignes:
            par_statut[l["status"]] = par_statut.get(l["status"], 0) + 1
        ouverts = [l for l in lignes if l["status"] in ("new", "contacted")]
        return {
            "total_cases": len(lignes),
            "by_status": par_statut,
            "urgent_open": sum(1 for l in ouverts if est_urgent(l["data"])),
            "unassigned_open": sum(1 for l in ouverts if not l["assignee"]),
            "upcoming_consultations": sum(
                1 for r in stockage.rendez_vous_detailles() if r["slot"] >= maintenant
            ),
            "cases_by_day": _par_jour(lignes),
        }

    return routeur


def _par_jour(lignes: list[dict]) -> dict[str, int]:
    """Dossiers créés par jour, dans le fuseau du cabinet."""
    compte: dict[str, int] = {}
    for l in lignes:
        jour = l["created_at"].astimezone(NEW_YORK).date().isoformat()
        compte[jour] = compte.get(jour, 0) + 1
    return dict(sorted(compte.items()))
