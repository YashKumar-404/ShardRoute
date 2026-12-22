"""Optional browser smoke test. Requires Python Playwright and Chromium."""
import json
import os
import subprocess
import tempfile
import time
import urllib.request as web

from playwright.sync_api import sync_playwright, expect


def check(browser):
    page = browser.new_page(viewport={"width": 1280, "height": 960})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda msg: print(msg.text) if msg.type == "error" else None)
    page.goto("http://127.0.0.1:8090/")
    expect(page.locator("#run")).to_be_enabled()
    expect(page.locator("#status")).to_contain_text("4 / 4 online")
    page.screenshot(path="build/ready.png", full_page=True)
    page.locator("#duration").select_option("10")
    page.get_by_text("Start Load Test").click()
    expect(page.locator("#phase")).to_have_text("Running", timeout=9000)
    expect(page.locator("#rps")).not_to_have_text("—")
    expect(page.locator("#latency polyline")).to_have_count(3)
    expect(page.locator("#traffic polyline")).to_have_count(3)
    expect(page.locator("#benchNodes tr")).to_have_count(4)
    before = page.locator("#elapsed").inner_text()
    page.reload()
    expect(page.locator("#phase")).to_have_text("Running")
    expect(page.locator("#elapsed")).not_to_have_text(before)
    print("Live", page.locator("#metrics").inner_text())
    page.screenshot(path="build/running.png", full_page=True)
    page.get_by_text("Stop test").click()
    expect(page.locator("#phase")).to_have_text("Stopped")
    page.locator("#mode").select_option("sliding")
    page.get_by_text("Start Load Test").click()
    expect(page.locator("#phase")).to_have_text("Running", timeout=9000)
    page.locator("#demoTab").click()
    page.get_by_text("Burst × 10").click()
    expect(page.locator("#result")).to_contain_text("5 allowed · 5 limited")
    expect(page.locator("#allowed")).to_have_text("5")
    page.locator("#benchTab").click()
    expect(page.locator("#save")).to_be_visible(timeout=18000)
    with page.expect_download() as download:
        page.locator("#save").click()
    report = json.loads(download.value.path().read_text())
    assert report["phase"] == "complete" and report["policy"] == "sliding"
    assert len(report["samples"]) == 10 and report["report"]["reconciled"]
    print("Report", report["report"]["rps"], report["report"]["passed"])
    expect(page.locator("#rps")).to_have_text(f'{report["report"]["rps"]:,.0f}')
    page.screenshot(path="build/complete.png", full_page=True)
    for width in (970, 765, 640, 375, 320):
        page.set_viewport_size({"width": width, "height": 858})
        page.wait_for_timeout(150)
        page.screenshot(path=f"build/mobile-{width}.png", full_page=True)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
    assert not errors, errors
    page.close()
    print("Browser checks passed")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as live, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM"), headless=True,
                                     args=["--disable-gpu"])
        app = subprocess.Popen(["python3", "demo.py"], env=dict(os.environ, SR_LIVE_DIR=live))
        try:
            for i in range(100):
                if app.poll() is not None:
                    raise RuntimeError("Demo startup failed")
                try:
                    with web.urlopen("http://127.0.0.1:8090/", timeout=1):
                        break
                except OSError:
                    time.sleep(.05)
            check(browser)
        finally:
            app.terminate()
            app.wait(timeout=10)
            browser.close()
