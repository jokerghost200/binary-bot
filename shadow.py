"""Suivi virtuel des signaux (aucun argent engagé).

Pour CHAQUE signal détecté (tradé ou non : heure écartée, filtré, limite de
positions…), on note le prix à la clôture de la bougie du signal, puis le prix
1, 2, 3 et 5 minutes plus tard. On sait ainsi quelle durée de trade aurait
gagné, par régime (range / tendance) et selon que le signal était filtré ou non.

Durées en SECONDES (5, 15, 30, 90 s) : mesurées sur les ticks (prix seconde par
seconde), à partir du prix au moment exact où le bot a détecté le signal, donc
au plus près d'une vraie entrée.

C'est une ESTIMATION : l'entrée réelle se fait quelques secondes après la
clôture, au prix du moment. Mais l'estimation est la même pour toutes les
durées en minutes, donc la comparaison entre elles est juste.

Pour les signaux TRADÉS, on mesure aussi 1, 2, 3 et 5 minutes à partir de
l'ENTRÉE RÉELLE (instant où l'ordre est confirmé, sur les ticks) : colonnes
e1…e5 (et x5…x90 pour les secondes), avec le retard d'entrée en secondes dans « delai ».

Les signaux résolus sont écrits dans signals.csv.
"""
import csv
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import fiches
import strategy

HORIZONS = (1, 2, 3, 5)          # minutes (bougies)
SECONDS = (5, 15, 30, 90)          # secondes (ticks)
# colonnes de résultat, dans l'ordre d'affichage : (clé CSV, libellé)
COLS = [(f"s{s}", f"{s}s") for s in SECONDS] + [(f"r{h}", f"{h}min") for h in HORIZONS]
FIELDS = ["date", "heure", "actif", "sens", "regime", "fond", "score", "adx", "statut", "prix"] + \
         [k for k, _ in COLS] + ["delai", "prix_entree"] + [f"e{h}" for h in HORIZONS] + ["strategie"] + \
         [f"x{s}" for s in SECONDS]


def _res(entry: float, exit_: float, direction: str) -> str:
    if exit_ == entry:
        return "draw"
    up = exit_ > entry
    return "win" if up == (direction == "call") else "loss"


