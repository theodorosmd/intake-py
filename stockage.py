"""Où vivent les dossiers, les rendez-vous et les résumés d'appels.

Deux implémentations du même contrat :
- `Memoire` : des dictionnaires, pour les tests et le rejeu (rien ne survit au processus) ;
- `Postgres` : une vraie base, utilisée dès que DATABASE_URL est défini (en production).

Le module expose une instance partagée, `STOCKAGE`, choisie au démarrage. La gateway, la fin
d'appel et le serveur MCP passent tous par elle.
"""

import itertools
import json
import math
import os
import threading
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

SCHEMA = Path(__file__).with_name("schema.sql")


# Colonnes du suivi d'un dossier modifiables par le tableau de bord (liste fixe : les noms
# de colonnes des requêtes en viennent, jamais de la requête HTTP).
COLONNES_SUIVI = ("status", "assignee", "conflict_check", "letter_sent_at")
SUIVI_VIDE = {
    "status": "new", "assignee": None, "conflict_check": "pending",
    "letter_sent_at": None, "updated_at": None,
}


class CreneauPris(Exception):
    """Le créneau a été pris entre le calcul et l'écriture (deux réservations simultanées)."""


class Stockage(Protocol):
    def preparer(self) -> None: ...
    def fermer(self) -> None: ...
    def vider(self) -> None: ...
    def enregistrer_dossier(self, case_id: str, dossier: dict) -> None: ...
    def dossiers(self) -> list[tuple[str, dict]]: ...
    def dossier(self, case_id: str) -> dict | None: ...
    def dossier_par_appel(self, call_id: str) -> str | None: ...
    def supprimer_dossier(self, case_id: str) -> bool: ...
    def creneaux_pris(self) -> set[datetime]: ...
    def reserver(self, cle_tel: str, nom: str, creneau: datetime) -> datetime | None: ...
    def rendez_vous(self) -> list[tuple[datetime, str]]: ...
    def rendez_vous_de(self, cle_tel: str) -> datetime | None: ...
    def enregistrer_resume(self, call_id: str, resume: dict) -> None: ...
    def resumes(self, transcriptions: bool = True) -> list[dict]: ...
    def resume(self, call_id: str) -> dict | None: ...
    def supprimer_resume(self, call_id: str) -> None: ...
    def purger_transcriptions(self, avant: datetime) -> int: ...
    # Suivi par le cabinet (tableau de bord du personnel, voir staff_api.py).
    def dossiers_suivis(self, limite: int | None = None) -> list[dict]: ...
    def dossier_suivi(self, case_id: str) -> dict | None: ...
    def mettre_a_jour_suivi(self, case_id: str, changements: dict) -> None: ...
    def modifier_suivi(
        self, case_id: str, changements: dict, evenements: list[tuple[str, str, str]],
        statut_attendu: str | None = None,
    ) -> bool: ...
    def ajouter_note(self, case_id: str, kind: str, auteur: str, role: str, texte: str) -> dict: ...
    def notes(self, case_id: str) -> list[dict]: ...
    def rendez_vous_detailles(self) -> list[dict]: ...
    def annuler(self, cle_tel: str) -> datetime | None: ...
    # Base de connaissances (RAG). `vider` n'y touche pas : ce n'est pas une donnée d'appel.
    def empreintes_connaissances(self) -> dict[str, str]: ...
    def enregistrer_connaissances(self, morceaux_vecteurs: list) -> None: ...
    def supprimer_connaissances(self, ids: Iterable[str]) -> None: ...
    def chercher_connaissances(self, vecteur: list[float], nb: int) -> list[dict]: ...


