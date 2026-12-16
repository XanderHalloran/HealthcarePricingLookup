"""Grab-and-ingest driver: read the hospital manifest, fetch each MRF (or use a
local file), run it through ingest. The "code grabbing the files and parsing"
end of the project.

    python src/pipeline.py                 # uses config/ defaults, writes data/ + reports/
    python src/pipeline.py --state AZ      # rebuild one state's partition (the weekly timer)
    python src/pipeline.py --state AZ --only ID,ID     # append hospitals that have NO rows yet
    python src/pipeline.py --state AZ --only ID --restore-from /old/data   # re-add old rows, no fetch

A hospital whose fetch or parse fails, or whose file yields 0 tracked codes, KEEPS its
previous rows: they are carried forward from the live partition into the rebuild, and
data/hospital_status.json records the date of its last good ingest so the site can say
"prices as of <date>". Before this, a failed fetch silently deleted the hospital from the
site (14 healthcare + 18 ortho hospitals in Dec 2026, while the run exited 0). Every run
now writes data/ingest-runs/<UTC time>-<scope>.json and EXITS 3 (ALERT_EXIT) when any
hospital was carried forward or is missing -- distinct from 1, a crash -- so the systemd unit
fails and its OnFailure= handler mails the summary (traqqit-infra: notify-failure@.service). A manifest entry with
`allow_empty: true` is a known, reviewed gap (e.g. a hospital that only publishes an old
chargemaster): when it has nothing to carry it is reported but does not fail the run.

ponytail: downloads are plain urllib (stdlib) — no requests/httpx dependency for
a GET-to-disk. Add retry/backoff or concurrency only when real multi-hundred-MB
hospital files make serial download the bottleneck.
"""
from __future__ import annotations

import datetime
import gzip
import json
import os
import shutil
import ssl
import sys
import urllib.error
import urllib.request
import zipfile

sys.path.insert(0, os.path.dirname(__file__))
import duckdb
import yaml

from ingest import PARQUET_COLUMNS, PAYER_COLUMNS, ingest_mrf

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/128.0 Safari/537.36")   # some WAFs 403 anything that says "compatible; ...bot"
SAFARI_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
             "Version/17.0 Safari/605.1.15")
# Raw MRFs larger than this are not kept between runs (disk is the constraint, not bandwidth).
RAW_CACHE_MAX = int(os.environ.get("RAW_CACHE_MAX_MB", "0")) * 1024 * 1024   # 0 = cache nothing (50 GB VPS)
# Trust anchors added ON TOP OF the system CA store; provenance and fingerprints are in the file.
EXTRA_ROOTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "certs", "extra-roots.pem")
_VERIFIED_CTX: list = []
ALERT_EXIT = 3   # finished, but some hospital is on carried-forward data or missing


def ssl_context(insecure: bool = False) -> ssl.SSLContext:
    """Verified TLS: the system CAs plus src/certs/extra-roots.pem (roots that MRF hosts chain to
    before Debian ships them; GoDaddy TLS Root CA - R1 for apps.para-hcfs.com). Hostname and
    chain checks stay on. Only a manifest entry's `insecure: true` (Alameda's broken chain)
    skips verification."""
    if insecure:
        return ssl._create_unverified_context()
    if not _VERIFIED_CTX:
        ctx = ssl.create_default_context()
        if os.path.exists(EXTRA_ROOTS):
            ctx.load_verify_locations(cafile=EXTRA_ROOTS)
        _VERIFIED_CTX.append(ctx)
    return _VERIFIED_CTX[0]


