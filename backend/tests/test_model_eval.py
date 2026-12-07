"""The model comparison CLI: chooses confirmed receipts with their file,
grades each model's reading against the confirmed data, estimates without
--run and sends nothing then."""

import copy

from haushalt_api import model_eval, tenancy
from haushalt_api.db import SessionLocal
from haushalt_api.extraction import ExtractionError, FakeExtractor
from test_receipts import upload


def confirmed(client, auth, png, marker: bytes) -> int:
    [r] = upload(client, auth, png + marker).json()
    assert client.post(f"/api/v1/receipts/{r['id']}/confirm", headers=auth).status_code == 200
    return r["id"]


class Stub:
    """Reads like the fake reader; per model it can break one thing."""

    def __init__(self, model):
        self.model = model
        self.last_usage = None

    def extract(self, data, media_type, category_keys):
        if self.model == "broken":
            raise ExtractionError("model declined")
        read = FakeExtractor().extract(data, media_type, category_keys)
        self.last_usage = (4000, 2000)
        if self.model == "sloppy":
            read = copy.deepcopy(read)
            read.total_cents += 1
            read.items[0].total_cents += 10
        return read


def test_grades_each_model_against_the_confirmed_receipt(client, auth, png):
    ids = [confirmed(client, auth, png, b"a"), confirmed(client, auth, png, b"b")]
    # a draft does not count
    upload(client, auth, png + b"draft")
    lines = []
    with tenancy.unscoped(SessionLocal()) as session:
        chosen = model_eval.choose(session, 10)
        assert sorted(r.id for r in chosen) == sorted(ids)
        scores = model_eval.run(session, chosen, ["exact", "sloppy", "broken"], make_extractor=Stub, out=lines.append)
    exact, sloppy, broken = scores["exact"], scores["sloppy"], scores["broken"]
    assert (exact.receipts, exact.complete, exact.right["total"], exact.right["items"]) == (2, 2, 2, 2)
    assert (sloppy.complete, sloppy.right["total"], sloppy.right["items"], sloppy.right["store"]) == (0, 0, 0, 2)
    assert (broken.errors, broken.complete) == (2, 0)
    assert exact.input_tokens == 8000 and exact.output_tokens == 4000
    assert any("sloppy: wrong total,items" in line for line in lines)
    # no article texts in the output
    assert not any("Bananen" in line for line in lines)
    model_eval.report(scores, out=lines.append)
    table = "\n".join(lines)
    assert "exact" in table and "100%" in table


def test_estimate_only_without_run(client, auth, png, capsys, monkeypatch):
    confirmed(client, auth, png, b"c")
    sent = []
    monkeypatch.setattr(model_eval, "run", lambda *a, **k: sent.append(1))
    assert model_eval.main(["--limit", "5", "--models", "claude-opus-5-5,claude-haiku-5-5"]) == 0
    out = capsys.readouterr().out
    assert "1 confirmed receipts from 1 stores" in out
    assert "estimate claude-opus-5-5:" in out and "estimate claude-haiku-5-5:" in out
    assert "nothing sent" in out and sent == []


def test_nothing_to_compare(capsys):
    assert model_eval.main([]) == 1
    assert "no confirmed receipts" in capsys.readouterr().err


def test_cost_uses_list_prices():
    assert model_eval.cost("claude-opus-5-5", 1_000_000, 1_000_000) == 24.0
    assert model_eval.cost("claude-haiku-5-5", 4000, 2000) == (4000 * 0.10 + 2000 * 0.50) / 1_000_000


def test_store_and_tse_only_checked_where_confirmed(client, auth, png):
    rid = confirmed(client, auth, png, b"d")
    with tenancy.unscoped(SessionLocal()) as session:
        [receipt] = model_eval.choose(session, 1)
        assert receipt.id == rid
        read = Stub("exact").extract(png + b"d", "image/png", [])
        assert set(model_eval.grade(receipt, read)) == {"store", "date", "total", "items"}
        # a confirmed receipt without a store: the field cannot be checked, so it does not fail
        receipt.store = None
        read.store_name = "Irgendwo"
        result = model_eval.grade(receipt, read)
        assert "store" not in result and all(result.values())
        receipt.tse_transaction = "123"
        read.tse_transaction = "999"
        assert model_eval.grade(receipt, read)["tse"] is False
        session.rollback()
