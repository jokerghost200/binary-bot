"""Tests du mode observation, sans connexion : python -m unittest test_observation"""
import asyncio
import json
import time
import unittest
from unittest import mock

import engine as engine_mod
import observation
import strategy
import test_cerveau as tc
import test_fiches                      # noqa: F401  (détache bot.log avant d'utiliser bot)
from test_fiches import bot
from web import TOKEN, Dashboard


def suivis(n, w, key="f03", col="e1"):
    """n signaux dont w gagnés, bien répartis."""
    return [{"strategie": key, "statut": "observé", col: "win" if (i * w) % n < w else "loss"} for i in range(n)]


class Bilan(unittest.TestCase):
    def ok(self, rows, duree=60):
        return observation.bilan(rows, "f03", duree, 92, 300)["ok"]

    def test_conditions(self):
        self.assertFalse(self.ok([]))
        self.assertFalse(self.ok(suivis(299, 299)))              # trop peu
        self.assertFalse(self.ok(suivis(300, 180)))              # 60 % : pas assez net
        self.assertTrue(self.ok(suivis(300, 186)))               # 62 %
        self.assertFalse(self.ok(suivis(3000, 1590)))            # 53 % : jamais assez net à 3000
        self.assertFalse(self.ok(suivis(300, 186), 90))          # autre durée
        self.assertFalse(self.ok(suivis(300, 186, key="f04")))   # autre stratégie
        self.assertFalse(self.ok(suivis(300, 186, col="r1")))    # depuis la clôture : pas compté
        w, l = {"strategie": "f03", "e1": "win"}, {"strategie": "f03", "e1": "loss"}
        self.assertFalse(self.ok([w] * 200 + suivis(200, 100)))  # bon début, puis pile ou face


class Moteur(unittest.IsolatedAsyncioTestCase):
    make = tc.Engine.make

    def prepare(self, rows=(), key="f03"):
        self.cl = tc.Broker(clock=0)
        e = self.make(self.cl, rows)
        e.cfg.observation, e.cfg.obs_min, e.cfg.durations = True, 300, (5, 15, 30, 60, 90)
        e.set_strategy(key)
        return e

    async def scan(self, e, key="f03"):
        an = {**tc.AN, "raw_direction": "call", "direction": "call", "strategie": key, "regime": key}
        await e._sync_clock()
        with mock.patch.object(strategy, "analyze", side_effect=lambda *a: dict(an)), \
                mock.patch.object(e, "_last_closed", return_value=int(e.now()) // 60 * 60 - 60), \
                mock.patch.object(e.cfg, "max_signal_delay", 5):
            await e._scan()
        for _ in range(100):
            if not e.open_trades:
                break
            await asyncio.sleep(.01)

    async def test_aucun_ordre_meme_arrete(self):
        for running in (True, False):
            e = self.prepare()
            e.running = running
            await self.scan(e)
            self.assertEqual(self.cl.orders, [])
            self.assertEqual([p["statut"] for p in e.shadow.pending], ["observé"])
            self.assertEqual(e.journal.rows, [])

    async def test_prouvee_trade_seulement_apres_go(self):
        e = self.prepare(suivis(300, 200))
        await self.scan(e)
        self.assertEqual(self.cl.orders, [("A_otc", 1.0, 60)])
        self.assertTrue(any("peut trader" in m for m in self.msgs))
        e = self.prepare(suivis(300, 200))
        e.running = False
        await self.scan(e)
        self.assertEqual(self.cl.orders, [])
        self.assertEqual(e.shadow.pending[0]["statut"], "auto arrêté")

    async def test_accord_perdu(self):
        e = self.prepare(suivis(300, 200))
        await e._check_proven()
        e.shadow.rows += suivis(300, 120)
        await e._check_proven()
        self.assertIn("observe", self.msgs[-1])
        await self.scan(e)
        self.assertEqual(self.cl.orders, [])

    async def test_cerveau_autre_duree_que_celle_prouvee(self):
        e = self.prepare(suivis(300, 200, key="adaptative"), "adaptative")
        self.assertFalse(e.observing)
        for choix, want in ((90, []), (60, [("A", 1.0, 60)])):
            d = {"trade": True, "expiry": choix, "stake": 1.0, "raison": "x", "p": .6}
            with mock.patch.object(engine_mod.cerveau, "decide", return_value=d):
                await e._try_trade("A", {**tc.AN, "candle_time": 60, "strategie": "adaptative"})
                await asyncio.sleep(.1)
            self.assertEqual(self.cl.orders, want)

    async def test_resultat_mesure_depuis_l_entree(self):
        e = self.prepare()
        now = time.time()
        t = int(now) // 60 * 60 - 60
        e.shadow.add("A", {**tc.AN, "raw_direction": "call", "strategie": "f03"}, t, 1.0, "observé", 60)
        ticks = [(now - 5 + i, 100 + i) for i in range(330)]
        real = asyncio.sleep
        with mock.patch.object(e, "_ticks", mock.AsyncMock(return_value=ticks)), \
                mock.patch.object(engine_mod.asyncio, "sleep", lambda s: real(0)):
            e._observe("A", {**tc.AN, "direction": "call", "candle_time": t})
            for _ in range(20):
                await real(0)
        p = e.shadow.pending[0]
        self.assertEqual((p["statut"], p["e1"], p["x5"], p["entry_done"]), ("observé", "win", "win", True))
        e._observe("A", {**tc.AN, "direction": "call", "candle_time": t})     # trade simulé encore en cours
        self.assertEqual(p["statut"], "non pris")

    async def test_couper_arrete_le_trading(self):
        e = self.prepare()
        e.set_observation(False)
        self.assertFalse(e.running or e.observing)
        e.running = True
        await self.scan(e)
        self.assertEqual(self.cl.orders, [("A_otc", 1.0, 60)])

    async def test_telegram_et_web(self):
        e = self.prepare(suivis(40, 20))
        s = bot.settings
        old = (s.strategy, s.observation, s.expiry, getattr(s, "base_times", None))
        self.addCleanup(lambda: (setattr(s, "strategy", old[0]), setattr(s, "observation", old[1]), setattr(s, "expiry", old[2])))
        s.base_times, s.strategy, s.expiry = {"timeframe": 60, "expiry": 60}, "f03", 60
        for on in (True, False):
            s.observation = e.cfg.observation = on
            for name in ("menu", "observation"):
                text, _ = await bot.VIEWS[name](e)
                self.assertLess(len(text), 4096)
                self.assertIn("bservation", text)
        self.assertLess(max(len(d) for _, d in bot.COMMANDS), 256)
        e.cfg.observation = True
        dash = Dashboard(e, e.cfg)
        st = json.loads((await dash.state(mock.Mock(query={}))).text)
        self.assertEqual((st["obs"]["n"], st["obs"]["w"], st["obs"]["active"]), (40, 20, True))

        def req(body, token=TOKEN):
            return mock.Mock(headers={"X-Token": token}, match_info={"name": "observation"},
                             json=mock.AsyncMock(return_value=body))
        with self.assertRaises(Exception):
            await dash.action(req({"on": False}, "faux"))
        self.assertTrue(e.cfg.observation)
        self.assertFalse(json.loads((await dash.action(req({"on": "non"}))).text)["ok"])
        await dash.action(req({"on": False}))
        self.assertFalse(e.cfg.observation or e.running)


if __name__ == "__main__":
    unittest.main()
