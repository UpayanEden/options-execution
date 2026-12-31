import os
import secrets
import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard_v2"))


@pytest.fixture
def browser(monkeypatch):
    from app import create_app
    for name, value in {
        "SESSION_SECRET": secrets.token_hex(32), "FIREBASE_PROJECT_ID": "demo",
        "FIREBASE_APP_ID": "demo", "FIREBASE_AUTH_DOMAIN": "localhost",
        "FIREBASE_API_KEY": "demo", "ALLOWED_EMAILS": "a@example.org,b@example.org,c@example.org,r@example.org",
    }.items():
        monkeypatch.setenv(name, value)
    app = create_app()
    app.testing = True

    def login(subject):
        client = app.test_client()
        with client.session_transaction() as identity:
            identity.update(project="demo", sub=subject, email=subject+"@example.org",
                            logout_token=secrets.token_urlsafe(24))
        return client
    return login


def form(client, **data):
    with client.session_transaction() as identity:
        return dict(csrf=identity["logout_token"], **data)


@pytest.fixture
def account():
    # Synthetic identities. Simulate already verified account ownership.
    name = "DEMO" + secrets.token_hex(4).upper()
    with psycopg.connect(os.environ["DESK_TEST_ADMIN"]) as db:
        db.execute("INSERT INTO desk_v2.accounts(client_id,credentials) VALUES (%s,%s)", (name,b""))
        db.execute("INSERT INTO desk_v2.memberships(client_id,subject,role) VALUES (%s,'demo/a','full'),(%s,'demo/r','read')", (name,name))
    return name


def test_known_identifier_never_grants_access(browser, account):
    client = browser("c")
    app = client.application
    # Exercise every account-scoped route, including future additions.
    for rule in app.url_map.iter_rules():
        if not {"client", "client_id"}.intersection(rule.arguments):
            continue
        values = {key: {"client": account, "client_id": account, "strategy": "butterfly",
                        "page":"orders", "view":"positions"}.get(key,"DEMO") for key in rule.arguments}
        with app.test_request_context():
            from flask import url_for
            path = url_for(rule.endpoint, **values)
        for method in sorted(rule.methods & {"GET", "POST", "PATCH", "DELETE"}):
            response = client.open(path, method=method, data=form(client))
            assert response.status_code == 404, (rule.endpoint, method, response.status_code)
    assert account.encode() not in client.get("/accounts").data


def test_two_members_and_viewer_share_selections(browser, account):
    owner, other, viewer = browser("a"), browser("b"), browser("r")
    assert owner.post(f"/accounts/{account}/people/invite",
                      data=form(owner, email="b@example.org",role="full")).status_code == 303
    assert other.post(f"/accounts/{account}/people/accept", data=form(other)).status_code == 303
    path = f"/stocks/{account}/workspace-toggle"
    payload = dict(strategy="butterfly",symbol="DEMO",state="enabled",version="0")
    assert owner.post(path, data=form(owner, **payload), headers={"Accept":"application/json"}).status_code == 200
    assert viewer.post(path, data=form(viewer, **payload)).status_code == 403
    disabled = dict(payload,state="disabled",version="1")
    assert other.post(path, data=form(other, **disabled), headers={"Accept":"application/json"}).status_code == 200
    assert owner.post(path, data=form(owner, **disabled, **{}) | {"state":"enabled"},
                      headers={"Accept":"application/json"}).status_code == 409
    with psycopg.connect(os.environ["DESK_TEST_ADMIN"]) as db:
        actors = db.execute("SELECT DISTINCT actor FROM desk_v2.change_history WHERE client_id=%s AND entity='strategy_stock'", (account,)).fetchall()
        assert set(actors) >= {("demo/a",),("demo/b",)}


def test_member_pages_use_migrated_account_storage(browser, account):
    client=browser("a")
    for path in ["/accounts",f"/?account={account}&strategy=butterfly",f"/stocks/{account}",
                 f"/monitor/{account}/orders",f"/accounts/{account}/people"]:
        response=client.get(path)
        assert response.status_code==200,(path,response.status_code)


def test_invitation_is_recipient_bound_single_use_and_csrf_checked(browser, account):
    owner,recipient,other=browser("a"),browser("b"),browser("c")
    path=f"/accounts/{account}/people/invite"
    assert owner.post(path,data={"role":"full","email":"b@example.org"}).status_code==403
    assert owner.post(path,data=form(owner,email="b@example.org",role="read")).status_code==303
    accept=f"/accounts/{account}/people/accept"
    assert other.post(accept,data=form(other)).status_code==404
    assert recipient.post(accept,data=form(recipient)).status_code==303
    assert recipient.post(accept,data=form(recipient)).status_code==404
    assert recipient.post(path,data=form(recipient,email="c@example.org",role="full")).status_code==403


