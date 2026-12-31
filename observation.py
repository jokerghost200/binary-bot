"""Mode observation : le bot suit ses signaux avec les vrais prix, sans passer d'ordre.

Une stratégie n'a le droit de trader (à une durée donnée) que si ses signaux passés, mesurés depuis
l'instant où l'ordre serait parti, le justifient :
  • au moins OBS_SIGNAUX résultats (300 par défaut) ;
  • une réussite NETTEMENT au-dessus du seuil de rentabilité : MARGE écarts-types. Le bilan est relu à
    chaque signal, et pour beaucoup de stratégies : une marge plus faible finirait par être franchie
    par simple chance ;
  • au-dessus du seuil dans la première ET dans la deuxième moitié des signaux.
Le bilan continue après l'accord : si la réussite retombe, le bot arrête de trader et observe à nouveau.
Franchir ces conditions ne garantit pas les gains futurs.
"""
from math import sqrt
from typing import Dict, List

import cerveau

MARGE = 3.0
DELAI_ORDRE = 1.0       # secondes entre la décision et l'ouverture du trade chez le courtier


def bilan(rows: List[dict], strategie: str, duree: int, payout: float, mini: int) -> Dict:
    """Résultats d'une stratégie à une durée : gagnés, nombre, réussite exigée, et accord ou non."""
    col = cerveau.COLS[duree][0]            # mesuré depuis l'entrée, jamais depuis la clôture
    v = [r[col] == "win" for r in rows
         if r.get("strategie") == strategie and r.get(col) in ("win", "loss")]
    n, w, be = len(v), sum(v), cerveau.breakeven(payout)
    exige = be + MARGE * sqrt(be * (1 - be) / max(n, mini, 1))
    mid = n // 2
    ok = (n >= max(mini, 2) and w / n >= exige
          and sum(v[:mid]) / mid > be and sum(v[mid:]) / (n - mid) > be)
    return {"w": w, "n": n, "seuil": be, "exige": exige, "ok": ok}