def fetch_mrf(url: str, dest: str, insecure: bool = False) -> str:
    """Download an MRF to dest, reusing the cached copy ONLY while the server says it
    is unchanged. Returns dest path.

    The cache is keyed on the validators the server gave us last time (stored in
    `<dest>.meta`): we send If-None-Match / If-Modified-Since, and a 304 means keep
    what we have. A plain "file exists → skip" would make the monthly refresh a no-op
    forever — it would re-ingest the same bytes and never see a republished MRF.

    Sends a browser User-Agent — several MRF hosts 403 the default urllib agent —
    follows redirects (Panacea-style), and streams to disk (constant memory).

    ponytail: hosts that return neither ETag nor Last-Modified (Panacea, PARA,
    Craneware) have nothing to revalidate against, so they re-download every run.
    That's the correct answer, just not the cheap one; add a size/checksum compare
    if their bandwidth ever becomes the problem.
    """
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    meta_path = dest + ".meta"
    headers = {"User-Agent": UA}
    cached = os.path.exists(dest) and os.path.exists(meta_path)
    if cached:
        try:
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError):
            meta, cached = {}, False       # unreadable sidecar → treat as no cache
        if meta.get("etag"):
            headers["If-None-Match"] = meta["etag"]
        if meta.get("last_modified"):
            headers["If-Modified-Since"] = meta["last_modified"]

    part = dest + ".part"
    ctx = ssl_context(insecure)          # verified unless the entry says insecure: true
    for ua in (UA, SAFARI_UA):
        req = urllib.request.Request(url, headers={**headers, "User-Agent": ua})
        try:
            with urllib.request.urlopen(req, timeout=300, context=ctx) as r:   # slow .ashx hosts; ponytail: no retry yet
                # A few hosts (UCLA, MemorialCare) force Content-Encoding: gzip even when not asked.
                body = gzip.GzipFile(fileobj=r) if r.headers.get("Content-Encoding") == "gzip" else r
                with open(part, "wb") as f:
                    shutil.copyfileobj(body, f)
                validators = {"etag": r.headers.get("ETag"),
                              "last_modified": r.headers.get("Last-Modified")}
            break
        except urllib.error.HTTPError as ex:
            if ex.code == 304 and cached:                          # unchanged — keep cache
                return dest
            if ex.code == 403 and ua is UA:                        # bonsecours.com 403s Chrome UAs, serves Safari
                continue
            raise
    # Only now swap in the new file, so a failed fetch leaves the good cache intact.
    os.replace(part, dest)
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(validators, f)
    return dest


def _zip_member(zip_path: str, hid: str) -> str:
    """Name of the largest .csv/.json inside a downloaded MRF zip (some hospitals ship
    their CMS file zipped). It is STREAMED, never extracted — a 1.8 GB zip can hold a
    43 GB CSV (University of Utah)."""
    with zipfile.ZipFile(zip_path) as z:
        names = [n for n in z.namelist() if n.lower().endswith((".csv", ".json"))]
        if not names:
            raise ValueError(f"{hid}: no CSV/JSON inside {zip_path}")
        return max(names, key=lambda n: z.getinfo(n).file_size)


def _resolve_source(entry: dict, raw_dir: str) -> str:
    if entry.get("file"):                            # off-box copy (bot-blocked host); zip -> (zip, member)
        path = os.path.join(ROOT, entry["file"])
        return (path, _zip_member(path, entry["id"])) if entry.get("unzip") else path
    if entry.get("url"):
        if entry.get("unzip"):                       # MRF delivered as a zip -> (zip, member)
            zpath = os.path.join(raw_dir, f"{entry['id']}.zip")
            fetch_mrf(entry["url"], zpath, entry.get("insecure", False))
            return zpath, _zip_member(zpath, entry["id"])
        ext = "json" if entry.get("format") == "json" else "csv"
        dest = os.path.join(raw_dir, f"{entry['id']}.{ext}")
        return fetch_mrf(entry["url"], dest, entry.get("insecure", False))
    raise ValueError(f"manifest entry {entry.get('id')} has neither 'file' nor 'url'")


def _fetch_and_ingest(e, raw_dir, allowlist, out_dir, report_dir, payer_dir):
    """Fetch (or open) one manifest entry's MRF and ingest it into out_dir/payer_dir."""
    src = _resolve_source(e, raw_dir)
    if isinstance(src, tuple):               # stream the member straight out of the zip
        zpath, member = src
        with zipfile.ZipFile(zpath) as z, z.open(member) as fh:
            s = ingest_mrf(member, e["id"], e["state"], allowlist, out_dir, report_dir, payer_dir, stream=fh)
        src = zpath
    else:
        s = ingest_mrf(src, e["id"], e["state"], allowlist, out_dir, report_dir, payer_dir)
    if e.get("url") and os.path.getsize(src) > RAW_CACHE_MAX:
        # Bound the raw cache on the shared box: big files are dropped after ingest
        # and simply re-downloaded next refresh (bandwidth is cheap, disk is not).
        for f in (src, src + ".meta"):
            if os.path.exists(f):
                os.remove(f)
    return s


