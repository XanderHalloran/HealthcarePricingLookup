# Independent cash-pay seed (Arizona)

`seed_providers.json` is the source of truth the app reads (`src/cashpay.py`); the CSV is
the same rows flattened for humans. Generated 2026-11-15 by `build_seed.py` (kept outside
this repo) from each provider's public price page, PDF, MDsave listing, or cash program.

Rules the app enforces when showing these rows:
- every price shows its source link and `date_checked`; when the source URL or notes carry
  their own document date (e.g. the AZ Advanced Imaging PDF uploaded Feb 2025) that is shown too
- `source_type: mdsave` rows are labeled "prepaid bundle", not cash
- `price_status: from_price` rows render as "from $X"; `call_for_price` rows render with no number
- providers are never merged or deduplicated by address (RadiologyAssist and SimonMed
  19th Avenue share 6707 N 19th Ave on purpose)
- ordering is by price, then data quality (exact code > typical code > family rate); no paid placement

To refresh: regenerate the JSON, drop it here, restart the app. Corrections from the review
queue (`tools/review_queue.py`) are applied by editing this file, never automatically.

Rows held back (2026-12-02 cleanup). `src/cashpay.py` recomputes this at every start and never shows these;
nothing is deleted, they stay in `seed_providers.json` with a `needs_review` list (snapshot written by
`python tools/flag_seed.py`) and in `load()["review"]`. Fix the row and it publishes on the next restart.
- `blank_code` / `free_text_code`: the CPT field is empty or has no CPT/HCPCS code in it (e.g. "varies").
  Membership fees (direct primary care) are not procedures and are exempt.
- `no_source` / `no_date`: no source URL (row or provider page) or no `date_checked`.
- `provider_no_address`: the provider has no street address and is not `virtual`. A provider left with no
  publishable row gets no listing and no profile.
- `virtual: true` (Saguaro Direct Care): telehealth across Arizona, shown as "Virtual / telehealth", exempt from the address rule.
- Membership prices show "per month" only when the source notes say monthly; otherwise "membership, see source".
- MDsave rows (`source_type: mdsave`) are "prepaid bundle". In `config/freestanding.yaml`, `price_kind: bundle`
  marks the MDsave-sourced facilities so the compare tables say "prepaid bundle" instead of "cash".