class Shadow:
    def __init__(self, cfg, path: str = "signals.csv"):
        self.cfg = cfg
        self.path = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
        self.now = time.time             # remplacé par l'heure du serveur (engine.py)
        self.pending: List[Dict] = []
        self.rows: List[Dict] = []
        if os.path.exists(self.path):
            with open(self.path, newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                self.rows = list(reader)
                header = reader.fieldnames or []
            if header != FIELDS:                 # nouvelles colonnes : on réécrit l'en-tête
                with open(self.path, "w", newline="", encoding="utf-8") as f:
                    w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore", restval="")
                    w.writeheader()
                    w.writerows(self.rows)

    def add(self, asset: str, an: Dict, candle_time: int, price: float, statut: str,
            tf: int = 60) -> None:
        """Enregistre un signal. candle_time = début de la bougie du signal (déjà clôturée)."""
        if not an.get("raw_direction"):
            return
        if any(p["actif"] == asset and p["t"] == candle_time for p in self.pending):
            return
        now = datetime.now()
        self.pending.append({
            "t": candle_time, "tf": tf, "created": time.time(), "detect": self.now(), "sec_done": False,
            "date": now.strftime("%Y-%m-%d"), "heure": now.strftime("%H:%M:%S"),
            "actif": asset, "sens": an["raw_direction"], "regime": an.get("regime", ""),
            "fond": an.get("htf") or "", "score": an.get("score", ""),
            "adx": f"{an['adx']:.0f}" if an.get("adx") is not None else "",
            "statut": statut, "prix": price, "strategie": an.get("strategie", ""),
        })

    def apply_ticks(self, asset: str, candle_time: int, ticks) -> None:
        """Résultats en secondes à partir des ticks [(horodatage, prix), …]."""
        p = next((x for x in self.pending if x["actif"] == asset and x["t"] == candle_time), None)
        if p is None:
            return
        p["sec_done"] = True
        pts = []
        for ts, price in ticks or []:
            ts = float(ts)
            pts.append((ts / 1000 if ts > 1e12 else ts, float(price)))   # ms -> s si besoin
        pts.sort()

        def at(t):                      # dernier prix connu à l'instant t
            last = None
            for ts, price in pts:
                if ts > t:
                    break
                last = price
            return last

        entry = at(p["detect"])
        if entry is None:
            return
        for s in SECONDS:
            if pts[-1][0] >= p["detect"] + s:        # sinon ticks insuffisants : on laisse vide
                p[f"s{s}"] = _res(entry, at(p["detect"] + s), p["sens"])

    def set_entry(self, asset: str, candle_time: int, delay: float, statut: str = "tradé") -> None:
        """L'ordre est passé (ou simulé, statut « observé ») : on attend ses mesures avant de clore le signal."""
        for p in self.pending:
            if p["actif"] == asset and p["t"] == candle_time:
                p["statut"] = statut
                p["delai"] = f"{delay:.1f}"
                p["entry_done"] = False

    def apply_entry_ticks(self, asset: str, candle_time: int, entry_time: float, ticks) -> None:
        """Résultats en minutes à partir de l'entrée réelle, sur les ticks."""
        p = next((x for x in self.pending if x["actif"] == asset and x["t"] == candle_time), None)
        if p is None:
            return
        p["entry_done"] = True
        pts = sorted((float(t) / 1000 if float(t) > 1e12 else float(t), float(v)) for t, v in ticks or [])
        if not pts or pts[0][0] > entry_time:
            return                      # l'instant d'entrée n'est pas couvert : on laisse vide

        def at(t):
            return [v for ts, v in pts if ts <= t][-1]

        entry = at(entry_time)
        p["prix_entree"] = entry
        for h in HORIZONS:
            if pts[-1][0] >= entry_time + h * 60:
                p[f"e{h}"] = _res(entry, at(entry_time + h * 60), p["sens"])
        for s in SECONDS:
            if pts[-1][0] >= entry_time + s:
                p[f"x{s}"] = _res(entry, at(entry_time + s), p["sens"])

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
                if k in p or p["tf"] != tf:     # durée de bougie changée depuis : pas comparable
                    continue
                candle = c.get(p["t"] + h * 60)
                if candle is not None:
                    p[k] = _res(p["prix"], float(candle["close"]), p["sens"])
            complete = all(f"r{h}" in p for h in HORIZONS) and p["sec_done"] \
                and p.get("entry_done", True)
            expired = time.time() - p["created"] > (max(HORIZONS) + 6) * 60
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
        out: Dict[str, Dict[str, list]] = defaultdict(lambda: {lbl: [0, 0] for _, lbl in COLS})
        for r in self.rows:
            if r.get("date", "") < since:
                continue
            filtered = r.get("statut", "").startswith("filtré")
            if only == "passe" and filtered or only == "filtre" and not filtered:
                continue
            g = r.get(group) or "?"
            for key, lbl in COLS:
                v = r.get(key)
                if v in ("win", "loss"):
                    out[g][lbl][1] += 1
                    out[g][lbl][0] += v == "win"
        return {g: {h: tuple(v) for h, v in d.items()} for g, d in out.items()}

    def best_expiry(self, regime: str, min_n: int = 100, days: int = 7) -> Optional[str]:
        """Durée (libellé : '15s', '3min'…) qui gagne le plus pour un régime, si
        l'échantillon est suffisant et au-dessus du seuil de rentabilité. None sinon."""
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
        for reg, label in (("range", "Range (retournement)"), ("tendance", "Tendance (suivi)"),
                           ("triple", "Triple confirmation"), ("rebond", "Niveaux : rebond"),
                           ("retrace", "Niveaux : retracement"), ("contact", "Niveaux : contact"),
                           *((k, strategy.STRATEGIES[k][0]) for k in fiches.CLES)):
            if reg in passe:
                out.append({"label": label, "cells": passe[reg]})
        filt = self.stats(days, "regime", only="filtre")
        allf = {lbl: (sum(d[lbl][0] for d in filt.values()), sum(d[lbl][1] for d in filt.values()))
                for _, lbl in COLS}
        if any(n for _, n in allf.values()):
            out.append({"label": "Signaux filtrés", "cells": allf})
        # mêmes trades, mesurés depuis la clôture puis depuis l'entrée réelle
        since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        for prefix, label in (("r", "Tradés, depuis la clôture"), ("e", "Tradés, depuis l'entrée réelle")):
            cells = {lbl: (0, 0) for _, lbl in COLS}
            for h in HORIZONS:
                v = [r.get(f"{prefix}{h}") for r in self.rows if r.get("date", "") >= since
                     and r.get("statut") == "tradé" and all(r.get(f"{x}{h}") in ("win", "loss") for x in "re")]
                cells[f"{h}min"] = (v.count("win"), len(v))
            if any(n for _, n in cells.values()):
                out.append({"label": label, "cells": cells})
        return out

    def count(self, days: int = 7) -> int:
        since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        return sum(1 for r in self.rows if r.get("date", "") >= since)