# ---------- carry-forward: a failed hospital keeps its last good rows ----------

def _q(s: str) -> str:
    """SQL string literal (DuckDB COPY takes no bound parameters)."""
    return "'" + str(s).replace("\\", "/").replace("'", "''") + "'"


def _hospital_files(dataset: str, state: str, hid: str) -> list[str]:
    """Parquet files under <dataset>/state=XX holding hospital `hid`'s rows. Every ingest_mrf
    (and every carry) is its own COPY ... APPEND, so one file never mixes hospitals."""
    part = os.path.join(dataset, f"state={state}")
    if not os.path.isdir(part):
        return []
    con = duckdb.connect()
    try:
        return sorted(r[0] for r in con.execute(
            f"SELECT DISTINCT filename FROM read_parquet({_q(part + '/*/*.parquet')}, "
            f"hive_partitioning=false, filename=true) WHERE hospital_id = {_q(hid)}").fetchall())
    except duckdb.IOException:                       # partition exists but holds no files
        return []
    finally:
        con.close()


def _copy_rows(files: list[str], dest: str, columns: list[str]) -> int:
    """Append the rows in `files` (one hospital's, from another dataset dir) to dataset `dest`
    in the same state=/code= layout. Returns the number of rows copied."""
    if not files:
        return 0
    src = (f"read_parquet([{', '.join(_q(f) for f in files)}], hive_partitioning=true, "
           "hive_types={'state':'VARCHAR','code':'VARCHAR'})")
    os.makedirs(dest, exist_ok=True)
    con = duckdb.connect()
    try:
        n = con.execute(f"SELECT count(*) FROM {src}").fetchone()[0]
        con.execute(f"COPY (SELECT {', '.join(columns)} FROM {src}) TO {_q(dest)} "
                    "(FORMAT PARQUET, PARTITION_BY (state, code), APPEND)")
        return n
    finally:
        con.close()


def _files_date(files: list[str]) -> str:
    """UTC date the newest of these files was written: when the pipeline ingested them."""
    ts = max(os.path.getmtime(f) for f in files)
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d")


def _carry(hid, state, sources, dests):
    """Copy hospital `hid`'s rows from each source dataset to the matching dest dataset.
    sources/dests: {"rates": dir, "payers": dir or None}. Returns (rows, last_good_date|None)."""
    files = _hospital_files(sources["rates"], state, hid)
    if not files:
        return 0, None
    when = _files_date(files)
    rows = _copy_rows(files, dests["rates"], PARQUET_COLUMNS)
    if sources.get("payers") and dests.get("payers"):
        _copy_rows(_hospital_files(sources["payers"], state, hid), dests["payers"], PAYER_COLUMNS)
    return rows, when


