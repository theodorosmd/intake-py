"""Jours d'ouverture du cabinet : du lundi au vendredi, sauf les jours fériés fédéraux.

La base de connaissances l'annonce (« closed on federal holidays ») ; avant, le 25 décembre
à 10 h se réservait sans difficulté.
"""

from datetime import date, timedelta


def _nieme(annee: int, mois: int, jour_semaine: int, n: int) -> date:
    """Le n-ième jour_semaine (0 = lundi) du mois ; n = -1 pour le dernier."""
    if n > 0:
        premier = date(annee, mois, 1)
        return premier + timedelta(days=(jour_semaine - premier.weekday()) % 7 + 7 * (n - 1))
    dernier = date(annee + (mois == 12), mois % 12 + 1, 1) - timedelta(days=1)
    return dernier - timedelta(days=(dernier.weekday() - jour_semaine) % 7)


def _observe(jour: date) -> date:
    """Un férié tombant un samedi est chômé le vendredi, un dimanche le lundi."""
    if jour.weekday() == 5:
        return jour - timedelta(days=1)
    if jour.weekday() == 6:
        return jour + timedelta(days=1)
    return jour


def feries(annee: int) -> set[date]:
    fixes = [(1, 1), (6, 19), (7, 4), (11, 11), (12, 25)]
    jours = {_observe(date(annee, m, j)) for m, j in fixes}
    jours |= {
        _nieme(annee, 1, 0, 3),   # Martin Luther King Jr. Day
        _nieme(annee, 2, 0, 3),   # Washington's Birthday
        _nieme(annee, 5, 0, -1),  # Memorial Day
        _nieme(annee, 9, 0, 1),   # Labor Day
        _nieme(annee, 10, 0, 2),  # Columbus Day
        _nieme(annee, 11, 3, 4),  # Thanksgiving
    }
    # Le 1er janvier de l'année suivante peut être chômé le 31 décembre.
    jours.add(_observe(date(annee + 1, 1, 1)))
    return {j for j in jours if j.year == annee}


def ouvre(jour: date) -> bool:
    return jour.weekday() < 5 and jour not in feries(jour.year)
