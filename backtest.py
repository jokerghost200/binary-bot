"""Test des stratégies sur l'historique de Pocket Option. Lecture seule : aucun ordre.

    .venv\\Scripts\\python backtest.py                        toutes les stratégies, 24 h, 10 marchés
    .venv\\Scripts\\python backtest.py niveaux --heures 48
    .venv\\Scripts\\python backtest.py fiches               les fiches du bureau (non transmises au cerveau)
    .venv\\Scripts\\python backtest.py --avant 48             une période plus ancienne (finie il y a 48 h)
    .venv\\Scripts\\python backtest.py --hors-ligne           bougies déjà téléchargées, sans connexion

Le bot doit être arrêté pendant le téléchargement (une seule connexion à la fois).

Comme en vrai : la stratégie ne voit que les bougies passées, l'entrée se fait à l'ouverture
de la bougie suivante, et un marché n'a qu'une position à la fois. Le test ignore en revanche
le retard de l'ordre (2 à 4 s), les pauses après une perte et les limites de risque.

Pour juger honnêtement : ne pas retoucher une stratégie jusqu'à ce que CE test soit bon, puis
la croire gagnante. La vérifier ensuite sur une autre période, jamais utilisée (--avant).
"""
import argparse
import asyncio
import ctypes
import json
import math
import os
import socket
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from statistics import NormalDist

import cerveau
import fiches
import prix
import strategy
from config import Settings

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "historique")
WINDOW = 120                 # bougies vues par la stratégie, comme le bot (KEEP dans engine.py)
HORIZONS = (60, 120, 180, 300)
PAGE = {60: 4200, 30: 2100, 300: 21000, 15: 1050, 5: 350}  # secondes couvertes par une demande
DEAD, TRIES = 8, 3          # échecs de suite = connexion morte ; nombre de connexions essayées
MIN_N = 200                  # en dessous, aucun verdict


# ---------------------------------------------------------------- bougies
def cache_file(asset: str, tf: int) -> str:
    return os.path.join(CACHE, f"{asset.replace('#', '')}_{tf}.json")


def load(asset: str, tf: int) -> dict:
    try:
        with open(cache_file(asset, tf), encoding="utf-8") as f:
            d = json.load(f)
        return {k["time"]: k for k in d["bougies"]} if d["actif"] == asset else {}
    except (OSError, ValueError, KeyError):
        return {}


def save(asset: str, tf: int, candles: dict) -> None:
    os.makedirs(CACHE, exist_ok=True)
    tmp = cache_file(asset, tf) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"actif": asset, "bougies": [candles[t] for t in sorted(candles)]}, f)
    os.replace(tmp, cache_file(asset, tf))


def cached_assets(tf: int) -> list:
    out = []
    for name in sorted(os.listdir(CACHE)) if os.path.isdir(CACHE) else []:
        if name.endswith(f"_{tf}.json"):
            with open(os.path.join(CACHE, name), encoding="utf-8") as f:
                out.append(json.load(f)["actif"])
    return out


