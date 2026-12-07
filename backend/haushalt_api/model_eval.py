"""Which model reads the receipts well enough for less money? Reads confirmed
receipts again with each model and compares the answers with what a person
confirmed. Runs in the API container, where the photos and the API key are:

    podman compose -f deployment/compose.yaml exec api python -m haushalt_api.model_eval
    podman compose -f deployment/compose.yaml exec api python -m haushalt_api.model_eval --run

Without --run it only lists the chosen receipts and estimates the cost; with
--run every receipt is sent once to every model (billed by Anthropic). Nothing
is written to the database. The output names receipt ids and field results,
no article texts.

The confirmed data is the reference: where the reading model made a mistake
that nobody corrected, the comparison counts the other models as wrong there.
"""

import argparse
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from . import receipts, tenancy
from .db import Category, Receipt, SessionLocal, init_db
from .extraction import ClaudeExtractor, ExtractedReceipt, ExtractionError
from .text import normalize_store

MODELS = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]
# US$ per million input / output tokens (list prices, November 2026)
PRICES = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
}
# rough tokens of one receipt for the estimate: (input, output)
TYPICAL = (4_500, 3_000)
FIELDS = ["store", "date", "total", "items", "tse"]


@dataclass
class Score:
    """Per model: how many receipts got each field right, tokens, time."""

    receipts: int = 0
    errors: int = 0
    right: Counter = field(default_factory=Counter)
    # receipts on which a field could be checked (tse only when printed)
    checked: Counter = field(default_factory=Counter)
    complete: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0


def grade(truth: Receipt, read: ExtractedReceipt) -> dict[str, bool]:
    """Field by field against the confirmed receipt. items: the same paid
    amounts (and discounts) per line, in any order. store and tse are only
    checked where the confirmed receipt has one."""
    result = {
        "date": read.purchased_on == truth.purchased_on,
        "total": read.total_cents == truth.total_cents,
        "items": Counter((i.total_cents, i.discount_cents) for i in read.items)
        == Counter((i.total_cents, i.discount_cents) for i in truth.items),
    }
    if truth.store is not None:
        result["store"] = normalize_store(read.store_name) == truth.store.normalized
    if truth.tse_transaction:
        result["tse"] = read.tse_transaction == truth.tse_transaction
    return result


def choose(session, limit: int) -> list[Receipt]:
    """The newest confirmed receipts that still have their file, taken in turns
    per store so one shop does not fill the sample."""
    candidates = session.scalars(
        select(Receipt)
        .where(Receipt.status == "confirmed", Receipt.file_deleted_at.is_(None))
        .options(selectinload(Receipt.items), selectinload(Receipt.store))
        .order_by(Receipt.purchased_on.desc(), Receipt.id.desc())
    ).all()
    by_store: dict = defaultdict(list)
    for receipt in candidates:
        if receipts.receipt_path(receipt).exists():
            by_store[receipt.store_id].append(receipt)
    chosen: list[Receipt] = []
    while len(chosen) < limit and any(by_store.values()):
        for queue in by_store.values():
            if queue and len(chosen) < limit:
                chosen.append(queue.pop(0))
    return chosen


def cost(model: str, input_tokens: float, output_tokens: float) -> float:
    price_in, price_out = PRICES.get(model, (0.0, 0.0))
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000


def run(session, chosen: list[Receipt], models: list[str], make_extractor=ClaudeExtractor, out=print) -> dict[str, Score]:
    category_keys = list(session.scalars(select(Category.key)))
    scores = {model: Score() for model in models}
    for receipt in chosen:
        data = receipts.receipt_path(receipt).read_bytes()
        cells = []
        for model in models:
            score, extractor = scores[model], make_extractor(model=model)
            score.receipts += 1
            started = time.monotonic()
            try:
                read = extractor.extract(data, receipt.media_type, category_keys)
            except ExtractionError as exc:
                score.errors += 1
                cells.append(f"{model}: error ({exc})")
                continue
            finally:
                score.seconds += time.monotonic() - started
            if extractor.last_usage:
                score.input_tokens += extractor.last_usage[0]
                score.output_tokens += extractor.last_usage[1]
            result = grade(receipt, read)
            for name, ok in result.items():
                score.checked[name] += 1
                score.right[name] += ok
            score.complete += all(result.values())
            wrong = [name for name, ok in result.items() if not ok]
            cells.append(f"{model}: {'ok' if not wrong else 'wrong ' + ','.join(wrong)}")
        out(f"receipt {receipt.id} ({len(receipt.items)} lines): " + " | ".join(cells))
    return scores


def report(scores: dict[str, Score], out=print) -> None:
    out("")
    out(f"{'model':<20} {'complete':>9} " + " ".join(f"{f:>7}" for f in FIELDS) + f" {'errors':>6} {'$/receipt':>10} {'s/receipt':>9}")
    for model, s in scores.items():
        done = s.receipts - s.errors
        fields = " ".join(f"{(s.right[f] / s.checked[f] * 100 if s.checked[f] else 0):>6.0f}%" for f in FIELDS)
        per = cost(model, s.input_tokens, s.output_tokens) / done if done else 0.0
        out(f"{model:<20} {(s.complete / s.receipts * 100 if s.receipts else 0):>8.0f}% {fields} {s.errors:>6} "
            f"{per:>10.4f} {(s.seconds / s.receipts if s.receipts else 0):>9.1f}")
    out("complete = every checked field right; items = the same paid amounts and discounts per line;")
    out("store and tse only where the confirmed receipt has one. Cost from the measured tokens and list prices.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m haushalt_api.model_eval", description=__doc__.split("\n\n")[0])
    parser.add_argument("--limit", type=int, default=25, help="how many receipts (default 25)")
    parser.add_argument("--models", default=",".join(MODELS), help="comma-separated model ids")
    parser.add_argument("--run", action="store_true", help="really send the receipts (billed); without it: estimate only")
    args = parser.parse_args(argv)
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    if args.limit < 1 or not models:
        parser.error("need at least one receipt and one model")

    init_db()
    # every household's confirmed receipts: run by whoever runs the installation
    with tenancy.unscoped(SessionLocal()) as session:
        chosen = choose(session, args.limit)
        if not chosen:
            print("no confirmed receipts with their photo or PDF", file=sys.stderr)
            return 1
        stores = len({r.store_id for r in chosen})
        print(f"{len(chosen)} confirmed receipts from {stores} stores: " + ", ".join(str(r.id) for r in chosen))
        if not args.run:
            for model in models:
                low, high = (cost(model, TYPICAL[0] * f, TYPICAL[1] * f) * len(chosen) for f in (0.5, 2))
                print(f"estimate {model}: {low:.2f}-{high:.2f} $")
            print("nothing sent; add --run to read them with every model (billed)")
            return 0
        report(run(session, chosen, models))
    return 0


if __name__ == "__main__":
    sys.exit(main())
