"""Tests du cerveau et du moteur, sans connexion : python -m unittest test_cerveau"""
import asyncio
import os
import random
import tempfile
import time
import unittest
from datetime import datetime
from types import SimpleNamespace as NS

import cerveau
import engine as engine_mod
import prix
import strategy
from config import Settings
from engine import TradingEngine
from journal import Journal
from shadow import Shadow

TODAY = datetime.now().strftime("%Y-%m-%d")


def signals(n, wins, regime="tendance", asset="A", strat="adaptative"):
    """n signaux ; wins = {suffixe de durée: nombre de gains}, 50 % sinon."""
    return [{"date": TODAY, "actif": asset, "regime": regime, "statut": "tradé", "strategie": strat,
             **{"r" + k: "win" if i < wins.get(k, n // 2) else "loss" for k in "1235"}}
            for i in range(n)]


def trades(n, w, strat="adaptative"):
    return [{"duree": "60", "strategie": strat, "resultat": "win" if i < w else "loss"} for i in range(n)]


AN = {"regime": "tendance", "strategie": "adaptative", "direction": "call", "score": 5,
      "rsi": 50.0, "bb_pos": .5, "adx": 30.0, "trend": "up", "htf": "up"}


class Decide(unittest.TestCase):
    def d(self, sig, tr=(), bal=1000, streak=0, ok=True, edge=-100.0, least=0, **kw):
        c = Settings()
        c.min_edge, c.min_signals = edge, least
        c.expiry, c.stake, c.max_stake, c.kelly_fraction = 60, 1.0, 5.0, .25
        return cerveau.decide(c, AN, "A", 92, sig, list(tr), bal, streak, ok, **kw)

    def test_sans_donnees(self):
        r = self.d([])
        self.assertEqual((r["expiry"], r["stake"], r["trade"]), (60, 1.0, True))
        self.assertAlmostEqual(r["p"], .5)

    def test_petite_serie_ne_prouve_rien(self):
        self.assertEqual(self.d(signals(5, {"1": 5}), trades(40, 30))["stake"], 1.0)

    def test_choisit_la_meilleure_duree(self):
        self.assertEqual(self.d(signals(200, {"3": 140}))["expiry"], 180)

    def test_garde_la_duree_habituelle_si_peu_de_signaux(self):
        self.assertEqual(self.d(signals(15, {"3": 15}))["expiry"], 60)

    def test_mise_augmentee_et_plafonnee(self):
        r = self.d(signals(300, {"3": 210}), trades(40, 28))
        self.assertTrue(1 < r["stake"] <= 5, r)
        r = self.d(signals(300, {"3": 210}), trades(40, 28), bal=1e6)
        self.assertEqual(r["stake"], 5.0)

    def test_garde_fous(self):
        s, t = signals(300, {"3": 210}), trades(40, 28)
        self.assertEqual(self.d(s, trades(10, 9))["stake"], 1.0)
        self.assertEqual(self.d(s, trades(40, 15))["stake"], 1.0)
        self.assertEqual(self.d(s, t, streak=2)["stake"], 1.0)
        self.assertEqual(self.d(s, t, ok=False)["stake"], 1.0)
        self.assertEqual(self.d(s, t, bal=None)["stake"], 1.0)

    def test_marge_minimum(self):
        def go(wins, edge=2.0):              # 1 min : wins/300, autres durées à 50 %
            return self.d(signals(300, {"1": wins}), edge=edge)
        self.assertFalse(go(160)["trade"])   # environ 53 % : au-dessus du seuil, mais trop juste
        self.assertTrue(go(170, 0.0)["trade"])
        self.assertFalse(go(170)["trade"])
        self.assertTrue(go(180)["trade"])
        self.assertFalse(self.d([], edge=2.0)["trade"])

    def test_durée_habituelle_trop_juste(self):
        # la durée habituelle (1 min) n'a pas la marge, une autre à peine meilleure l'a
        r = self.d(signals(1000, {"1": 548, "3": 552}), edge=2.0)
        self.assertEqual((r["trade"], r["expiry"]), (True, 180), r)

    def test_observe_avant_de_trader(self):
        r = self.d(signals(199, {"1": 199}), least=200)
        self.assertFalse(r["trade"])
        self.assertIn("199/200", r["raison"])
        self.assertTrue(self.d(signals(200, {"1": 200}), least=200)["trade"])

    def test_session_du_29_decembre(self):
        # 15 signaux, 11 gagnants : le cerveau avait tradé ; l'historique dit 50 %
        ref = {"tendance": {h: (5000, 10000) for h in (60, 120, 180, 300)}}
        for r in (ref, None):
            self.assertFalse(self.d(signals(15, {"1": 11}), edge=2.0, least=200, ref=r)["trade"])

    def test_historique_utilise(self):
        good = {"tendance": {60: (5800, 10000)}}
        r = self.d([], edge=2.0, least=200, ref=good)
        self.assertTrue(r["trade"] and "10000 trades d'historique" in r["raison"], r)
        self.assertEqual(r["stake"], 1.0)                # jamais de grosse mise sans vrais trades
        self.assertFalse(self.d([], edge=2.0, least=200, ref={"range": good["tendance"]})["trade"])
        # l'historique est plafonné : beaucoup de mauvais résultats en direct l'emportent
        self.assertFalse(self.d(signals(600, {"1": 280}), edge=2.0, least=200, ref=good)["trade"])

    def test_rarement_trompe_par_le_hasard(self):
        # signaux tirés à pile ou face : le cerveau ne doit presque jamais trader
        ref = {"tendance": {h: (5000, 10000) for h in (60, 120, 180, 300)}}
        rnd, taken = random.Random(5), 0
        for _ in range(100):
            s = signals(300, {})
            for x in s:
                x["actif"] = rnd.choice("ABCDE")
                x.update({"r" + k: rnd.choice(("win", "loss")) for k in "1235"})
            taken += self.d(s, edge=2.0, least=200, ref=ref)["trade"]
        self.assertLessEqual(taken, 5)

    def test_refuse_un_signal_perdant(self):
        self.assertFalse(self.d(signals(300, dict.fromkeys("1235", 90)))["trade"])

    def test_filtres_ignores(self):
        s = signals(200, {"1": 200})
        for r in s:
            r["statut"] = "filtré : x"
        self.assertAlmostEqual(self.d(s)["p"], .5)


def bougie(o, c, h=None, l=None):
    return {"open": o, "close": c, "high": max(o, c) + .2 if h is None else h,
            "low": min(o, c) - .2 if l is None else l}


def vagues(n=48):
    """Range entre un support à 100 et une résistance à 106 (6 bougies par trajet)."""
    out, p = [], 100.2
    for i in range(n):
        q = p + (.93 if i // 6 % 2 == 0 else -.93)
        out.append(bougie(p, q))
        p = q
    return out


def miroir(k):
    return [{"open": 200 - x["open"], "close": 200 - x["close"], "high": 200 - x["low"],
             "low": 200 - x["high"]} for x in k]


class Niveaux(unittest.TestCase):
    def go(self, k):
        r = strategy.analyze_niveaux(k, NS(min_atr_ticks=0, rsi_period=14))
        m = strategy.analyze_niveaux(miroir(k), NS(min_atr_ticks=0, rsi_period=14))
        flip = {"call": "put", "put": "call", None: None}
        self.assertEqual((flip[r["direction"]], r["regime"]), (m["direction"], m["regime"]))
        return r["direction"], r["regime"]

    def test_rebond_sur_support(self):
        k = vagues(47)                       # descente vers 100
        self.assertEqual(self.go(k + [bougie(100.9, 101.2, l=99.95)]), ("call", "rebond"))
        self.assertEqual(self.go(k + [bougie(100.9, 101.2, l=99.2)]), ("call", "rebond"))   # fausse cassure

    def test_retracement_apres_cassure(self):
        k = vagues(54) + [bougie(105.8, 107.5), bougie(107.5, 109.0), bougie(109.0, 109.2)]
        self.assertEqual(self.go(k), ("put", "retrace"))

    def test_contact_dans_la_tendance(self):
        k = [bougie(120 - i * .1, 119.9 - i * .1) for i in range(20)]
        k += [bougie(118, 110), bougie(110, 104), bougie(104, 100.5), bougie(100.5, 108), bougie(108, 116)]
        k += [bougie(116 - i * .6, 115.4 - i * .6) for i in range(24)]
        self.assertEqual(self.go(k), ("put", "contact"))
        self.assertEqual(self.go(k[:-1]), (None, "niveaux"))      # niveau encore trop loin

    def test_symetrie_et_robustesse(self):
        rnd, seen = random.Random(1), set()
        for _ in range(400):
            p, k = 100.0, []
            for _ in range(60):
                q = p + rnd.gauss(0, .5)
                k.append(bougie(p, q, max(p, q) + abs(rnd.gauss(0, .2)), min(p, q) - abs(rnd.gauss(0, .2))))
                p = q
            seen.add(self.go(k)[1])
        self.assertEqual(seen, {"rebond", "retrace", "contact", "niveaux"})
        plat = [bougie(1.0, 1.0, 1.0, 1.0)] * 60
        self.assertIsNone(strategy.analyze_niveaux(plat, NS(min_atr_ticks=4, rsi_period=14))["direction"])
        self.assertIsNone(strategy.analyze_niveaux(plat[:30], NS(min_atr_ticks=4, rsi_period=14)))


class Client:
    def __init__(self, fail=False, deals=(), price=100.0, clock=0):
        self.fail, self.deals, self.price, self.clock, self.orders = fail, list(deals), price, clock, []

    async def balance(self): return 1000.0
    async def payout(self, a): return 92
    async def get_server_time(self): return int(time.time() + self.clock)
    async def ticks(self, a, s): return []
    async def opened_deals(self): return self.deals
    async def closed_deals(self): return []

    async def buy(self, asset, stake, expiry):
        self.orders.append((asset, stake, expiry))
        if self.fail:
            raise TimeoutError("pas de réponse")
        return "ID1", {"openPrice": self.price}
    sell = buy

    async def check_win(self, tid, timeout_seconds=None):
        return R({"openPrice": self.price, "closePrice": 101.0})


class Broker(Client):
    """Faux courtier en UTC+2 : le prix vaut l'heure UTC, l'historique s'arrête à maintenant et
    les bougies toutes faites ont 90 s de retard, comme sur Pocket Option."""
    async def payouts(self, timeout=None): return {"A_otc": 92}

    async def candles(self, asset, period, count, end_time):
        now = int(time.time() + self.clock) + 7200
        last = now if period == 1 else now - 90 - period
        return [{"timestamp": t, "open": str(t - 7200), "high": str(t - 7201 + period),
                 "low": str(t - 7200), "close": str(t - 7201 + period)}
                for t in range(-(-(end_time - count) // period) * period, min(end_time, last) + 1, period)]


class R(dict):
    result, profit = "win", .92


class Engine(unittest.IsolatedAsyncioTestCase):
    def make(self, client, sig=()):
        d = tempfile.mkdtemp()
        c = Settings()
        c.strategy, c.timeframe, c.expiry, c.smart, c.martingale = "adaptative", 60, 60, True, False
        c.stake, c.max_stake, c.max_price_gap, c.min_edge, c.min_signals = 1.0, 5.0, .05, -100.0, 0
        old = engine_mod.STRATEGY_FILE
        engine_mod.STRATEGY_FILE = os.path.join(d, "s.txt")
        self.addCleanup(setattr, engine_mod, "STRATEGY_FILE", old)
        self.msgs = []

        async def notify(t, reply_to=None):
            self.msgs.append(t)
            return 1
        e = TradingEngine(c, notify)
        e.journal = Journal(c, os.path.join(d, "t.csv"))
        e.shadow = Shadow(c, os.path.join(d, "s.csv"))
        e.shadow.now = e.now
        e.shadow.rows = list(sig)
        e.risk = type(e.risk)(c)
        e.client, e.running = client, True
        e.cache = {"A": {60: {"time": 60, "close": 100.0}}}
        return e

    async def trade(self, e):
        await e._try_trade("A", {**AN, "candle_time": 60})
        for _ in range(200):
            if not e.open_trades:
                break
            await asyncio.sleep(.01)

    async def test_duree_choisie_envoyee_et_notee(self):
        cl = Client()
        e = self.make(cl, signals(200, {"3": 140}))
        await self.trade(e)
        self.assertEqual(cl.orders, [("A", 1.0, 180)])
        r = e.journal.rows[-1]
        self.assertEqual((r["duree"], r["resultat"]), ("180", "win"))
        self.assertTrue(r["decision"] and e.prices_ok())

    async def test_cerveau_arrete(self):
        cl = Client()
        e = self.make(cl, signals(200, {"3": 140}))
        e.cfg.smart = False
        await self.trade(e)
        self.assertEqual(cl.orders, [("A", 1.0, 60)])

    async def test_ecart_de_prix_detecte(self):
        e = self.make(Client(price=104.0))
        await self.trade(e)
        self.assertFalse(e.prices_ok())
        cl = e.client = Client()
        e.demo = False                       # argent réel : aucun ordre
        await self.trade(e)
        self.assertEqual(cl.orders, [])

    async def test_ordre_sans_reponse_retrouve(self):
        deal = {"id": "LOST", "asset": "A", "amount": 1, "command": 0,
                "openTimestamp": time.time() + 7200 + 2}
        e = self.make(Client(fail=True, deals=[{**deal, "id": "X", "command": 1}, deal]))
        await self.trade(e)
        r = e.journal.rows[-1]
        self.assertEqual((r["trade_id"], r["resultat"]), ("LOST", "win"))

    async def test_ordre_vraiment_echoue(self):
        e = self.make(Client(fail=True))
        real = asyncio.sleep
        engine_mod.asyncio.sleep, _ = (lambda s: real(0)), None
        try:
            await e.place("call", asset="A", analysis={**AN, "candle_time": 60}, payout=92, stake=1.0)
        finally:
            engine_mod.asyncio.sleep = real
        self.assertEqual(e.journal.rows[-1]["resultat"], "echec")
        self.assertEqual(e.open_trades, {})

    async def test_heure_et_prix_a_jour(self):
        for clock in (300, 61, 0, -20, -300):
            e = self.make(Broker(clock=clock))
            await e._sync_clock()
            self.assertEqual(e.tz, 7200)
            self.assertAlmostEqual(e.clock_offset, clock, delta=2)
            for tf in (30, 60):
                e.cfg.timeframe = tf
                for count in (3, 60):
                    k = await prix.candles(e.client, "A_otc", tf, count, e.now, e.tz)
                    self.assertEqual(len(k), count)
                    self.assertEqual(k[-1]["time"], e._last_closed())
                    self.assertTrue(all(y["time"] - x["time"] == tf for x, y in zip(k, k[1:])))
                    for x in k:              # prix fictif = heure UTC : aucune bougie décalée
                        self.assertEqual((x["open"], x["close"]), (x["time"], x["time"] + tf - 1))

    async def test_refus_sans_ordre(self):
        cl = Client()
        e = self.make(cl)
        e.cfg.min_edge = 2.0
        await self.trade(e)
        self.assertEqual((cl.orders, e.journal.rows, e.open_trades), ([], [], {}))
        self.assertIn("marge trop faible", e.last_decision)

    async def test_coupure_pendant_un_trade(self):
        class Dead(Client):
            async def check_win(self, tid, timeout_seconds=None):
                await asyncio.sleep(3600)

        class New(Broker):
            async def wait_for_assets(self, timeout=None): pass
            def is_demo(self): return True
            async def get_closed_deal(self, tid):
                return {"profit": .92, "openPrice": 100.0} if tid == "ID1" else None
        e = self.make(Dead())
        e.markets, e.cfg.po_ssid, new = {"A": 92}, "x", New()
        old = engine_mod.PocketOptionAsync
        engine_mod.PocketOptionAsync = lambda ssid: new
        self.addCleanup(setattr, engine_mod, "PocketOptionAsync", old)
        await e._try_trade("A", {**AN, "candle_time": 60})
        await asyncio.sleep(.05)
        self.assertTrue(e.in_trade)
        e._sending = 1                       # ordre en cours d'envoi : on ne coupe pas
        for _ in range(3):
            await e._watchdog(0)
        self.assertIsNot(e.client, new)
        e._sending, e.stale_cycles = 0, 0
        await e._watchdog(0)
        self.assertIsNot(e.client, new)      # un seul scan vide ne suffit pas
        await e._watchdog(0)
        self.assertIs(e.client, new)
        await asyncio.sleep(.05)
        self.assertEqual([r["resultat"] for r in e.journal.rows], ["win"])
        self.assertFalse(e.in_trade)

    async def test_compte_reel_refuse_a_la_reconnexion(self):
        class Real(Broker):
            async def wait_for_assets(self, timeout=None): pass
            async def shutdown(self): pass
            def is_demo(self): return False
        e = self.make(Client())
        e.cfg.po_ssid, e.cfg.allow_real, before = "x", False, e.client
        old = engine_mod.PocketOptionAsync
        engine_mod.PocketOptionAsync = lambda ssid: Real()
        self.addCleanup(setattr, engine_mod, "PocketOptionAsync", old)
        self.assertFalse(await e._quick_connect())
        self.assertIs(e.client, before)

    async def test_scan_complet(self):
        e = self.make(Broker(clock=60))
        await e._sync_clock()
        await e._scan()
        self.assertIn("1 à jour", e.last_info)

    def test_bougie_incomplete_ignoree(self):
        t = [{"time": i, "open": 1., "high": 1., "low": 1., "close": 1.} for i in range(70, 200)]
        self.assertEqual([k["time"] for k in prix.build(t, 60, 200)], [120])


if __name__ == "__main__":
    unittest.main()
