"""Read-only business API backed by data/*.json."""
import json
import re
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

DATA = Path(__file__).resolve().parent.parent / "data"
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

router = APIRouter(prefix="/api")


def _load(name: str):
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def _check_customer(cid: str) -> None:
    if _load("customer.json")["customer_id"] != cid:
        raise HTTPException(404, "Unknown customer")


@router.get("/customers/{cid}")
def get_customer(cid: str):
    _check_customer(cid)
    return _load("customer.json")


@router.get("/customers/{cid}/subscriptions")
def get_subscriptions(cid: str):
    _check_customer(cid)
    return _load("subscriptions.json")


@router.get("/customers/{cid}/invoices")
def get_invoice_totals(cid: str):
    _check_customer(cid)
    inv = _load("invoices.json")
    return {
        "customer_id": inv["customer_id"],
        "currency": inv["currency"],
        "invoices": [{"month": i["month"], "total": i["total"]} for i in inv["invoices"]],
    }


@router.get("/customers/{cid}/invoices/{month}")
def get_invoice_details(cid: str, month: str):
    _check_customer(cid)
    if not MONTH_RE.match(month):
        raise HTTPException(400, "Month must be YYYY-MM")
    inv = _load("invoices.json")
    for i in inv["invoices"]:
        if i["month"] == month:
            return {"customer_id": inv["customer_id"], "currency": inv["currency"],
                    "month": month, "total": i["total"], "items": i["items"]}
    raise HTTPException(404, "Invoice not found")


@router.get("/procedures/{intent}")
def get_procedure(intent: str):
    proc = _load(f"{intent}.json") if intent == "unexpected_charge" else None
    if not proc:
        raise HTTPException(404, "Unknown procedure")
    return {"intent": proc["intent"], "checklist": proc["checklist"],
            "document_url": f"/api/procedures/{intent}/document"}


@router.get("/procedures/{intent}/document")
def get_procedure_document(intent: str):
    if intent != "unexpected_charge":
        raise HTTPException(404, "Unknown procedure")
    text = (DATA / "unexpected_charge_procedure.md").read_text(encoding="utf-8")
    return PlainTextResponse(text, media_type="text/markdown")