class Memoire:
    """Tout en mémoire. `reserver` renvoie l'ancien créneau de ce numéro, s'il y en avait un."""

    def __init__(self) -> None:
        self._dossiers: dict[str, dict] = {}
        self._reservations: dict[datetime, str] = {}
        self._par_tel: dict[str, datetime] = {}
        self._resumes: dict[str, dict] = {}
        self._connaissances: dict[str, tuple] = {}  # id -> (morceau, vecteur)
        self._crees: dict[str, datetime] = {}
        self._suivis: dict[str, dict] = {}
        self._notes: list[dict] = []
        self._reserve_le: dict[datetime, tuple[str, datetime]] = {}  # créneau -> (clé tél., date)
        self._resume_le: dict[str, datetime] = {}
        self._numeros_notes = itertools.count(1)
        # Les routes synchrones de FastAPI tournent dans un pool de threads : sans verrou, deux
        # réservations simultanées pouvaient prendre le même créneau.
        self._verrou = threading.RLock()

    def preparer(self) -> None:
        pass

    def fermer(self) -> None:
        pass

    def vider(self) -> None:
        for table in (
            self._dossiers, self._reservations, self._par_tel, self._resumes,
            self._crees, self._suivis, self._reserve_le, self._resume_le,
        ):
            table.clear()
        self._notes.clear()

    def enregistrer_dossier(self, case_id: str, dossier: dict) -> None:
        with self._verrou:
            self._dossiers[case_id] = dossier
            self._crees.setdefault(case_id, datetime.now(UTC))

    def dossier_par_appel(self, call_id: str) -> str | None:
        return next((i for i, d in self._dossiers.items() if d.get("call_id") == call_id), None)

    def supprimer_dossier(self, case_id: str) -> bool:
        with self._verrou:
            if self._dossiers.pop(case_id, None) is None:
                return False
            self._crees.pop(case_id, None)
            self._suivis.pop(case_id, None)
            self._notes[:] = [n for n in self._notes if n["case_id"] != case_id]
            return True

    def dossiers(self) -> list[tuple[str, dict]]:
        return list(reversed(self._dossiers.items()))  # le plus récent d'abord

    def dossier(self, case_id: str) -> dict | None:
        return self._dossiers.get(case_id)

    def creneaux_pris(self) -> set[datetime]:
        return set(self._reservations)

    def reserver(self, cle_tel: str, nom: str, creneau: datetime) -> datetime | None:
        with self._verrou:
            # Comme en base : le même numéro peut reprendre son propre créneau.
            if creneau in self._reservations and self._par_tel.get(cle_tel) != creneau:
                raise CreneauPris(creneau.isoformat())
            ancien = self._par_tel.pop(cle_tel, None)
            if ancien is not None:
                self._reservations.pop(ancien, None)
                self._reserve_le.pop(ancien, None)
            self._reservations[creneau] = nom
            self._par_tel[cle_tel] = creneau
            self._reserve_le[creneau] = (cle_tel, datetime.now(UTC))
            return ancien

    def rendez_vous(self) -> list[tuple[datetime, str]]:
        return sorted(self._reservations.items())

    def rendez_vous_de(self, cle_tel: str) -> datetime | None:
        return self._par_tel.get(cle_tel)

    def enregistrer_resume(self, call_id: str, resume: dict) -> None:
        with self._verrou:
            self._resumes.pop(call_id, None)  # le plus récent en tête, comme en base
            self._resumes[call_id] = resume
            self._resume_le[call_id] = datetime.now(UTC)

    def resumes(self, transcriptions: bool = True) -> list[dict]:
        tous = list(reversed(self._resumes.values()))
        if transcriptions:
            return tous
        return [{k: v for k, v in r.items() if k != "transcript"} for r in tous]

    def resume(self, call_id: str) -> dict | None:
        return self._resumes.get(call_id)

    def supprimer_resume(self, call_id: str) -> None:
        self._resumes.pop(call_id, None)
        self._resume_le.pop(call_id, None)

    def purger_transcriptions(self, avant: datetime) -> int:
        nb = 0
        for call_id, recu in self._resume_le.items():
            if recu < avant and "transcript" in self._resumes.get(call_id, {}):
                self._resumes[call_id].pop("transcript")
                nb += 1
        return nb

    def dossiers_suivis(self, limite: int | None = None) -> list[dict]:
        lignes = [self._ligne(case_id, dossier) for case_id, dossier in self.dossiers()]
        return lignes[:limite] if limite else lignes

    def _ligne(self, case_id: str, dossier: dict) -> dict:
        return {
            "case_id": case_id,
            "data": dossier,
            "created_at": self._crees[case_id],
            **self._suivis.get(case_id, dict(SUIVI_VIDE)),
        }

    def dossier_suivi(self, case_id: str) -> dict | None:
        dossier = self._dossiers.get(case_id)
        return self._ligne(case_id, dossier) if dossier is not None else None

    def mettre_a_jour_suivi(self, case_id: str, changements: dict) -> None:
        self.modifier_suivi(case_id, changements, [])

    def modifier_suivi(
        self, case_id: str, changements: dict, evenements: list[tuple[str, str, str]],
        statut_attendu: str | None = None,
    ) -> bool:
        with self._verrou:
            suivi = self._suivis.get(case_id, dict(SUIVI_VIDE))
            if statut_attendu is not None and suivi["status"] != statut_attendu:
                return False
            if changements:
                suivi = {**suivi, **changements, "updated_at": datetime.now(UTC)}
                self._suivis[case_id] = suivi
            for auteur, role, texte in evenements:
                self.ajouter_note(case_id, "event", auteur, role, texte)
            return True

    def ajouter_note(self, case_id: str, kind: str, auteur: str, role: str, texte: str) -> dict:
        with self._verrou:
            note = {
                "note_id": next(self._numeros_notes),
                "case_id": case_id,
                "kind": kind,
                "author": auteur,
                "role": role,
                "body": texte,
                "created_at": datetime.now(UTC),
            }
            self._notes.append(note)
            return note

    def notes(self, case_id: str) -> list[dict]:
        return [n for n in self._notes if n["case_id"] == case_id]

    def rendez_vous_detailles(self) -> list[dict]:
        return [
            {
                "slot": creneau,
                "caller_name": nom,
                "phone_key": self._reserve_le[creneau][0],
                "booked_at": self._reserve_le[creneau][1],
            }
            for creneau, nom in self.rendez_vous()
        ]

    def annuler(self, cle_tel: str) -> datetime | None:
        with self._verrou:
            creneau = self._par_tel.pop(cle_tel, None)
            if creneau is not None:
                self._reservations.pop(creneau, None)
                self._reserve_le.pop(creneau, None)
            return creneau

    def empreintes_connaissances(self) -> dict[str, str]:
        return {i: m.empreinte for i, (m, _) in self._connaissances.items()}

    def enregistrer_connaissances(self, morceaux_vecteurs: list) -> None:
        for morceau, vecteur in morceaux_vecteurs:
            self._connaissances[morceau.id] = (morceau, vecteur)

    def supprimer_connaissances(self, ids: Iterable[str]) -> None:
        for i in ids:
            self._connaissances.pop(i, None)

    def chercher_connaissances(self, vecteur: list[float], nb: int) -> list[dict]:
        scores = [
            {"id": m.id, "title": m.titre, "text": m.texte, "score": _cosinus(vecteur, v)}
            for m, v in self._connaissances.values()
        ]
        return sorted(scores, key=lambda r: r["score"], reverse=True)[:nb]