def bot_running(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def missing(have: dict, tf: int, start: int, end: int) -> list:
    """Fins des pages à (re)demander : celles où il manque plus de 3 % des bougies."""
    out, stop = [], end
    while stop > start:
        low = max(start, stop - PAGE[tf])
        want = range(-(-low // tf) * tf, stop - tf + 1, tf)
        if sum(t in have for t in want) < 0.97 * len(want):
            out.append(stop)
        stop -= PAGE[tf]
    return out


async def fetch(client, data: dict, todo: list, end: int, tz: int) -> bool:
    """Télécharge les pages demandées. False si la connexion est morte (DEAD échecs de suite) :
    on abandonne alors tout de suite, ce qui est déjà reçu reste dans `data`."""
    sem, fails = asyncio.Semaphore(4), 0

    async def page(a, tf, stop):
        nonlocal fails
        async with sem:
            if fails >= DEAD:
                return
            try:
                got = await asyncio.wait_for(
                    prix._history(client, a, tf, PAGE[tf] + 2 * tf, stop, tz), 10)
            except Exception:
                fails += 1
                return
            fails = 0
            data[a, tf].update({k["time"]: k for k in got if k["time"] + tf <= end})
    await asyncio.gather(*[page(*x) for x in todo])
    return fails < DEAD


async def download(cfg, tfs: list, hours: float, before: float, count: int) -> tuple:
    """Télécharge ce qui manque, en se reconnectant si besoin. Retourne ([marchés], début, fin)."""
    from BinaryOptionsToolsV2.pocketoption import PocketOptionAsync
    assets, data, start, end, tz = [], {}, 0, 0, prix.TZ_DEFAULT
    for attempt in range(1, TRIES + 1):
        client = PocketOptionAsync(cfg.po_ssid)
        try:
            await asyncio.wait_for(client.wait_for_assets(timeout=40), 45)
            if not client.is_demo():
                raise SystemExit("Compte réel détecté : utilise le SSID du compte démo.")
            if not assets:
                payouts = await client.payouts(timeout=15)
                found = sorted((a for a, p in payouts.items() if a.endswith("_otc") and p >= cfg.min_payout
                                and cfg.allows(a)),
                               key=lambda a: (-payouts[a], a))[:count]
                if not found:
                    raise SystemExit(f"Aucun marché OTC avec un payout d'au moins {cfg.min_payout} %.")
                got = await prix.detect_clock(client, found[:5], time.time)
                if not got:
                    raise ConnectionError("heure du serveur introuvable")
                tz, off = got
                end = int(time.time() + off - before * 3600) // 60 * 60
                start = int(end - hours * 3600)
                assets, data = found, {(a, tf): load(a, tf) for a in found for tf in tfs}
            todo = [(a, tf, x) for (a, tf), have in data.items() for x in missing(have, tf, start, end)]
            print(f"{len(assets)} marchés · {len(todo)} demandes, environ {len(todo) / 4.7:.0f} s…", flush=True)
            for i in range(0, len(todo), 200):          # sauvegarde régulière
                alive = await fetch(client, data, todo[i:i + 200], end, tz)
                for (a, tf), candles in data.items():
                    if candles:
                        save(a, tf, candles)
                if not alive:
                    raise ConnectionError("connexion perdue")
            break
        except SystemExit:
            raise
        except Exception as e:
            print(f"⚠️ {e or type(e).__name__} (essai {attempt}/{TRIES})", flush=True)
        finally:
            try:
                await asyncio.wait_for(client.shutdown(), 5)
            except Exception:
                pass
    if not assets:
        raise SystemExit("Pocket Option ne répond pas : vérifie ta connexion, ou lance le bot une fois "
                         "pour renouveler le SSID.")
    left = sum(len(missing(have, tf, start, end)) for (_, tf), have in data.items())
    if left:
        print(f"⚠️ {left} périodes incomplètes : le test se fait sans elles.")
    return assets, start, end


# ---------------------------------------------------------------- simulation
def simulate(candles: list, analyze, cfg, tf: int, window: int = WINDOW) -> list:
    """[(régime, durée, gagné)] pour un marché. Les égalités (mise rendue) sont ignorées."""
    out, busy = [], {}
    ahead = max(HORIZONS) // tf
    horizons = [h for h in HORIZONS if h % tf == 0]      # bougies de 5 min : seulement 5 min
    for i in range(window, len(candles) - ahead + 1):
        seen = candles[i - window:i]
        # un trou dans les données fausserait les indicateurs ou la sortie
        if candles[i + ahead - 1]["time"] - seen[0]["time"] != (window + ahead - 1) * tf:
            continue
        an = analyze(seen, cfg)
        if not an or not an["direction"]:
            continue
        entry, t = candles[i]["open"], candles[i]["time"]
        for h in horizons:
            if t < busy.get(h, 0):               # position précédente encore ouverte
                continue
            busy[h] = t + h
            move = candles[i + h // tf - 1]["close"] - entry
            if move:
                out.append((an["regime"], h, (move > 0) == (an["direction"] == "call")))
    return out


def worker(job: tuple) -> tuple:
    asset, key, tf, start, end = job
    cfg = Settings()
    cfg.strategy, cfg.timeframe = key, tf
    candles = load(asset, tf)
    rows = [candles[t] for t in sorted(candles) if start <= t < end]
    return key, len(rows), simulate(rows, strategy.STRATEGIES[key][2], cfg, tf,
                                    max(WINDOW, fiches.BESOIN.get(key, 0)))


def verdict(w: int, n: int, be: float, tests: int) -> str:
    """Compare au seuil, en tenant compte du nombre de cases testées : sur 20 cases,
    une belle case apparaît presque toujours par hasard."""
    if n < MIN_N:
        return "trop peu"
    z = NormalDist().inv_cdf(1 - 0.05 / max(1, tests))
    err = z * math.sqrt(be * (1 - be) / n)
    p = w / n
    return "GAGNANT" if p > be + err else "perdant" if p < be - err else "non prouvé"


def report(results: list, be: float) -> list:
    """Lignes (stratégie, cas, durée, gagnés, nb, verdict)."""
    cells = defaultdict(lambda: [0, 0])
    regimes = defaultdict(set)
    for key, _, trades in results:
        for regime, h, win in trades:
            regimes[key].add(regime)
            for case in ("TOTAL", regime):
                cells[key, case, h][0] += win
                cells[key, case, h][1] += 1
    keep = {k: v for k, v in cells.items() if k[1] == "TOTAL" or len(regimes[k[0]]) > 1}
    tests = sum(n >= MIN_N for _, n in keep.values())
    order = {k: i for i, k in enumerate(strategy.STRATEGIES)}
    return [(*k, w, n, verdict(w, n, be, tests)) for k, (w, n) in
            sorted(keep.items(), key=lambda x: (order[x[0][0]], x[0][1] != "TOTAL", x[0][1], x[0][2]))]


def save_reference(results: list, cfg, start: float, end: float) -> list:
    """Transmet les résultats au cerveau (bilan_historique.json). Pour chaque stratégie, le test
    qui a le plus de trades est gardé, qu'il soit bon ou mauvais : un petit test chanceux ne
    remplace pas un grand. Exception : un test d'au moins MIN_N trades sur les marchés choisis
    (MARKETS) remplace un test fait sur d'autres marchés. Retourne les stratégies enregistrées."""
    sig, kept = cerveau.signature(cfg), {}
    try:
        with open(cerveau.REF_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if d["signature"] == sig:
            kept = d["strategies"]
    except (OSError, ValueError, KeyError):
        pass
    new = {}
    for key, _, trades in results:
        if fiches.est_fiche(key):            # le cerveau ne s'occupe pas des fiches
            continue
        cas = new.setdefault(key, {})
        for regime, h, win in trades:
            cell = cas.setdefault(regime, {}).setdefault(str(h), [0, 0])
            cell[0] += win
            cell[1] += 1

    def size(cas):
        return sum(n for cells in cas.values() for _, n in cells.values())
    def better(k, n):
        old = kept.get(k, {})
        same = old.get("marches", "tous") == cfg.markets
        return n > 0 and (n >= size(old.get("cas", {})) if same or not old else
                          cfg.markets == "forex" and n >= MIN_N * len(HORIZONS))
    done = [k for k, cas in new.items() if better(k, size(cas))]
    for k in done:
        kept[k] = {"debut": f"{datetime.fromtimestamp(start):%Y-%m-%d %H:%M}",
                   "fin": f"{datetime.fromtimestamp(end):%Y-%m-%d %H:%M}", "marches": cfg.markets, "cas": new[k]}
    if done:
        with open(cerveau.REF_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"signature": sig, "strategies": kept}, f, indent=1)
        os.replace(cerveau.REF_FILE + ".tmp", cerveau.REF_FILE)
    return done


def show(rows: list, be: float, payout: float) -> None:
    print(f"\nSeuil de rentabilité : {100 * be:.1f} % (payout {payout:g} %)\n")
    print(f"{'stratégie':<14}{'cas':<10}{'durée':>6}{'trades':>8}{'réussite':>10}{'marge':>7}{'gain/trade':>12}  verdict")
    last = None
    for key, case, h, w, n, v in rows:
        if last not in (None, (key, case)):
            print()
        last = (key, case)
        p = w / n
        print(f"{key:<14}{case:<10}{h // 60:>3} min{n:>8}{100 * p:>8.1f} %{98 / math.sqrt(n):>6.1f}"
              f"{p * (1 + payout / 100) - 1:>+12.3f}  {v}")
    print("\nmarge : incertitude en points · gain/trade : pour une mise de 1")
    if any(r[-1] == "GAGNANT" for r in rows):
        print("GAGNANT sur cette période : à confirmer sur une autre avec --avant avant d'y croire.")
    else:
        print("Aucun avantage prouvé sur cette période.")


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Teste les stratégies sur l'historique (aucun ordre).")
    ap.add_argument("strategies", nargs="*", metavar="stratégie",
                    help="parmi : " + ", ".join(strategy.STRATEGIES) + " (toutes par défaut)")
    ap.add_argument("--heures", type=float, default=24, help="durée testée (24)")
    ap.add_argument("--avant", type=float, default=0, help="finir la période il y a N heures (0)")
    ap.add_argument("--marches", type=int, default=10, help="nombre de marchés (10)")
    ap.add_argument("--hors-ligne", action="store_true", help="n'utiliser que les bougies déjà téléchargées")
    a = ap.parse_args()
    keys = a.strategies or [k for k in strategy.STRATEGIES
                            if k not in ("retournement", "tendance") and not fiches.est_fiche(k)]
    keys = list(dict.fromkeys(x for k in keys for x in (fiches.CLES if k == "fiches" else [k])))
    bad = [k for k in keys if k not in strategy.STRATEGIES]
    if bad or a.heures <= 0 or a.avant < 0 or a.marches < 1:
        ap.error(f"stratégie inconnue : {', '.join(bad)}" if bad else "durée ou nombre de marchés invalide")
    cfg = Settings()
    tf_of = {k: strategy.TIMES.get(k, {}).get("timeframe", cfg.timeframe) for k in keys}
    tfs = sorted(set(tf_of.values()))
    if any(tf not in PAGE for tf in tfs):
        ap.error("bougies possibles : " + ", ".join(map(str, sorted(PAGE))) + " s (TIMEFRAME)")
    t0 = time.time()
    if os.name == "nt":                      # pas de veille automatique pendant le test
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
    if a.hors_ligne:
        end = int(time.time() - a.avant * 3600)
        start = int(end - a.heures * 3600)
        assets = {tf: [x for x in cached_assets(tf) if cfg.allows(x)][:a.marches] for tf in tfs}
    else:
        if bot_running(int(os.getenv("WEB_PORT", "8080"))):
            raise SystemExit("Le bot tourne : arrête-le d'abord, ou utilise --hors-ligne.")
        found, start, end = asyncio.run(download(cfg, tfs, a.heures, a.avant, a.marches))
        assets = dict.fromkeys(tfs, found)
    print(f"Période : du {datetime.fromtimestamp(start):%d/%m %H:%M} au {datetime.fromtimestamp(end):%d/%m %H:%M}")
    jobs = [(x, k, tf_of[k], start, end) for k in keys for x in assets[tf_of[k]]]
    with ProcessPoolExecutor(max(1, min(4, (os.cpu_count() or 2) - 1))) as pool:
        results = list(pool.map(worker, jobs))
    for k in keys:
        print(f"{k} : {sum(n for key, n, _ in results if key == k)} bougies de {tf_of[k]} s")
    be = 1 / (1 + cfg.min_payout / 100)
    rows = report(results, be)
    if rows:
        show(rows, be, cfg.min_payout)
        done = save_reference(results, cfg, start, end)
        print("Fiches : résultats non transmis au cerveau." if all(map(fiches.est_fiche, keys)) else
              "Transmis au cerveau : " + ", ".join(done) if done else
              "Cerveau inchangé : il a déjà un test plus grand pour ces stratégies.")
    else:
        print("Aucun signal : pas assez de bougies pour cette période.")
    print(f"Terminé en {time.time() - t0:.0f} s.")


if __name__ == "__main__":
    main()
