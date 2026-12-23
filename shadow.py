"""Suivi virtuel des signaux (aucun argent engagé).

Pour CHAQUE signal détecté (tradé ou non : heure écartée, filtré, limite de
positions…), on note le prix à la clôture de la bougie du signal, puis le prix
1, 2, 3 et 5 minutes plus tard. On sait ainsi quelle durée de trade aurait
gagné, par régime (range / tendance) et selon que le signal était filtré ou non.

C'est une ESTIMATION : l'entrée réelle se fait quelques secondes après la
clôture, au prix du moment. Mais l'estimation est la même pour toutes les
durées, donc la comparaison entre durées est juste.

Les signaux résolus sont écrits dans signals.csv.
"""
import csv
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Dict, List, Optional

HORIZONS = (1, 2, 3, 5)          # minutes
FIELDS = ["date", "heure", "actif", "sens", "regime", "fond", "score", "adx", "statut", "prix"] + \
         [f"r{h}" for h in HORIZONS]


def _res(entry: float, exit_: float, direction: str) -> str:
    if exit_ == entry:
        return "draw"
    up = exit_ > entry
    return "win" if up == (direction == "call") else "loss"


class Shadow:
    def __init__(self, cfg, path: str = "signals.csv"):
        self.cfg = cfg
        self.path = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
        self.pending: List[Dict] = []
        self.rows: List[Dict] = []
        if os.path.exists(self.path):
            with open(self.path, newline="", encoding="utf-8") as f:
                self.rows = list(csv.DictReader(f))

    def add(self, asset: str, an: Dict, candle_time: int, price: float, statut: str) -> None:
        """Enregistre un signal. candle_time = début de la bougie du signal (déjà clôturée)."""
        if not an.get("raw_direction"):
            return
        if any(p["actif"] == asset and p["t"] == candle_time for p in self.pending):
            return
        now = datetime.now()
        self.pending.append({
            "t": candle_time, "created": time.time(),
            "date": now.strftime("%Y-%m-%d"), "heure": now.strftime("%H:%M:%S"),
            "actif": asset, "sens": an["raw_direction"], "regime": an.get("regime", ""),
            "fond": an.get("htf") or "", "score": an.get("score", ""),
            "adx": f"{an['adx']:.0f}" if an.get("adx") is not None else "",
            "statut": statut, "prix": price,
        })

    def set_statut(self, asset: str, candle_time: int, statut: str) -> None:
        for p in self.pending:
            if p["actif"] == asset and p["t"] == candle_time:
                p["statut"] = statut

    def resolve(self, cache: Dict[str, Dict[int, dict]], tf: int = 60) -> None:
        """Complète les signaux dont les bougies futures sont arrivées ; écrit les terminés."""
        done = []
        for p in self.pending:
            c = cache.get(p["actif"]) or {}
            for h in HORIZONS:
                k = f"r{h}"
                if k in p:
                    continue
                candle = c.get(p["t"] + h * tf)
                if candle is not None:
                    p[k] = _res(p["prix"], float(candle["close"]), p["sens"])
            complete = all(f"r{h}" in p for h in HORIZONS)
            expired = time.time() - p["created"] > (max(HORIZONS) + 6) * tf
            if complete or expired:
                done.append(p)
        if not done:
            return
        self.pending = [p for p in self.pending if p not in done]
        new = not os.path.exists(self.path)
        with open(self.path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore", restval="")
            if new:
                w.writeheader()
            for p in done:
                row = {k: p.get(k, "") for k in FIELDS}
                w.writerow(row)
                self.rows.append({k: str(v) for k, v in row.items()})

    # ---------- statistiques ----------
    def stats(self, days: int = 7, group: str = "regime",
              only: Optional[str] = None) -> Dict[str, Dict[int, tuple]]:
        """{groupe: {horizon: (gagnés, décidés)}} sur les `days` derniers jours.
        only='passe' : signaux qui ont passé les filtres ; 'filtre' : signaux filtrés."""
        since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        out: Dict[str, Dict[int, list]] = defaultdict(lambda: {h: [0, 0] for h in HORIZONS})
        for r in self.rows:
            if r.get("date", "") < since:
                continue
            filtered = r.get("statut", "").startswith("filtré")
            if only == "passe" and filtered or only == "filtre" and not filtered:
                continue
            g = r.get(group) or "?"
            for h in HORIZONS:
                v = r.get(f"r{h}")
                if v in ("win", "loss"):
                    out[g][h][1] += 1
                    out[g][h][0] += v == "win"
        return {g: {h: tuple(v) for h, v in d.items()} for g, d in out.items()}

    def best_expiry(self, regime: str, min_n: int = 100, days: int = 7) -> Optional[int]:
        """Durée (minutes) qui gagne le plus pour un régime, si l'échantillon est
        suffisant et au-dessus du seuil de rentabilité. None sinon."""
        d = self.stats(days, "regime", only="passe").get(regime)
        if not d:
            return None
        be = 100 / (1 + self.cfg.min_payout / 100)
        best = None
        for h, (w, n) in d.items():
            if n >= min_n and 100 * w / n > be and (best is None or w / n > best[1]):
                best = (h, w / n)
        return best[0] if best else None

    def table(self, days: int = 7) -> List[Dict]:
        """Lignes prêtes à afficher : signaux retenus par régime, puis signaux filtrés."""
        out = []
        passe = self.stats(days, "regime", only="passe")
        for reg, label in (("range", "Range (retournement)"), ("tendance", "Tendance (suivi)")):
            if reg in passe:
                out.append({"label": label, "cells": passe[reg]})
        filt = self.stats(days, "regime", only="filtre")
        allf = {h: (sum(d[h][0] for d in filt.values()), sum(d[h][1] for d in filt.values()))
                for h in HORIZONS}
        if any(n for _, n in allf.values()):
            out.append({"label": "Signaux filtrés", "cells": allf})
        return out

    def count(self, days: int = 7) -> int:
        since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        return sum(1 for r in self.rows if r.get("date", "") >= since)
