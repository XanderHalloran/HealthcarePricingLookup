"""Build src/geo/us_ip_states.bin from DB-IP City Lite (no API key).

    python tools/build_ip_states.py

Downloads the monthly IP-to-city CSVs published by sapics/ip-location-db (the
DB-IP Lite redistribution, CC BY 4.0) and keeps only US ranges, coalesced to
state. The app never downloads this at runtime. Re-run when you want a fresher
table; commit the .bin it writes.

Attribution required on pages that use the result:
<a href="https://db-ip.com/">IP Geolocation by DB-IP</a>
"""
from __future__ import annotations

import csv
import gzip
import io
import os
import sys
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import iploc  # noqa: E402

V4_URL = "https://github.com/sapics/ip-location-db/releases/download/latest/dbip-city-ipv4-num.csv.gz"
V6_URL = "https://github.com/sapics/ip-location-db/releases/download/latest/dbip-city-ipv6-num.csv.gz"
OUT = iploc.DEFAULT_PATH

# state1 in the city CSV is the region name. DC shows up under a few spellings.
NAMES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "district of columbia": "DC",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID", "illinois": "IL",
    "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY", "louisiana": "LA",
    "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR",
    "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC", "south dakota": "SD",
    "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA",
    "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
    "washington, d.c.": "DC", "washington dc": "DC", "washington d.c.": "DC", "d.c.": "DC",
}
CODES = set(NAMES.values())


def _code(name):
    name = (name or "").strip()
    if not name:
        return None
    if len(name) == 2 and name.upper() in CODES:
        return name.upper()
    return NAMES.get(name.lower())


def _download(url):
    print(f"fetch {url}", flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "healthcare-price-tool/ip-states"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def _rows(blob, label):
    """US (start, end, code) from one gzipped numeric city CSV. Unknown regions are counted, not kept."""
    out, unknown = [], {}
    with gzip.GzipFile(fileobj=io.BytesIO(blob)) as gz:
        # The numeric dumps have no header: start,end,country,state1,...
        for row in csv.reader(io.TextIOWrapper(gz, encoding="utf-8", newline="")):
            if len(row) < 4 or row[2] != "US":
                continue
            code = _code(row[3])
            if not code:
                unknown[row[3]] = unknown.get(row[3], 0) + 1
                continue
            try:
                start, end = int(row[0]), int(row[1])
            except ValueError:
                continue
            if end < start:
                continue
            out.append((start, end, code))
    out.sort()
    if unknown:
        print(f"  {label}: skipped unknown regions {unknown}", flush=True)
    print(f"  {label}: {len(out):,} US ranges before coalesce", flush=True)
    return out


def _coalesce(rows):
    merged = []
    for start, end, code in rows:
        if merged and merged[-1][2] == code and start <= merged[-1][1] + 1:
            prev = merged[-1]
            merged[-1] = (prev[0], max(prev[1], end), code)
        else:
            merged.append((start, end, code))
    return merged


def main():
    v4 = _coalesce(_rows(_download(V4_URL), "ipv4"))
    v6 = _coalesce(_rows(_download(V6_URL), "ipv6"))
    print(f"coalesced ipv4 {len(v4):,}  ipv6 {len(v6):,}", flush=True)
    plain = OUT[:-3] if OUT.endswith(".gz") else OUT + ".plain"
    iploc.write_db(plain, v4, v6)
    with open(plain, "rb") as src, gzip.open(OUT, "wb", compresslevel=9) as dst:
        dst.write(src.read())
    os.remove(plain)
    print(f"wrote {OUT} ({os.path.getsize(OUT):,} bytes)", flush=True)


if __name__ == "__main__":
    main()