def _cosinus(a: list[float], b: list[float]) -> float:
    norme = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b, strict=True)) / norme if norme else 0.0


def _litteral_vecteur(vecteur: list[float]) -> str:
    """Le format texte de pgvector, '[0.1,0.2,…]' : pas besoin d'un adaptateur Python."""
    return "[" + ",".join(f"{x:.7g}" for x in vecteur) + "]"


class Postgres:
    """Une base Postgres. Le créneau est la clé primaire des rendez-vous : c'est la base, et
    non le code, qui empêche deux réservations au même moment, même avec plusieurs copies
    de la gateway. Les dates reviennent dans le fuseau du cabinet."""

    def __init__(self, url: str, fuseau: str = "America/New_York") -> None:
        self._url = url
        self._fuseau = fuseau
        self._pool = self._nouveau_pool()

    def _nouveau_pool(self):
        from psycopg_pool import ConnectionPool

        def configurer(connexion) -> None:
            connexion.execute(f"SET TIME ZONE '{self._fuseau}'")
            connexion.commit()

        return ConnectionPool(self._url, min_size=1, max_size=5, open=False, configure=configurer)

    def _connexion(self):
        if self._pool.closed:  # un pool fermé ne se rouvre pas : on en crée un neuf
            self._pool = self._nouveau_pool()
            self._pool.open(wait=True, timeout=30)
        return self._pool.connection()

    def preparer(self) -> None:
        with self._connexion() as connexion:
            connexion.execute(SCHEMA.read_text())

    def fermer(self) -> None:
        self._pool.close()

    def vider(self) -> None:
        with self._connexion() as connexion:
            connexion.execute(
                "TRUNCATE intake_cases, case_followup, case_notes, consultations, call_summaries"
            )

    def enregistrer_dossier(self, case_id: str, dossier: dict) -> None:
        with self._connexion() as connexion:
            connexion.execute(
                """INSERT INTO intake_cases (case_id, data) VALUES (%s, %s)
                   ON CONFLICT (case_id) DO UPDATE SET data = EXCLUDED.data""",
                (case_id, json.dumps(dossier)),
            )

    def dossier_par_appel(self, call_id: str) -> str | None:
        with self._connexion() as connexion:
            ligne = connexion.execute(
                "SELECT case_id FROM intake_cases WHERE data->>'call_id' = %s ORDER BY created_at LIMIT 1",
                (call_id,),
            ).fetchone()
        return ligne[0] if ligne else None

    def supprimer_dossier(self, case_id: str) -> bool:
        # Le suivi et le journal partent avec (ON DELETE CASCADE).
        with self._connexion() as connexion:
            return connexion.execute(
                "DELETE FROM intake_cases WHERE case_id = %s", (case_id,)
            ).rowcount > 0

    def dossiers(self) -> list[tuple[str, dict]]:
        with self._connexion() as connexion:
            lignes = connexion.execute(
                "SELECT case_id, data FROM intake_cases ORDER BY created_at DESC, case_id"
            ).fetchall()
        return [(case_id, data) for case_id, data in lignes]

    def dossier(self, case_id: str) -> dict | None:
        with self._connexion() as connexion:
            ligne = connexion.execute(
                "SELECT data FROM intake_cases WHERE case_id = %s", (case_id,)
            ).fetchone()
        return ligne[0] if ligne else None

    def creneaux_pris(self) -> set[datetime]:
        with self._connexion() as connexion:
            return {slot for (slot,) in connexion.execute("SELECT slot FROM consultations")}

    def reserver(self, cle_tel: str, nom: str, creneau: datetime) -> datetime | None:
        import psycopg

        with self._connexion() as connexion:
            try:
                with connexion.transaction():
                    ancien = connexion.execute(
                        "DELETE FROM consultations WHERE phone_key = %s RETURNING slot", (cle_tel,)
                    ).fetchone()
                    connexion.execute(
                        "INSERT INTO consultations (slot, caller_name, phone_key) VALUES (%s, %s, %s)",
                        (creneau, nom, cle_tel),
                    )
            except psycopg.errors.UniqueViolation as erreur:
                raise CreneauPris(creneau.isoformat()) from erreur
        return ancien[0] if ancien else None

    def rendez_vous(self) -> list[tuple[datetime, str]]:
        with self._connexion() as connexion:
            return [
                (slot, nom)
                for slot, nom in connexion.execute(
                    "SELECT slot, caller_name FROM consultations ORDER BY slot"
                )
            ]

    def rendez_vous_de(self, cle_tel: str) -> datetime | None:
        with self._connexion() as connexion:
            ligne = connexion.execute(
                "SELECT slot FROM consultations WHERE phone_key = %s", (cle_tel,)
            ).fetchone()
        return ligne[0] if ligne else None

    def enregistrer_resume(self, call_id: str, resume: dict) -> None:
        with self._connexion() as connexion:
            connexion.execute(
                """INSERT INTO call_summaries (call_id, data) VALUES (%s, %s)
                   ON CONFLICT (call_id) DO UPDATE SET data = EXCLUDED.data, received_at = now()""",
                (call_id, json.dumps(resume)),
            )

    def resumes(self, transcriptions: bool = True) -> list[dict]:
        # Les listes n'ont pas besoin des transcriptions : on ne les lit pas pour rien.
        colonne = "data" if transcriptions else "data - 'transcript'"
        with self._connexion() as connexion:
            return [
                data
                for (data,) in connexion.execute(
                    f"SELECT {colonne} FROM call_summaries ORDER BY received_at DESC"
                )
            ]

    def resume(self, call_id: str) -> dict | None:
        with self._connexion() as connexion:
            ligne = connexion.execute(
                "SELECT data FROM call_summaries WHERE call_id = %s", (call_id,)
            ).fetchone()
        return ligne[0] if ligne else None

    def supprimer_resume(self, call_id: str) -> None:
        with self._connexion() as connexion:
            connexion.execute("DELETE FROM call_summaries WHERE call_id = %s", (call_id,))

    def purger_transcriptions(self, avant: datetime) -> int:
        with self._connexion() as connexion:
            return connexion.execute(
                """UPDATE call_summaries SET data = data - 'transcript'
                   WHERE received_at < %s AND data ? 'transcript'""",
                (avant,),
            ).rowcount

    _SUIVI = """SELECT c.case_id, c.data, c.created_at,
                       coalesce(f.status, 'new'), f.assignee, f.updated_at,
                       coalesce(f.conflict_check, 'pending'), f.letter_sent_at
                FROM intake_cases c LEFT JOIN case_followup f USING (case_id)"""

    @staticmethod
    def _ligne(case_id, data, cree, statut, avocat, modifie, conflit, lettre) -> dict:
        return {
            "case_id": case_id, "data": data, "created_at": cree,
            "status": statut, "assignee": avocat, "updated_at": modifie,
            "conflict_check": conflit, "letter_sent_at": lettre,
        }

    def dossiers_suivis(self, limite: int | None = None) -> list[dict]:
        with self._connexion() as connexion:
            lignes = connexion.execute(
                self._SUIVI + " ORDER BY c.created_at DESC, c.case_id LIMIT %s", (limite,)
            ).fetchall()
        return [self._ligne(*ligne) for ligne in lignes]

    def dossier_suivi(self, case_id: str) -> dict | None:
        with self._connexion() as connexion:
            ligne = connexion.execute(self._SUIVI + " WHERE c.case_id = %s", (case_id,)).fetchone()
        return self._ligne(*ligne) if ligne else None

    def mettre_a_jour_suivi(self, case_id: str, changements: dict) -> None:
        self.modifier_suivi(case_id, changements, [])

    def modifier_suivi(
        self, case_id: str, changements: dict, evenements: list[tuple[str, str, str]],
        statut_attendu: str | None = None,
    ) -> bool:
        """Change l'étape ou l'avocat et écrit le journal dans une seule transaction.

        Avec `statut_attendu`, rien ne change si quelqu'un a modifié l'étape entre-temps
        (deux personnes sur le même dossier) : la fonction renvoie False.
        """
        colonnes = [c for c in COLONNES_SUIVI if c in changements]
        valeurs = [changements[c] for c in colonnes]
        with self._connexion() as connexion, connexion.transaction():
            # Verrou sur la ligne de suivi (créée au besoin) : les écritures concurrentes attendent.
            connexion.execute(
                "INSERT INTO case_followup (case_id) VALUES (%s) ON CONFLICT DO NOTHING", (case_id,)
            )
            (statut,) = connexion.execute(
                "SELECT status FROM case_followup WHERE case_id = %s FOR UPDATE", (case_id,)
            ).fetchone()
            if statut_attendu is not None and statut != statut_attendu:
                return False
            if colonnes:
                # Noms de colonnes tirés d'une liste fixe, jamais de la requête : pas d'injection.
                affectations = ", ".join(f"{c} = %s" for c in colonnes)
                connexion.execute(
                    f"UPDATE case_followup SET {affectations}, updated_at = clock_timestamp() "
                    "WHERE case_id = %s",
                    (*valeurs, case_id),
                )
            for auteur, role, texte in evenements:
                connexion.execute(
                    """INSERT INTO case_notes (case_id, kind, author, role, body)
                       VALUES (%s, 'event', %s, %s, %s)""",
                    (case_id, auteur, role, texte),
                )
        return True

    def ajouter_note(self, case_id: str, kind: str, auteur: str, role: str, texte: str) -> dict:
        with self._connexion() as connexion:
            note_id, cree = connexion.execute(
                """INSERT INTO case_notes (case_id, kind, author, role, body)
                   VALUES (%s, %s, %s, %s, %s) RETURNING note_id, created_at""",
                (case_id, kind, auteur, role, texte),
            ).fetchone()
        return {
            "note_id": note_id, "case_id": case_id, "kind": kind, "author": auteur,
            "role": role, "body": texte, "created_at": cree,
        }

    def notes(self, case_id: str) -> list[dict]:
        with self._connexion() as connexion:
            lignes = connexion.execute(
                """SELECT note_id, kind, author, role, body, created_at FROM case_notes
                   WHERE case_id = %s ORDER BY created_at, note_id""",
                (case_id,),
            ).fetchall()
        return [
            {
                "note_id": i, "case_id": case_id, "kind": k, "author": a,
                "role": r, "body": b, "created_at": c,
            }
            for i, k, a, r, b, c in lignes
        ]

    def rendez_vous_detailles(self) -> list[dict]:
        with self._connexion() as connexion:
            lignes = connexion.execute(
                "SELECT slot, caller_name, phone_key, booked_at FROM consultations ORDER BY slot"
            ).fetchall()
        return [
            {"slot": s, "caller_name": n, "phone_key": k, "booked_at": b} for s, n, k, b in lignes
        ]

    def annuler(self, cle_tel: str) -> datetime | None:
        with self._connexion() as connexion:
            ligne = connexion.execute(
                "DELETE FROM consultations WHERE phone_key = %s RETURNING slot", (cle_tel,)
            ).fetchone()
        return ligne[0] if ligne else None


    def empreintes_connaissances(self) -> dict[str, str]:
        with self._connexion() as connexion:
            return dict(connexion.execute("SELECT id, content_hash FROM knowledge_chunks").fetchall())

    def enregistrer_connaissances(self, morceaux_vecteurs: list) -> None:
        with self._connexion() as connexion, connexion.transaction():
            for m, vecteur in morceaux_vecteurs:
                connexion.execute(
                    """INSERT INTO knowledge_chunks (id, source, title, content, content_hash, embedding)
                       VALUES (%s, %s, %s, %s, %s, %s::vector)
                       ON CONFLICT (id) DO UPDATE SET source = EXCLUDED.source, title = EXCLUDED.title,
                         content = EXCLUDED.content, content_hash = EXCLUDED.content_hash,
                         embedding = EXCLUDED.embedding, indexed_at = clock_timestamp()""",
                    (m.id, m.source, m.titre, m.texte, m.empreinte, _litteral_vecteur(vecteur)),
                )

    def supprimer_connaissances(self, ids: Iterable[str]) -> None:
        with self._connexion() as connexion:
            connexion.execute("DELETE FROM knowledge_chunks WHERE id = ANY(%s)", (list(ids),))

    def chercher_connaissances(self, vecteur: list[float], nb: int) -> list[dict]:
        # <=> : distance cosinus de pgvector (0 = identique) ; l'index HNSW accélère ce tri.
        with self._connexion() as connexion:
            lignes = connexion.execute(
                """SELECT id, title, content, 1 - (embedding <=> %s::vector) AS score
                   FROM knowledge_chunks ORDER BY embedding <=> %s::vector LIMIT %s""",
                (_litteral_vecteur(vecteur), _litteral_vecteur(vecteur), nb),
            ).fetchall()
        return [{"id": i, "title": t, "text": c, "score": float(sc)} for i, t, c, sc in lignes]

def ouvrir(url: str | None) -> Stockage:
    return Postgres(url) if url else Memoire()


STOCKAGE: Stockage = ouvrir(os.environ.get("DATABASE_URL"))
