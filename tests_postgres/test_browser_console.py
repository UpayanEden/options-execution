"""Headless Chromium over a pipe. Every page and asset is served by the Flask test client."""
import os
from urllib.parse import urlsplit
import pytest
from test_accounts import account,browser


@pytest.mark.parametrize("width",[1280,390])
def test_real_browser_account_journey(browser,account,width):
    from playwright.sync_api import sync_playwright
    client=browser("a")
    with sync_playwright() as pw:
        chrome=pw.chromium.launch(executable_path=os.getenv("DESK_CHROME","/usr/bin/google-chrome"),
                  args=["--disable-background-networking","--disable-dev-shm-usage","--no-sandbox"])
        page=chrome.new_page(viewport={"width":width,"height":850})
        def serve(route):
            req=route.request
            url=urlsplit(req.url)
            assert url.hostname=="desk.invalid"
            headers={"Content-Type":req.headers.get("content-type","application/x-www-form-urlencoded")}
            path=url.path+("?"+url.query if url.query else "")
            response=client.open(path,method=req.method,data=req.post_data_buffer,headers=headers)
            route.fulfill(status=response.status_code,headers={k:v for k,v in response.headers if k.lower() in ("location","content-type")},
                          body=response.get_data())
        page.route("**/*",serve)
        def visit(section):
            page.goto(f"https://desk.invalid/desk/{account}/{section}",wait_until="networkidle")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        visit("iron-condor")
        page.get_by_label("Stock symbols, separated by commas").fill("DEMO")
        page.get_by_role("button",name="Create instance").click()
        page.get_by_text("Saved.",exact=True).wait_for()
        visit("runners")
        page.get_by_role("button",name="Start",exact=True).click()
        page.get_by_role("button",name="Stop new entries").click()
        page.get_by_role("button",name="Start",exact=True).wait_for()
        visit("lab")
        assert page.get_by_role("button",name="Run backtest").is_disabled()
        visit("go-live")
        assert page.get_by_role("button",name="Confirm live strategies").is_disabled()
        page.get_by_role("button",name="Stop all new live trades").click()
        page.get_by_role("heading",name="Desk",exact=True).wait_for()
        visit("orders")
        assert page.get_by_text("No matching records",exact=False).is_visible()
        chrome.close()
