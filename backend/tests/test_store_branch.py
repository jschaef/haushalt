"""Store branch (Jochen, 2026-12-09): the branch number and town or district
printed on a receipt are read with it, can be corrected, show next to the
store on the purchases page and are read on request for older receipts."""

from datetime import date, timedelta

from haushalt_api import extraction, tenancy
from haushalt_api.db import Receipt, SessionLocal
from test_purchases import purchases, receipt
from test_receipts import upload

TODAY = date.today()


def forget_branches(**only):
    """Receipts as read before migration 0007."""
    with SessionLocal() as session, tenancy.unscoped(session):
        for r in session.query(Receipt):
            if not only or r.id in only["ids"]:
                r.branch_number = r.branch_location = None
        session.commit()


def test_branch_is_read_and_can_be_corrected(client, auth, png):
    [r] = upload(client, auth, png).json()
    assert (r["branch_number"], r["branch_location"]) == ("1234", "Köln-Ehrenfeld")
    patched = client.patch(f"/api/v1/receipts/{r['id']}", headers=auth,
                           json={"branch_number": " 0815 ", "branch_location": "Bonn  Beuel"}).json()
    assert (patched["branch_number"], patched["branch_location"]) == ("0815", "Bonn Beuel")
    # a patch without the fields keeps them
    kept = client.patch(f"/api/v1/receipts/{r['id']}", headers=auth, json={"total_cents": 100}).json()
    assert kept["branch_location"] == "Bonn Beuel"
    # cleared on purpose
    cleared = client.patch(f"/api/v1/receipts/{r['id']}", headers=auth, json={"branch_location": ""}).json()
    assert cleared["branch_location"] == "" and cleared["branch_number"] == "0815"
    too_long = client.patch(f"/api/v1/receipts/{r['id']}", headers=auth, json={"branch_location": "x" * 65})
    assert too_long.status_code == 422


def test_purchases_show_the_branch_next_to_the_store(client, auth, png):
    a = receipt(client, auth, png, "OBI", TODAY - timedelta(days=3), [("Wandfarbe 10l", 1, "piece", 4999, "household")])
    b = receipt(client, auth, png, "OBI", TODAY - timedelta(days=2), [("Wandfarbe 10l", 1, "piece", 5499, "household")])
    client.patch(f"/api/v1/receipts/{a}", headers=auth, json={"branch_location": "", "branch_number": "4711"})
    client.patch(f"/api/v1/receipts/{b}", headers=auth, json={"branch_location": "Bonn-Beuel"})
    [paint] = purchases(client, auth)["products"]
    # the location, else the number; the store filter stays per chain
    assert paint["stores"] == ["OBI · #4711", "OBI · Bonn-Beuel"]
    lines = client.get("/api/v1/purchases/lines", headers=auth, params={"key": paint["key"], "range": "30d"}).json()
    assert [(line["store_name"], line["branch"]) for line in lines] == [("OBI", "Bonn-Beuel"), ("OBI", "#4711")]
    [change] = client.get("/api/v1/purchases/prices", headers=auth, params={"range": "30d"}).json()["changes"]
    assert change["store_name"] == "OBI" and change["branch"] == "Bonn-Beuel"
    assert [h["branch"] for h in change["history"]] == ["Bonn-Beuel", "#4711"]
    # without a branch only the store
    client.patch(f"/api/v1/receipts/{a}", headers=auth, json={"branch_number": ""})
    assert purchases(client, auth)["products"][0]["stores"] == ["OBI", "OBI · Bonn-Beuel"]


def test_older_receipts_are_read_for_their_branch_once(client, auth, png):
    ids = [receipt(client, auth, png, store, TODAY - timedelta(days=i), [("Brot", 1, "piece", 199, "groceries")])
           for i, store in enumerate(["LIDL", "REWE", "HIT", "dm"])]
    draft = receipt(client, auth, png, "ALDI", TODAY, [("Brot", 1, "piece", 199, "groceries")], confirm=False)
    forget_branches()
    assert purchases(client, auth)["unread_branches"] == 4  # drafts are left out
    first = client.post("/api/v1/purchases/branches", headers=auth).json()
    assert first == {"read": 3, "remaining": 1}
    assert client.post("/api/v1/purchases/branches", headers=auth).json() == {"read": 1, "remaining": 0}
    assert client.post("/api/v1/purchases/branches", headers=auth).json() == {"read": 0, "remaining": 0}
    for rid in ids:
        r = client.get(f"/api/v1/receipts/{rid}", headers=auth).json()
        assert (r["branch_number"], r["branch_location"]) == ("1234", "Köln-Ehrenfeld")
    assert client.get(f"/api/v1/receipts/{draft}", headers=auth).json()["branch_number"] == ""


def test_unreadable_files_are_not_asked_again(client, auth, png, monkeypatch):
    rid = receipt(client, auth, png, "LIDL", TODAY, [("Brot", 1, "piece", 199, "groceries")])
    forget_branches()

    def refuses(self, data, media_type):
        raise extraction.ExtractionError("The model declined to read this file")

    monkeypatch.setattr(extraction.FakeExtractor, "read_branch", refuses)
    assert client.post("/api/v1/purchases/branches", headers=auth).json() == {"read": 1, "remaining": 0}
    assert client.get(f"/api/v1/receipts/{rid}", headers=auth).json()["branch_number"] == ""


def test_an_outage_keeps_the_receipts_waiting(client, auth, png, monkeypatch):
    receipt(client, auth, png, "LIDL", TODAY, [("Brot", 1, "piece", 199, "groceries")])
    forget_branches()

    def down(self, data, media_type):
        raise extraction.ExtractionUnavailable("Anthropic API not reachable")

    monkeypatch.setattr(extraction.FakeExtractor, "read_branch", down)
    response = client.post("/api/v1/purchases/branches", headers=auth)
    assert response.status_code == 502
    assert purchases(client, auth)["unread_branches"] == 1


def test_parse_and_prompt():
    assert extraction.parse_result({**extraction.FAKE_RECEIPT, "branch_number": None, "branch_location": " Köln "}).branch_location == "Köln"
    assert extraction.parse_branch({"branch_number": "x" * 40, "branch_location": None}) == ("x" * 32, "")
    schema = extraction.receipt_schema(["groceries"])
    assert {"branch_number", "branch_location"} <= set(schema["required"])
    assert "branch_number" in extraction.PROMPT and "compare_name" in extraction.PROMPT


def test_login_needed(client):
    assert client.post("/api/v1/purchases/branches").status_code == 401

