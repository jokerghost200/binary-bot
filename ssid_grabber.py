"""Récupération automatique du SSID Pocket Option (via Chrome, ou Edge avec BOT_BROWSER=msedge).

1) Une seule fois, connexion manuelle (fenêtre Chrome visible) :
       python ssid_grabber.py --login
   Connecte-toi normalement (email, mot de passe, captcha). La session est
   gardée dans le dossier .po_profile (NE PAS le partager : il donne accès
   à ton compte). Ton mot de passe n'est jamais stocké par ce script.

2) Ensuite, récupération sans fenêtre (le bot le fait tout seul) :
       python ssid_grabber.py

Le script ouvre la plateforme DÉMO, intercepte le message WebSocket
42["auth",{"session":...,"isDemo":1,...}], l'écrit dans .env (PO_SSID=...)
puis ferme le navigateur tout de suite (deux connexions sur la même
session se gênent).
"""
import asyncio
import json
import os
import re
import sys

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

HERE = os.path.dirname(os.path.abspath(__file__))
PROFILE = os.path.join(HERE, ".po_profile")
ENV = os.path.join(HERE, ".env")
DEMO_URL = "https://pocketoption.com/en/cabinet/demo-quick-high-low/"
LOGIN_URL = "https://pocketoption.com/en/login/"
# Navigateur utilisé par le bot : "chrome" (défaut) ou "msedge"
BROWSER = os.getenv("BOT_BROWSER", "chrome").strip().lower()
BROWSER_NAME = "Edge" if BROWSER == "msedge" else "Chrome"


def _is_auth(payload) -> bool:
    if not isinstance(payload, str) or not payload.startswith('42["auth"'):
        return False
    try:
        data = json.loads(payload[2:])[1]
    except Exception:
        return False
    return isinstance(data, dict) and "session" in data and data.get("isDemo") == 1


def save_ssid(ssid: str) -> None:
    text = open(ENV, encoding="utf-8").read() if os.path.exists(ENV) else ""
    if re.search(r"(?m)^PO_SSID=", text):
        text = re.sub(r"(?m)^PO_SSID=.*$", lambda m: "PO_SSID=" + ssid, text)
    else:
        text += ("\n" if text and not text.endswith("\n") else "") + "PO_SSID=" + ssid + "\n"
    with open(ENV, "w", encoding="utf-8") as f:
        f.write(text)


async def grab(headless: bool = True, timeout: float = 60.0) -> str:
    """Retourne le SSID démo capturé. Lève RuntimeError si non connecté."""
    from playwright.async_api import async_playwright

    found: asyncio.Future = asyncio.get_running_loop().create_future()

    def on_ws(ws):
        def on_frame(payload):
            if _is_auth(payload) and not found.done():
                found.set_result(payload)
        ws.on("framesent", on_frame)

    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            PROFILE, channel=BROWSER, headless=headless,
            viewport={"width": 1280, "height": 800},
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            page.on("websocket", on_ws)
            if headless:
                await page.goto(DEMO_URL, wait_until="domcontentloaded", timeout=45000)
                if "/login" in page.url or "/register" in page.url:
                    raise RuntimeError(
                        "Pas connecté à Pocket Option : lance d'abord "
                        "`python ssid_grabber.py --login` et connecte-toi."
                    )
                return await asyncio.wait_for(found, timeout)
            # mode --login : l'utilisateur se connecte lui-même
            await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
            print(f"➡ Connecte-toi dans la fenêtre {BROWSER_NAME} (tu as 5 minutes).")
            print("  Une fois connecté, le script ouvre le compte démo et récupère le SSID.")
            deadline = asyncio.get_running_loop().time() + 300
            while asyncio.get_running_loop().time() < deadline and not found.done():
                await asyncio.sleep(2)
                if "/cabinet" in page.url and "demo" not in page.url:
                    await page.goto(DEMO_URL, wait_until="domcontentloaded", timeout=45000)
            if not found.done():
                raise RuntimeError("Délai dépassé : connexion non terminée.")
            return found.result()
        finally:
            await ctx.close()


async def refresh_ssid() -> str:
    """Utilisé par le bot : capture le SSID sans fenêtre et met à jour .env."""
    ssid = await grab(headless=True)
    save_ssid(ssid)
    return ssid


def main() -> None:
    login = "--login" in sys.argv
    try:
        ssid = asyncio.run(grab(headless=not login))
    except RuntimeError as e:
        print("❌", e)
        sys.exit(1)
    except asyncio.TimeoutError:
        print("❌ Aucun message d'authentification reçu. Réessaie, ou relance avec --login.")
        sys.exit(1)
    save_ssid(ssid)
    uid = json.loads(ssid[2:])[1].get("uid")
    print(f"✅ SSID démo récupéré (uid {uid}) et enregistré dans .env")


if __name__ == "__main__":
    main()
