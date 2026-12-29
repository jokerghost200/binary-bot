"""Tests de l'outil de backtest, sans connexion : python -m unittest test_backtest"""
import os
import random
import tempfile
import unittest

import backtest as bt
import cerveau
from config import Settings


def serie(n, f, tf=60):
    return [{"time": i * tf, "open": f(i), "close": f(i + 1), "high": max(f(i), f(i + 1)),
             "low": min(f(i), f(i + 1))} for i in range(n)]


def toujours(d):
    return lambda k, cfg: {"direction": d, "regime": "x"}


class Simulation(unittest.TestCase):
    def test_sens_et_sortie(self):
        up = serie(200, float)
        self.assertTrue(all(w for *_, w in bt.simulate(up, toujours("call"), None, 60)))
        self.assertFalse(any(w for *_, w in bt.simulate(up, toujours("put"), None, 60)))
        # monte 1 min puis s'effondre : gagnant à 1 min seulement
        f = lambda i: 10.0 if i <= bt.WINDOW else 11.0 if i == bt.WINDOW + 1 else 5.0
        got = {h: w for _, h, w in bt.simulate(serie(bt.WINDOW + 5, f), toujours("call"), None, 60)}
        self.assertEqual(got, {60: True, 120: False, 180: False, 300: False})

    def test_une_position_a_la_fois(self):
        n = 100
        out = bt.simulate(serie(bt.WINDOW + n + 4, float), toujours("call"), None, 60)
        nb = {h: sum(x[1] == h for x in out) for h in bt.HORIZONS}
        self.assertEqual(nb, {60: 100, 120: 50, 180: 34, 300: 20})

    def test_ne_voit_jamais_le_futur(self):
        seen = []

        def spy(k, cfg):
            seen.append(k[-1]["time"])
            return {"direction": "call", "regime": "x"}
        data = serie(bt.WINDOW + 5, float)
        bt.simulate(data, spy, None, 60)
        self.assertEqual(seen, [data[bt.WINDOW - 1]["time"]])

    def test_trou_ignore(self):
        data = serie(bt.WINDOW + 60, float)
        del data[bt.WINDOW + 10]
        t = []
        bt.simulate(data, lambda k, c: t.append(k[-1]["time"]), None, 60)
        self.assertEqual(max(t), (bt.WINDOW + 4) * 60)

    def test_bougies_30s(self):
        out = bt.simulate(serie(bt.WINDOW + 10, float, 30), toujours("call"), None, 30)
        self.assertEqual(sorted({h for _, h, _ in out}), [60, 120, 180, 300])

    def test_hasard_jamais_gagnant(self):
        rnd, p = random.Random(3), [0.0]
        for _ in range(6000):
            p.append(p[-1] + rnd.gauss(0, 1))
        trades = bt.simulate(serie(6000, lambda i: p[i]), toujours("call"), None, 60)
        rows = bt.report([("niveaux", 6000, trades)], .5208)
        self.assertTrue(rows)
        self.assertNotIn("GAGNANT", [r[-1] for r in rows])


class Telechargement(unittest.IsolatedAsyncioTestCase):
    def test_pages_manquantes(self):
        have = {i * 60: 1 for i in range(200)}
        self.assertEqual(bt.missing(have, 60, 0, 12000), [])
        self.assertEqual(bt.missing({}, 60, 0, 12000), [12000, 7800, 3600])
        self.assertEqual(bt.missing({t: 1 for t in have if t < 7800}, 60, 0, 12000), [12000])

    async def test_connexion_morte_abandonne_vite(self):
        class Client:
            n = 0

            async def candles(self, asset, period, count, end_time):
                self.n += 1
                if self.n > 5:
                    raise ConnectionError
                return [{"timestamp": end_time - 60, "open": 1, "high": 1, "low": 1, "close": 1}]
        c, data = Client(), {("A", 60): {}}
        ok = await bt.fetch(c, data, [("A", 60, 6000 + i * 60) for i in range(500)], 10**9, 0)
        self.assertFalse(ok)
        self.assertLess(c.n, 5 + bt.DEAD + 5)
        self.assertEqual(len(data["A", 60]), 5)      # ce qui est reçu est gardé


class Verdict(unittest.TestCase):
    def test_verdicts(self):
        self.assertEqual(bt.verdict(90, 100, .52, 1), "trop peu")
        self.assertEqual(bt.verdict(600, 1000, .52, 10), "GAGNANT")
        self.assertEqual(bt.verdict(400, 1000, .52, 10), "perdant")
        self.assertEqual(bt.verdict(530, 1000, .52, 10), "non prouvé")
        self.assertEqual(bt.verdict(550, 1000, .52, 1), "GAGNANT")      # même résultat,
        self.assertEqual(bt.verdict(550, 1000, .52, 20), "non prouvé")  # plus de cases testées

    def test_cache(self):
        old, bt.CACHE = bt.CACHE, tempfile.mkdtemp()
        self.addCleanup(setattr, bt, "CACHE", old)
        k = {x["time"]: x for x in serie(3, float)}
        bt.save("#A_otc", 60, k)
        self.assertEqual((bt.load("#A_otc", 60), bt.load("B", 60)), (k, {}))
        self.assertEqual(bt.cached_assets(60), ["#A_otc"])

    def test_transmis_au_cerveau(self):
        old = cerveau.REF_FILE
        cerveau.REF_FILE = os.path.join(tempfile.mkdtemp(), "b.json")
        self.addCleanup(setattr, cerveau, "REF_FILE", old)
        c = Settings()
        self.assertEqual(cerveau.reference(c), {})

        def run(n, w):
            return bt.save_reference([("niveaux", n, [("rebond", 60, i < w) for i in range(n)])], c, 0, 86400)
        self.assertEqual(run(1000, 500), ["niveaux"])
        self.assertEqual(run(50, 50), [])                # petit test chanceux : ignoré
        self.assertEqual(cerveau.reference(c), {"rebond": {60: (500, 1000)}})
        c.rsi_period += 1                                # autres réglages : bilan périmé
        self.assertEqual(cerveau.reference(c), {})
        self.assertEqual(run(50, 25), ["niveaux"])
        self.assertEqual(cerveau.reference(c), {"rebond": {60: (25, 50)}})

    def test_bilan_forex_remplace_tous_les_marches(self):
        old = cerveau.REF_FILE
        cerveau.REF_FILE = os.path.join(tempfile.mkdtemp(), "b.json")
        self.addCleanup(setattr, cerveau, "REF_FILE", old)
        c = Settings()

        def run(n, marches):
            c.markets = marches
            return bt.save_reference([("niveaux", n, [("rebond", 60, i % 2 == 0) for i in range(n)])], c, 0, 1)
        self.assertEqual([run(5000, "tous"), run(100, "forex"), run(1000, "forex"), run(900, "forex"),
                          run(9000, "tous")], [["niveaux"], [], ["niveaux"], [], []])


if __name__ == "__main__":
    unittest.main()
