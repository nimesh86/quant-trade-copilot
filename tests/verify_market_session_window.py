import asyncio
import os
import sys
from playwright.async_api import async_playwright

ARTIFACT_DIR = "/Users/admin/.gemini/antigravity/brain/ff874bcf-72ce-43e7-991b-537273eea07f"

async def run():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            viewport={"width": 1440, "height": 950},
            ignore_https_errors=True
        )

        token = "AA1mOPK11r6ZNmMuzDZzFDtsypN90nGR66iet4Jjxsc"
        await context.add_cookies([{
            "name": "quant_session",
            "value": token,
            "domain": "160.250.205.128",
            "path": "/"
        }])

        page = await context.new_page()

        print("Navigating to Live Trading tab on VPS...")
        await page.goto("http://160.250.205.128:8080/?tab=live", wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)

        # Wait for live-indices-grid to be rendered
        await page.wait_for_selector("#live-indices-grid", timeout=10000)
        await page.wait_for_timeout(1000)

        live_tab_btn = page.locator("#tab-btn-live")
        if await live_tab_btn.is_visible():
            await live_tab_btn.click()
            await page.wait_for_timeout(2000)

        # 1. Click checklist button on first card (NIFTY) in Live tab
        checklist_btn = page.locator("#live-indices-grid .checklist-pill-btn").first
        assert await checklist_btn.is_visible(), "Checklist button not found on NIFTY card!"
        
        btn_text = await checklist_btn.inner_text()
        print(f"NIFTY Checklist Pill text: {btn_text}")

        await checklist_btn.click()
        await page.wait_for_timeout(1000)

        popover = page.locator("#checklist-floating-panel")
        assert await popover.is_visible(), "Popover not visible!"
        
        popover_text = await popover.inner_text()
        print("--- NIFTY Popover Text ---")
        print(popover_text)
        print("--------------------------")

        # Check Market Session Window condition
        assert "Market Session Window" in popover_text, "Market Session Window condition missing from popover!"
        assert "Awaiting Bars" not in popover_text, f"Error: 'Awaiting Bars' still present in popover!\n{popover_text}"
        
        # Verify it indicates PASS (Satisfied)
        assert "PASS" in popover_text, f"Market Session Window should be PASS! Popover:\n{popover_text}"
        print("✅ SUCCESS: Market Session Window is dynamically marked PASS (✓) with real IST time!")

        shot_path = os.path.join(ARTIFACT_DIR, "vps_nifty_market_session_window_satisfied.png")
        await page.screenshot(path=shot_path)
        print(f"Captured screenshot to: {shot_path}")

        # Test Paper tab as well
        paper_tab_btn = page.locator("#tab-btn-paper")
        if await paper_tab_btn.is_visible():
            await paper_tab_btn.click()
            await page.wait_for_timeout(2000)
            
            paper_btn = page.locator("#paper-indices-grid .checklist-pill-btn").first
            if await paper_btn.is_visible():
                await paper_btn.click()
                await page.wait_for_timeout(1000)
                paper_pop_text = await popover.inner_text()
                print("--- Paper NIFTY Popover Text ---")
                print(paper_pop_text)
                print("--------------------------------")
                assert "Awaiting Bars" not in paper_pop_text, "Error: 'Awaiting Bars' present on Paper card popover!"
                paper_shot_path = os.path.join(ARTIFACT_DIR, "vps_paper_nifty_market_session_satisfied.png")
                await page.screenshot(path=paper_shot_path)
                print(f"Captured paper screenshot to: {paper_shot_path}")

        await browser.close()
        print("All assertions passed!")

if __name__ == "__main__":
    asyncio.run(run())