def test_account_signup_requires_matching_kite_proof_and_rejects_replay(browser, monkeypatch):
    from cryptography.fernet import Fernet
    from urllib.parse import parse_qs,urlsplit
    import account_access
    client=browser("c")
    client.application.config["BROKER_KEY"]=Fernet.generate_key().decode()
    account_id="DEMO"+secrets.token_hex(4).upper()

    class FakeSessionExchange:
        api_key="demo-app"
        authenticated_as="DEMOOTHER"
        count=0

        def login_url(self):
            return "https://example.invalid/sign-in?demo=1"

        def generate_session(self, *args, **kwargs):
            self.count+=1
            return dict(user_id=self.authenticated_as,api_key=self.api_key,access_token=secrets.token_urlsafe(16))

    exchange=FakeSessionExchange()
    monkeypatch.setattr(account_access,"kite_client",lambda row:(exchange,None))

    def start():
        response=client.post("/accounts",data=form(client,client_id=account_id,api_key=exchange.api_key,api_secret=secrets.token_urlsafe(20)))
        assert response.status_code==303
        return parse_qs(parse_qs(urlsplit(response.location).query)["redirect_params"][0])["state"][0]

    def finish(challenge):
        return client.get("/accounts/zerodha/callback",query_string=dict(state=challenge,status="success",request_token=secrets.token_urlsafe(12)))

    first=start()
    assert client.get(f"/accounts/{account_id}/people").status_code==404
    finish(first)
    assert client.get(f"/accounts/{account_id}/people").status_code==404
    exchange.authenticated_as=account_id
    finish(first)
    assert exchange.count==1
    finish(start())
    assert client.get(f"/accounts/{account_id}/people").status_code==200
    with psycopg.connect(os.environ["DESK_TEST_ADMIN"]) as db:
        generation,author,sealed=db.execute("SELECT generation,renewed_by,token FROM desk_v2.accounts WHERE client_id=%s",(account_id,)).fetchone()
        assert (generation,author)==(1,"demo/c")
        assert Fernet(client.application.config["BROKER_KEY"]).decrypt(sealed)
    confirmation=client.post(f"/accounts/{account_id}/connect",data=form(client))
    assert confirmation.status_code==200 and b"demo/c" in confirmation.data


def test_condor_analysis_is_account_scoped_and_separate_from_runners(browser, account):
    import csv
    from io import StringIO

    with psycopg.connect(os.environ["DESK_TEST_ADMIN"]) as db:
        db.execute("""INSERT INTO desk_v2.condor_candidates
            (client_id, ordinal, symbol, stock_name, priority, lots, lot_month,
             original_distance, put_distance, call_distance, switch_pct, premium_floor_pct)
            VALUES (%s,1,'TESTEQ','Synthetic equity',1,6,'2026-11-01',4,4.5,4.5,1,30)""", (account,))
    path = f"/desk/{account}/lab"
    for person in ("a", "r"):
        member = browser(person)
        assert b"Synthetic equity" in member.get(path).data
        response = member.get(path + "/condor-candidates.csv")
        assert response.status_code == 200
        exported, = csv.DictReader(StringIO(response.get_data(as_text=True)))
        assert exported["symbol"] == "TESTEQ"
        assert exported["put_distance"] == exported["call_distance"] == "4.5"
        assert exported["lots"] == "6"
    outsider = browser("c")
    assert outsider.get(path).status_code == 404
    assert outsider.get(path + "/condor-candidates.csv").status_code == 404
    with psycopg.connect(os.environ["DESK_TEST_ADMIN"]) as db:
        assert db.execute("SELECT count(*) FROM desk_v2.instances WHERE client_id=%s", (account,)).fetchone() == (0,)


def test_old_token_retry_cannot_deliver_after_handover(browser, account, monkeypatch):
    import runner_session
    from pgstore import digest
    client=browser("a")
    client.application.config.update(RUNNER_KITE_KEY_HASH="test-key-binding",RUNNER_CLIENT_HASH=digest(account))
    with psycopg.connect(os.environ["DESK_TEST_ADMIN"]) as db:
        db.execute("INSERT INTO desk_v2.mode_settings(client_id,v1_fenced) VALUES (%s,now())",(account,))
        db.execute("INSERT INTO desk_v2.runner_session_pending VALUES('account',%s)",(account,))
    def forbidden(*args):
        pytest.fail("Retired V1 transport was contacted")
    monkeypatch.setattr(runner_session,"send_session",forbidden)
    with client.application.test_request_context():
        from flask import session
        session.update(project="demo",sub="a",email="a@example.org",logout_token=secrets.token_urlsafe(24))
        assert "V2" in runner_session.deliver_pending(account)
