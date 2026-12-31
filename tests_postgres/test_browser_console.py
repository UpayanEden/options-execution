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


def test_live_checks_refresh_preserves_selection(browser, account):
    import psycopg
    from uuid import uuid4
    from playwright.sync_api import expect, sync_playwright

    owner = browser("a")
    path = f"/desk/{account}/go-live"
    assert browser("c").get(path + "/checks").status_code == 404
    with psycopg.connect(os.environ["DESK_TEST_ADMIN"]) as db:
        db.execute("INSERT INTO desk_v2.mode_settings(client_id,min_paper_days) VALUES(%s,0)", (account,))
        db.execute("""INSERT INTO desk_v2.instances(id,client_id,strategy,enabled,symbols)
                   VALUES(%s,%s,'iron_condor',true,ARRAY['DEMO'])""", (uuid4(), account))
    assert not owner.get(path + "/checks").json["checks"]["Recent broker reconciliation"]
    assert not browser("r").get(path + "/checks").json["member_can_confirm"]

    with sync_playwright() as pw:
        chrome = pw.chromium.launch(executable_path=os.getenv("DESK_CHROME","/usr/bin/google-chrome"),
                                    args=["--no-sandbox","--disable-background-networking","--disable-dev-shm-usage"])
        page = chrome.new_page()
        fresh = False
        def serve(route):
            req = route.request
            url = urlsplit(req.url)
            assert req.method == "GET" and url.hostname == "desk.invalid"
            response = owner.get(url.path)
            if url.path.endswith("/go-live/checks"):
                payload = response.json
                # Simulate just the browser response. No live server flag or account mode changes.
                payload["checks"] = {key: fresh or key != "Recent broker reconciliation" for key in payload["checks"]}
                route.fulfill(json=payload)
            else:
                route.fulfill(status=response.status_code,content_type=response.content_type,body=response.data)
        page.route("**/*",serve)
        page.goto("https://desk.invalid" + path,wait_until="networkidle")
        selection = page.get_by_role("checkbox",name="Iron Condor · DEMO",exact=False)
        selection.check()
        confirm = page.get_by_role("button",name="Confirm live strategies")
        expect(confirm).to_be_disabled()
        fresh = True
        expect(confirm).to_be_enabled(timeout=10000)
        expect(selection).to_be_checked()
        fresh = False
        expect(confirm).to_be_disabled(timeout=10000)
        expect(selection).to_be_checked()
        chrome.close()
