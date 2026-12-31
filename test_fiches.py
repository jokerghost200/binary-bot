"""Tests des stratégies des fiches, sans connexion : python -m unittest test_fiches"""
import asyncio
import logging
import random
import time
import unittest
from types import SimpleNamespace as NS
from unittest import mock

import backtest

_avant = list(logging.getLogger().handlers)
import bot                                   # noqa: E402  (ouvre bot.log : les tests n'y écrivent pas)

for _h in [h for h in logging.getLogger().handlers if h not in _avant]:
    logging.getLogger().removeHandler(_h)
    _h.close()
import cerveau
import engine as engine_mod
import fiches
import prix
import strategy
import test_cerveau as tc
from config import Settings
from fiches import K

CFG = NS(smart=True, strategy="f03", durations=(5, 15, 30, 60, 90))


def hasard(n, seed, drift=0.0):
    rnd, p, out = random.Random(seed), 100.0, []
    for i in range(n):
        q = p + rnd.gauss(drift, .05)
        out.append({"time": i * 60, "open": p, "close": q, "high": max(p, q) + abs(rnd.gauss(0, .02)),
                    "low": min(p, q) - abs(rnd.gauss(0, .02))})
        p = q
    return out


def closes(v, wick=.1):
    """Bougies à partir des clôtures : chaque ouverture est la clôture d'avant."""
    o = [v[0]] + list(v[:-1])
    return K(o, [max(x) + wick for x in zip(o, v)], [min(x) - wick for x in zip(o, v)], list(v))


class Regles(unittest.TestCase):
    def test_toutes_signalent_et_sont_symetriques(self):
        for key in fiches.CLES:
            fn, need = strategy.STRATEGIES[key][2], fiches.BESOIN[key]
            seen = set()
            for seed in range(60):
                k = hasard(need + 150, seed, .01 * (seed % 3 - 1))
                flip = [{"time": x["time"], "open": 200 - x["open"], "close": 200 - x["close"],
                         "high": 200 - x["low"], "low": 200 - x["high"]} for x in k]
                for i in range(need, len(k), 1 if key in ("f01", "f02", "f24", "f25", "f26") else 5):
                    a = fn(k[i - need:i], CFG)["direction"]
                    if key != "f01":             # RSI 23/73 : volontairement asymétrique
                        b = fn(flip[i - need:i], CFG)["direction"]
                        self.assertEqual(b, {"call": "put", "put": "call", None: None}[a], key)
                    seen.add(a)
                if seen == {"call", "put", None}:
                    break
            self.assertEqual(seen, {"call", "put", None}, key)

    def test_marche_plat_ou_trop_court(self):
        for key in fiches.CLES:
            fn, need = strategy.STRATEGIES[key][2], fiches.BESOIN[key]
            plat = [{"time": i, "open": 1., "high": 1., "low": 1., "close": 1.} for i in range(need)]
            self.assertIsNone(fn(plat, CFG)["direction"], key)
            self.assertIsNone(fn(plat[:need - 4], CFG), key)

    def test_croisement_sma(self):
        v = [100 - i * .1 for i in range(40)]
        self.assertFalse(fiches.f03(closes(v), False))
        self.assertTrue(fiches.f03(closes(v + [101]), False))
        self.assertFalse(fiches.f03(closes(v + [101, 101.5]), False))      # déjà croisé

    def test_cassures(self):
        v = [100 + (i % 4) * .1 for i in range(60)]
        self.assertTrue(fiches.f16(closes(v + [101]), False))
        self.assertTrue(fiches.f18(closes(v + [101]), False))
        self.assertTrue(fiches.f19(closes(v + [102]), False))
        self.assertFalse(fiches.f16(closes(v + [100.35]), False))

    def test_repli_sma_8_21_une_seule_fois(self):
        v = [100 - i * .1 for i in range(30)] + [97 + i * .2 for i in range(30)]
        self.assertTrue(fiches.f21(closes(v + [100.0]), False))
        self.assertFalse(fiches.f21(closes(v + [100.0, 99.9]), False))

    def test_fractale_confirmee_et_servie_une_fois(self):
        def k(*after):                   # sommet à 101,5 au milieu, puis les clôtures suivantes
            v = [100.0] * 21 + list(after)
            h = [x + .1 for x in v]
            h[20] = 101.5
            return K(v, h, [x - .1 for x in v], v)
        self.assertTrue(fiches.f22(k(100, 100, 102), False))
        self.assertFalse(fiches.f22(k(100, 100, 102, 103), False))
        self.assertFalse(fiches.f22(k(100, 102), False))             # pas encore confirmée
        self.assertFalse(fiches.f22(k(100, 100, 101), False))        # pas dépassée

    def test_alligator(self):
        self.assertEqual(strategy.TIMES["f28"], {"timeframe": 5, "expiry": 5})
        self.assertEqual(fiches.smma([1., 2., 3., 7.], 3), [2.0, 11 / 3])
        v = [100 - i * .1 for i in range(100)] + [90 + i * .3 for i in range(40)]
        hits = [i for i in range(60, len(v)) if fiches.f28(closes(v[:i + 1]), False)]
        self.assertEqual(len(hits), 1)                       # un seul signal par croisement
        self.assertGreater(hits[0], 101)                     # après le retournement, pas avant
        # vérification indépendante des décalages : chaque ligne recalculée sans ses dernières bougies
        n = hits[0] + 1
        jaw, teeth, lips = (fiches.smma(v[:n - s], p)[-1] for p, s in ((12, 7), (7, 4), (4, 2)))
        self.assertTrue(lips > teeth > jaw)
        self.assertFalse(any(fiches.f28(closes(v[:i + 1]), True) for i in range(60, 100)))

    def test_indicateurs(self):
        up, down = closes([float(i) for i in range(1, 60)]), closes([float(60 - i) for i in range(59)])
        self.assertEqual((fiches.supertrend(up, 10, 1), fiches.supertrend(down, 10, 1)), (1, -1))
        self.assertTrue(fiches.psar_age(up) > 40 and fiches.psar_age(down) < -40)
        turn = closes([float(60 - i) for i in range(40)] + [21., 30.])
        self.assertEqual(fiches.psar_age(turn), 1)
        self.assertEqual((fiches.aroon(up, 7)[-1], fiches.aroon(down, 7)[-1]), (100, -100))
        self.assertGreater(fiches.stoch(up)[0][-1], 90)
        self.assertGreater(fiches.cci(up)[-1], 100)
        self.assertEqual(fiches.sma([1, 2, 3, 4], 2), [1.5, 2.5, 3.5])