def _load_status(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return dict(data.get("hospitals") or {}) if isinstance(data, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def run_manifest(manifest, allowlist, out_dir, report_dir, raw_dir, payer_dir=None,
                 only_state=None, only_ids=None, status_path=None, runs_dir=None,
                 restore_from=None):
    """Ingest the manifest (or one state / some ids of it). Returns a dict: summaries (ingest
    results), ok / carried / missing / empty_allowed / skipped (per-hospital outcomes),
    alert (True when anything was carried forward or is missing) and swapped."""
    started = datetime.datetime.now(datetime.timezone.utc)
    today = started.strftime("%Y-%m-%d")
    with open(manifest, encoding="utf-8") as f:
        all_hospitals = yaml.safe_load(f)["hospitals"]
    hospitals = all_hospitals
    # Rebuild semantics: ingest APPENDs to Parquet, so clear before re-running or a
    # re-run would double-count. Default = whole manifest, whole dataset wiped (idempotent
    # weekly refresh). `only_state` = rebuild just that state's hive partition
    # (data/.../state=XX) so adding a state doesn't re-parse every other one.
    # Build into a staging dir and swap in at the END, so the live app keeps serving the
    # previous dataset for the hours a multi-state ingest can take.
    if only_state:
        only_state = only_state.upper()
        hospitals = [h for h in hospitals if str(h["state"]).upper() == only_state]
    dirs = [d for d in (out_dir, payer_dir) if d]
    if only_ids:
        # Retry specific (previously FAILED, so absent) hospitals: append straight into the
        # live dataset, no wipe/swap. Re-running an id that already has rows would double it,
        # so those are skipped below.
        hospitals = [h for h in hospitals if h["id"] in only_ids]
        build = {d: d for d in dirs}
    else:
        build = {d: d + ".build" for d in dirs}
        for b in build.values():
            shutil.rmtree(b, ignore_errors=True)
    live = {"rates": out_dir, "payers": payer_dir}
    dest = {"rates": build[out_dir], "payers": build.get(payer_dir)}
    if restore_from:
        restore = {"rates": os.path.join(restore_from, os.path.basename(os.path.normpath(out_dir))),
                   "payers": payer_dir and os.path.join(restore_from, os.path.basename(os.path.normpath(payer_dir)))}
    prev = _load_status(status_path) if status_path else {}
    status = dict(prev)
    res = {"summaries": [], "ok": [], "carried": [], "missing": [], "empty_allowed": [], "skipped": []}
    carry_broke = False

    for e in hospitals:
        hid, st = e["id"], str(e["state"]).upper()
        last = (prev.get(hid) or {}).get("last_good")
        if only_ids and _hospital_files(out_dir, st, hid):
            print(f"  {hid:16s} SKIPPED: already has rows in the live dataset; --only appends, so it "
                  f"would double them (refresh it with --state {st})")
            res["skipped"].append(hid)
            continue
        s, err = None, ""
        if restore_from:
            err = f"restored from {restore_from}"
        else:
            try:
                s = _fetch_and_ingest(e, raw_dir, allowlist, build[out_dir], report_dir, build.get(payer_dir))
                res["summaries"].append(s)
                print(f"  {e['id']:16s} {s['state']}  kept={s['codes_kept']:4d} codes  "
                      f"dropped={s['dropped_total']:7d}")
            except Exception as ex:   # one bad hospital URL must not abort the rest
                err = f"{type(ex).__name__}: {str(ex)[:200]}"
                print(f"  {e.get('id','?'):16s} FAILED: {err[:80]}")
        if s and s["codes_kept"] > 0:
            status[hid] = {"state": st, "status": "ok", "last_good": today, "codes": s["codes_kept"],
                           "checked": today}
            res["ok"].append(hid)
            continue
        err = err or "the file has none of the tracked codes (kept=0)"
        # Keep the last good rows: from the live partition on a rebuild, from the given
        # snapshot on --restore-from. (A plain --only retry has nothing to carry: its
        # hospitals have no live rows, or they were skipped above.)
        rows, when, broke = 0, None, False
        if restore_from or not only_ids:
            try:
                rows, when = _carry(hid, st, restore if restore_from else live, dest)
            except Exception as ex:
                carry_broke = broke = True
                err = f"{err}; carry-forward failed: {type(ex).__name__}: {str(ex)[:120]}"
        if rows:
            # A carried hospital keeps the date of its last GOOD ingest, not of the carry.
            last_good = (last if (last and not restore_from) else when)
            status[hid] = {"state": st, "status": "carried", "last_good": last_good, "codes": rows,
                           "checked": today, "error": err}
            res["carried"].append({"id": hid, "state": st, "last_good": last_good, "codes": rows, "error": err})
            print(f"  {hid:16s} CARRIED FORWARD: kept {rows} codes, prices as of {last_good}")
        elif e.get("allow_empty") and not broke:
            status[hid] = {"state": st, "status": "empty", "last_good": last, "codes": 0,
                           "checked": today, "error": err}
            res["empty_allowed"].append(hid)
        else:
            status[hid] = {"state": st, "status": "missing", "last_good": last, "codes": 0,
                           "checked": today, "error": err}
            res["missing"].append({"id": hid, "state": st, "last_good": last, "error": err})
            print(f"  {hid:16s} MISSING: no earlier rows to carry forward")

    # swap: whole dataset, or one state partition. Never when a carry broke: then the
    # previous partition stays live whole, rather than losing that hospital.
    swapped = not only_ids and not carry_broke
    for d, b in build.items():
        if not swapped:
            break
        if only_state:
            part = f"state={only_state}"
            shutil.rmtree(os.path.join(d, part), ignore_errors=True)
            if os.path.isdir(os.path.join(b, part)):
                os.makedirs(d, exist_ok=True)
                shutil.move(os.path.join(b, part), os.path.join(d, part))
        elif os.path.isdir(b):
            shutil.rmtree(d, ignore_errors=True)
            os.replace(b, d)
        shutil.rmtree(b, ignore_errors=True)
    if carry_broke and not only_ids:
        for b in build.values():
            shutil.rmtree(b, ignore_errors=True)
    if only_ids and (res["ok"] or res["carried"]):
        # Appends land inside existing state=/code= dirs, which leaves the dataset dirs' own mtime
        # alone; readers that key caches on it (the app's per-hospital stats) would stay stale.
        for d in dirs:
            if os.path.isdir(d):
                os.utime(d, None)

    res["alert"] = bool(res["carried"] or res["missing"])
    res["swapped"] = swapped
    if status_path and (swapped or only_ids):
        known = {h["id"] for h in all_hospitals}      # drop ids that left the manifest
        _write_json(status_path, {"updated": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                  "hospitals": {k: v for k, v in status.items() if k in known}})
    scope = (only_state or "ALL") + ("-only" if only_ids else "") + ("-restore" if restore_from else "")
    run = {"started": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
           "finished": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "profile": os.path.basename(os.path.dirname(os.path.abspath(manifest))), "scope": scope,
           "hospitals": len(hospitals), "ok": len(res["ok"]), "carried": res["carried"],
           "missing": res["missing"], "empty_allowed": res["empty_allowed"], "skipped": res["skipped"],
           "swapped": swapped, "alert": res["alert"]}
    if runs_dir:
        _write_json(os.path.join(runs_dir, f"{started:%Y-%m-%dT%H%M%SZ}-{scope}.json"), run)
    # One greppable block for the journal (the failure e-mail quotes it).
    print(f"=== SUMMARY {run['profile']} {scope}: {len(res['ok'])} ok, {len(res['carried'])} carried forward, "
          f"{len(res['missing'])} missing, {len(res['empty_allowed'])} known-empty, {len(res['skipped'])} skipped"
          + ("" if swapped or only_ids else " -- NOT SWAPPED, previous data kept"))
    for c in res["carried"]:
        print(f"  ALERT carried forward: {c['id']} ({c['state']}) prices as of {c['last_good']} -- {c['error'][:150]}")
    for m in res["missing"]:
        print(f"  ALERT missing: {m['id']} ({m['state']}) last good {m['last_good'] or 'never'} -- {m['error'][:150]}")
    if res["empty_allowed"]:
        print(f"  known-empty (allow_empty in the manifest): {', '.join(res['empty_allowed'])}")
    return res


def main(argv=None):
    """python src/pipeline.py [--state XX] [--only ID,ID,...] [--restore-from DATA_DIR]
    (no flag = full rebuild). Exit ALERT_EXIT (3) when any hospital was carried forward or is
    missing; an uncaught crash still exits 1."""
    argv = sys.argv[1:] if argv is None else argv

    def opt(name):
        return argv[argv.index(name) + 1] if name in argv else None

    cfg = os.path.join(ROOT, os.environ.get("APP_CONFIG", "config"))   # config | config-ortho
    ids = set(opt("--only").split(",")) if opt("--only") else None
    restore = opt("--restore-from")
    if restore and not ids:
        sys.exit("--restore-from needs --only ID,ID: it re-adds those hospitals' rows from an older "
                 "data dir (one holding hospital_rates/ and payer_rates/)")
    data = os.path.join(ROOT, "data")
    res = run_manifest(
        manifest=os.path.join(cfg, "hospitals.yaml"),
        allowlist=os.path.join(cfg, "allowlist.yaml"),
        out_dir=os.path.join(data, "hospital_rates"),
        report_dir=os.path.join(ROOT, "reports"),
        raw_dir=os.path.join(data, "raw"),
        payer_dir=os.path.join(data, "payer_rates"),
        only_state=opt("--state"), only_ids=ids,
        status_path=os.path.join(data, "hospital_status.json"),
        runs_dir=os.path.join(data, "ingest-runs"),
        restore_from=restore,
    )
    return ALERT_EXIT if res["alert"] else 0


if __name__ == "__main__":
    sys.exit(main())
