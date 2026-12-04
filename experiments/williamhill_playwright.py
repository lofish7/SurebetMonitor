"""
Prova de concepte per a William Hill Espanya amb Playwright.

Objectiu:
- Navegar a William Hill Espanya
- Esperar que es carregui el JavaScript
- Accedir a window.__SERVER_DATA__
- Determinar si conté dades reals o només configuració
"""

import asyncio
from pathlib import Path
from playwright.async_api import async_playwright
import json


async def test_williamhill_server_data():
    """Provar si window.__SERVER_DATA__ conté dades reals a William Hill Espanya."""

    print("=" * 80)
    print("PROVA: William Hill Espanya - window.__SERVER_DATA__")
    print("=" * 80)

    async with async_playwright() as p:
        # Llançar navegador (no headless per veure el que passa)
        browser = await p.chromium.launch(headless=False)
        context = await browser.new_context(
            viewport={'width': 1920, 'height': 1080},
            user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        )
        page = await context.new_page()

        print("\n1. Navegant a William Hill Espanya...")
        url = "https://www.williamhill.es"

        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            print(f"   URL carregada: {url}")
            if response:
                print(f"   Estat HTTP: {response.status}")
            else:
                print(f"   Estat HTTP: No response object (pot ser redirecció)")

            # Esperar que es carregui el JavaScript
            print("\n2. Esperant que es carregui el JavaScript...")
            await page.wait_for_timeout(3000)
        except Exception as e:
            print(f"   ❌ Error carregant pàgina: {e}")
            print("\n   Intentant amb wait_until='load'...")
            response = await page.goto(url, wait_until="load", timeout=60000)
            if response:
                print(f"   Estat HTTP: {response.status}")
            await page.wait_for_timeout(3000)

        # Intentar accedir a window.__SERVER_DATA__
        print("\n3. Intentant accedir a window.__SERVER_DATA__...")

        server_data = await page.evaluate("() => window.__SERVER_DATA__")

        if server_data is None:
            print("   ❌ window.__SERVER_DATA__ és NULL")
            print("\n   Intentant trobar dades amb altres noms...")
            await page.wait_for_timeout(2000)

            # Buscar altres variables globals que continguin dades
            all_globals = await page.evaluate("() => Object.getOwnPropertyNames(window)")
            print(f"   Variables globals trobades: {len(all_globals)}")

            # Buscar variables que continguin 'data' o 'server'
            data_vars = [v for v in all_globals if 'data' in v.lower() or 'server' in v.lower() or '__' in v]
            print(f"   Variables candidates: {data_vars[:10]}")

            if data_vars:
                print("\n   Provant les candidates...")
                for var_name in data_vars[:5]:
                    try:
                        var_value = await page.evaluate(f"() => window['{var_name}']")
                        if var_value and isinstance(var_value, (dict, list)):
                            print(f"   ✓ {var_name}: {type(var_value).__name__} amb {len(str(var_value))} caràcters")
                    except:
                        pass
        else:
            print(f"   ✓ window.__SERVER_DATA__ trobada")
            print(f"   Tipus: {type(server_data).__name__}")
            print(f"   Mida: {len(str(server_data))} caràcters")

            # Mostrar estructura bàsica
            if isinstance(server_data, dict):
                print(f"\n   Clau principals: {list(server_data.keys())[:10]}")

                # Buscar claus relacionades amb esdeveniments/quotes
                event_keys = [k for k in server_data.keys() if 'event' in k.lower() or 'match' in k.lower() or 'odds' in k.lower() or 'market' in k.lower()]
                if event_keys:
                    print(f"\n   ✓ Trobades claus relacionades amb esdeveniments: {event_keys}")

                    for key in event_keys[:3]:
                        value = server_data[key]
                        print(f"\n   {key}:")
                        print(f"     Tipus: {type(value).__name__}")
                        if isinstance(value, (dict, list)):
                            print(f"     Mida: {len(str(value))} caràcters")
                            if isinstance(value, dict):
                                print(f"     Sub-claus: {list(value.keys())[:5]}")
                            if isinstance(value, list) and len(value) > 0:
                                print(f"     Primer element: {type(value[0]).__name__}")
                                if isinstance(value[0], dict):
                                    print(f"     Primer element claus: {list(value[0].keys())[:10]}")
            elif isinstance(server_data, list):
                print(f"\n   ✓ És una llista amb {len(server_data)} elements")
                if len(server_data) > 0:
                    print(f"   Primer element: {type(server_data[0]).__name__}")
                    if isinstance(server_data[0], dict):
                        print(f"   Primer element claus: {list(server_data[0].keys())[:10]}")

        # Capture screenshot
        print("\n4. Capturant screenshot per inspeccionar manualment...")
        capture_dir = Path(__file__).resolve().parents[1] / "data" / "captures"
        capture_dir.mkdir(parents=True, exist_ok=True)
        screenshot_path = capture_dir / "williamhill_initial.png"
        await page.screenshot(path=screenshot_path, full_page=True)
        print(f"   Screenshot guardat a: {screenshot_path}")

        # Mostrar un fragment de les dades si n'hi ha
        if server_data and isinstance(server_data, (dict, list)):
            print("\n5. Mostrant fragment de dades (primer 500 caràcters)...")
            data_str = str(server_data)[:500]
            print(f"   {data_str}...")

        print("\n" + "=" * 80)
        print("Prova completada. Pots inspeccionar el screenshot manualment.")
        print("=" * 80)

        # No tancar el navegador per permetre inspecció manual
        # await browser.close()


if __name__ == "__main__":
    asyncio.run(test_williamhill_server_data())