class SansCerveau(tc.Engine):
    """Reprend aussi tous les tests du moteur."""
    async def test_cerveau_jamais_appele(self):
        cl = tc.Client()
        e = self.make(cl)
        e.cfg.durations = (5, 15, 30, 60, 90)
        self.assertTrue(e.cfg.smart)
        for key, want in (("f03", 60), ("f22", 90), ("f12", 60)):
            e.set_strategy(key)
            e.cache = {"A": {60: {"time": 60, "close": 100.0}}}
            cl.orders.clear()
            with mock.patch.object(engine_mod.cerveau, "decide", side_effect=AssertionError("cerveau appelé")):
                await e._try_trade("A", {**tc.AN, "candle_time": 60, "strategie": key, "regime": key})
                for _ in range(200):
                    if not e.open_trades:
                        break
                    await asyncio.sleep(.01)
            self.assertEqual(cl.orders, [("A", 1.0, want)], key)
            self.assertEqual(e.journal.rows[-1]["strategie"], key)
            self.assertEqual(e.journal.rows[-1]["decision"], "")
        self.assertTrue(any("sans cerveau" in m for m in self.msgs))
        e.set_strategy("adaptative")                 # il reprend tout seul
        self.assertTrue(fiches.cerveau_actif(e.cfg))

    async def test_historique_long_et_scan(self):
        e = self.make(tc.Broker(clock=0))
        await e._sync_clock()
        for key in ("f25", "f26", "f12"):
            e.set_strategy(key)
            await e._scan()
            self.assertGreaterEqual(len(e.cache["A_otc"]), fiches.BESOIN[key], key)
            self.assertIn("A_otc", e.analysis, key)
            await e._scan()                          # deuxième passage : historique gardé
            self.assertGreaterEqual(len(e.cache["A_otc"]), fiches.BESOIN[key], key)

    async def test_pages(self):
        b = tc.Broker()
        real, asked = b.candles, []

        async def limited(asset, period, count, end_time):
            asked.append((period, count // period))
            return (await real(asset, period, count, end_time))[-150 if period > 1 else 0:]
        b.candles = limited
        k = await prix.candles(b, "A_otc", 60, 280, time.time, 7200)
        self.assertEqual({y["time"] - x["time"] for x, y in zip(k, k[1:])}, {60})
        self.assertEqual(len(k), 280)
        self.assertTrue(all(n <= 150 for p, n in asked if p > 1))

    async def test_menus_telegram(self):
        e = self.make(tc.Client())
        s, old = bot.settings, (bot.settings.strategy, getattr(bot.settings, "base_times", None))
        s.base_times = {"timeframe": 60, "expiry": 60}
        self.addCleanup(setattr, s, "strategy", old[0])
        s.strategy = "f22"
        for name in ("strategie", "fiches", "cerveau", "menu", "virtuel"):
            text, markup = await bot.VIEWS[name](e)
            self.assertLess(len(text), 4096, name)
            for row in markup.inline_keyboard:
                for b in row:
                    self.assertLessEqual(len(b.callback_data.encode()), 64)
        self.assertIn("non utilisé", (await bot.VIEWS["cerveau"](e))[0])
        self.assertIn("1 min 30 (fiche : 3 min)", (await bot.VIEWS["fiches"](e))[0])


class Reste(unittest.TestCase):
    def test_rien_n_est_transmis_au_cerveau(self):
        with mock.patch.object(cerveau, "REF_FILE", "n_existe_pas.json"):
            self.assertEqual(backtest.save_reference([("f03", 9, [("f03", 60, True)] * 500)], Settings(), 0, 1), [])

    def test_bougies_5_min(self):
        k = [{"time": i * 300, "open": float(i), "close": i + 1., "high": i + 1., "low": float(i)} for i in range(140)]
        out = backtest.simulate(k, lambda c, cfg: {"direction": "call", "regime": "x"}, None, 300)
        self.assertEqual({(h, w) for _, h, w in out}, {(300, True)})


if __name__ == "__main__":
    unittest.main()
