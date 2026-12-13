"""Seed rows that aren't publishable are held back (never deleted); memberships/virtual/bundles are labeled."""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import cashpay  # noqa: E402


def _row(name, cpt, price=100, notes="", src="https://x.test/p", date="2026-11-15"):
    q = {"procedure_name": name, "cpt": cpt, "cash_price": price, "price_status": "published",
         "price_notes": notes, "source_url": src, "date_checked": date}
    return q


def _load(providers):
    d = tempfile.mkdtemp()
    p = os.path.join(d, "s.json")
    with open(p, "w") as f:
        json.dump({"providers": providers}, f)
    return cashpay.load(p)


def _prov(name, rows, **kw):
    base = {"provider_name": name, "type": "independent_imaging", "city": "Phoenix", "state": "AZ",
            "address": "1 Main St", "zip": "85001", "metro": "Phoenix", "price_page_url": "https://x.test/p",
            "source_type": "provider_site", "procedures": rows}
    base.update(kw)
    return base


def test_codes_source_date_and_address_hold_rows_but_keep_them():
    d = _load([
        _prov("Good", [_row("MRI knee", "73721"), _row("blank", ""), _row("free text", "varies"),
                       _row("nodate", "73721", date=""), _row("nosrc", "73721", src="")], price_page_url=""),
        _prov("No address", [_row("MRI knee", "73721")], address=""),
    ])
    assert [r["name"] for r in d["rows"]] == ["MRI knee"] and d["rows"][0]["provider"]["name"] == "Good"
    why = {r["name"]: r["needs_review"] for r in d["review"]}
    assert why["blank"] == ["blank_code"] and why["free text"] == ["free_text_code"]
    assert why["nodate"] == ["no_date"] and why["nosrc"] == ["no_source"]
    assert why["MRI knee"] == ["provider_no_address"]
    assert "no-address" not in " ".join(d["by_slug"]) and len(d["providers"]) == 1
    assert [p["name"] for p in d["review_providers"]] == ["No address"]


def test_membership_per_month_only_when_source_says_monthly():
    prov = _prov("DPC", [
        _row("Adult membership", "", 100, "Monthly. Includes visits."),
        _row("Single membership, paid annually", "", 1500, "Annual. Includes visits."),
        _row("Plan", "", 90, "Billed somehow."),
        _row("Annual membership", "", 1100, "Monthly ($1,320/year) equivalent shown elsewhere."),
    ], type="direct_primary_care")
    d = _load([prov])
    by = {r["name"]: r["price_suffix"] for r in d["rows"]}
    assert by["Adult membership"] == "per month"
    assert by["Single membership, paid annually"] == "membership, see source"
    assert by["Plan"] == "membership, see source"
    assert by["Annual membership"] == "per month"          # notes (first period word) beat the name


def test_virtual_provider_is_not_hidden_for_lacking_an_address():
    d = _load([_prov("Tele DPC", [_row("Membership", "", 109, "Monthly.")], type="direct_primary_care",
                     address="", virtual=True, city="Virtual / telehealth")])
    p = d["providers"][0]
    assert p["virtual"] and p["place"] == "Virtual / telehealth" and not d["review"]


def test_shipped_seed_keeps_every_row_and_flags_the_held_ones():
    path = os.path.join(os.path.dirname(__file__), "..", "config", "cashpay", "seed_providers.json")
    raw = json.load(open(path, encoding="utf-8"))
    n = sum(len(p["procedures"]) for p in raw["providers"])
    d = cashpay.load(path)
    assert len(d["rows"]) + len(d["review"]) == n == 200
    flagged = sum(1 for p in raw["providers"] for q in p["procedures"] if q.get("needs_review"))
    assert flagged == len(d["review"])
    assert all(r["provider"]["address"] or r["provider"]["virtual"] for r in d["rows"])
    sag = [p for p in d["providers"] if p["name"].startswith("Saguaro")][0]
    assert sag["virtual"] and sag["city"] != "Lake Havasu City"
