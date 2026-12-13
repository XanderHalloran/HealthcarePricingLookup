"""Stamp `needs_review` onto config/cashpay/seed_providers.json and print a summary.

The app already hides these rows at load time (src/cashpay.py) and recomputes the reasons every
start, so the flags written here are a human-readable snapshot, not an input. Nothing is deleted.
Idempotent: `python tools/flag_seed.py` twice changes nothing the second time.
"""
import collections
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))
import cashpay  # noqa: E402

PATH = os.path.join(HERE, "..", "config", "cashpay", "seed_providers.json")


def main(path=PATH):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    reasons = collections.Counter()
    rows_held = provs_held = 0
    for p in data["providers"]:
        p.pop("needs_review", None)
        # Saguaro Direct Care is virtual-first (telehealth across AZ); Lake Havasu City was only its mailing base.
        if p["provider_name"].startswith("Saguaro Direct Care"):
            if not p.get("virtual"):
                p["virtual"] = True
                p["city"] = "Virtual / telehealth"
                p["address"] = ""
                p["notes"] = (p.get("notes") or "") + " Virtual-first; no clinic visit address. Primary location listed as Lake Havasu City; site also markets Phoenix, Tucson, and Tempe."
        no_addr = not p.get("virtual") and not (p.get("address") or "").strip()
        if no_addr:
            p["needs_review"] = ["no_address"]
            provs_held += 1
        for q in p.get("procedures", []):
            q.pop("needs_review", None)
            why = cashpay.review_reasons_for_row(q, p.get("price_page_url"), p.get("type"))
            if no_addr:
                why.append("provider_no_address")
            if why:
                q["needs_review"] = why
                rows_held += 1
                reasons.update(why)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    print(f"rows held for review: {rows_held}; providers held for review: {provs_held}")
    for k, v in sorted(reasons.items()):
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
