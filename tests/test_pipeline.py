"""Pipeline carry-forward, run status and exit code. pytest OR `python tests/test_pipeline.py`.

The bug this guards (Dec 2026): a per-state rebuild DELETED every hospital whose fetch failed
(14 healthcare + 18 ortho hospitals vanished from the sites) and the run still exited 0. Now a
failed or empty hospital keeps its previous rows, its last good date is recorded, and the run
reports it and exits 1. Uses `file:` manifest entries, so nothing touches the network.
"""
import json
import os
import shutil
import ssl
import sys
import tempfile
import time

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "src"))
FIX = os.path.join(HERE, "fixtures")

import duckdb  # noqa: E402
import pipeline  # noqa: E402
from ingest import rates_source  # noqa: E402

EMPTY_CSV = """hospital_name,last_updated_on,version,hospital_location,hospital_address,license_number|MA
Empty Hospital,2024-01-01,3.0.0,Main,"1 Main St, Boston, MA 02118",LIC-3
description,code|1,code|1|type,setting,standard_charge|gross,standard_charge|discounted_cash,payer_name,plan_name,standard_charge|negotiated_dollar,standard_charge|min,standard_charge|max
Some unlisted boutique service,12345,CPT,outpatient,500,200,Aetna,PPO,150,100,300
"""


class Env:
    """A throwaway project root: config/, data/, reports/, and per-hospital MRF files."""

    def __init__(self, tmp):
        self.root = tmp
        self.cfg = os.path.join(tmp, "config")
        self.data = os.path.join(tmp, "data")
        os.makedirs(self.cfg)
        os.makedirs(os.path.join(tmp, "mrf"))
        shutil.copy(os.path.join(FIX, "allowlist_test.yaml"), os.path.join(self.cfg, "allowlist.yaml"))
        shutil.copy(os.path.join(FIX, "mrf_clean.csv"), os.path.join(tmp, "mrf", "H1.csv"))
        shutil.copy(os.path.join(FIX, "mrf_clean.csv"), os.path.join(tmp, "mrf", "H2.csv"))
        with open(os.path.join(tmp, "mrf", "H3.csv"), "w", encoding="utf-8") as f:
            f.write(EMPTY_CSV)

    def manifest(self, *entries):
        lines = ["hospitals:"]
        for hid, extra in entries:
            lines.append(f"  - {{ id: {hid}, name: \"{hid} Hospital\", state: MA, file: mrf/{hid}.csv{extra} }}")
        with open(os.path.join(self.cfg, "hospitals.yaml"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    def run(self, **kw):
        old, pipeline.ROOT = pipeline.ROOT, self.root     # `file:` entries resolve against ROOT
        try:
            return pipeline.run_manifest(
                manifest=os.path.join(self.cfg, "hospitals.yaml"),
                allowlist=os.path.join(self.cfg, "allowlist.yaml"),
                out_dir=os.path.join(self.data, "hospital_rates"),
                report_dir=os.path.join(self.root, "reports"),
                raw_dir=os.path.join(self.data, "raw"),
                payer_dir=os.path.join(self.data, "payer_rates"),
                status_path=os.path.join(self.data, "hospital_status.json"),
                runs_dir=os.path.join(self.data, "ingest-runs"), **kw)
        finally:
            pipeline.ROOT = old

    def rows(self, dataset="hospital_rates"):
        con = duckdb.connect()
        try:
            return dict(con.execute(f"SELECT hospital_id, count(*) FROM {rates_source(os.path.join(self.data, dataset))} "
                                    "GROUP BY 1").fetchall())
        finally:
            con.close()

    def status(self):
        with open(os.path.join(self.data, "hospital_status.json"), encoding="utf-8") as f:
            return json.load(f)["hospitals"]


def test_failed_hospital_keeps_its_rows_and_last_good_date():
    with tempfile.TemporaryDirectory() as tmp:
        env = Env(tmp)
        env.manifest(("H1", ""), ("H2", ""))
        res = env.run(only_state="MA")
        assert not res["alert"] and sorted(res["ok"]) == ["H1", "H2"]
        assert env.rows() == {"H1": 2, "H2": 2}
        payers_before = env.rows("payer_rates")["H2"]
        st = env.status()
        assert st["H2"]["status"] == "ok" and st["H2"]["codes"] == 2

        # Pretend H2's last good ingest was in November, then break its file.
        path = os.path.join(env.data, "hospital_status.json")
        data = json.load(open(path, encoding="utf-8"))
        data["hospitals"]["H2"]["last_good"] = "2026-11-09"
        json.dump(data, open(path, "w", encoding="utf-8"))
        os.remove(os.path.join(tmp, "mrf", "H2.csv"))

        res = env.run(only_state="MA")
        assert res["alert"] and res["ok"] == ["H1"]
        assert [c["id"] for c in res["carried"]] == ["H2"] and res["carried"][0]["last_good"] == "2026-11-09"
        assert env.rows() == {"H1": 2, "H2": 2}                  # still on the site, not doubled
        assert env.rows("payer_rates")["H2"] == payers_before     # insurer rates carried too
        st = env.status()
        assert st["H2"]["status"] == "carried" and st["H2"]["last_good"] == "2026-11-09"
        assert "FileNotFoundError" in st["H2"]["error"]

        res = env.run(only_state="MA")                           # still broken next week
        assert env.rows() == {"H1": 2, "H2": 2}
        assert env.status()["H2"]["last_good"] == "2026-11-09"

        runs = sorted(os.listdir(os.path.join(env.data, "ingest-runs")))
        assert runs and all(r.endswith("-MA.json") for r in runs)
        last = json.load(open(os.path.join(env.data, "ingest-runs", runs[-1]), encoding="utf-8"))
        assert last["alert"] and last["carried"][0]["id"] == "H2"


def test_first_carry_without_status_uses_the_files_date():
    with tempfile.TemporaryDirectory() as tmp:
        env = Env(tmp)
        env.manifest(("H1", ""), ("H2", ""))
        env.run(only_state="MA")
        os.remove(os.path.join(env.data, "hospital_status.json"))        # deployed before any status existed
        nov9 = time.mktime((2026, 11, 9, 12, 0, 0, 0, 0, 0))
        for f in pipeline._hospital_files(os.path.join(env.data, "hospital_rates"), "MA", "H2"):
            os.utime(f, (nov9, nov9))
        os.remove(os.path.join(tmp, "mrf", "H2.csv"))
        res = env.run(only_state="MA")
        assert res["carried"][0]["last_good"] == "2026-11-09"


def test_zero_codes_carries_or_reports_and_allow_empty_does_not_alert():
    with tempfile.TemporaryDirectory() as tmp:
        env = Env(tmp)
        env.manifest(("H1", ""), ("H3", ""))
        res = env.run(only_state="MA")                            # H3 never had rows: missing, alert
        assert res["alert"] and [m["id"] for m in res["missing"]] == ["H3"]
        assert env.status()["H3"]["status"] == "missing"

        env.manifest(("H1", ""), ("H3", ", allow_empty: true"))  # a reviewed, known gap
        res = env.run(only_state="MA")
        assert not res["alert"] and res["empty_allowed"] == ["H3"]

        # A hospital that HAD rows and now parses to 0 codes is carried, allow_empty or not.
        env.manifest(("H1", ""), ("H2", ", allow_empty: true"))
        env.run(only_state="MA")
        with open(os.path.join(tmp, "mrf", "H2.csv"), "w", encoding="utf-8") as f:
            f.write(EMPTY_CSV)
        res = env.run(only_state="MA")
        assert res["alert"] and res["carried"][0]["id"] == "H2" and env.rows()["H2"] == 2


def test_only_never_doubles_and_restore_from_readds_old_rows():
    with tempfile.TemporaryDirectory() as tmp:
        env = Env(tmp)
        env.manifest(("H1", ""), ("H2", ""))
        env.run(only_state="MA")
        snap = os.path.join(tmp, "snapshot")
        shutil.copytree(env.data, snap)
        nov9 = time.mktime((2026, 11, 9, 12, 0, 0, 0, 0, 0))
        for ds in ("hospital_rates", "payer_rates"):
            for f in pipeline._hospital_files(os.path.join(snap, ds), "MA", "H2"):
                os.utime(f, (nov9, nov9))
            for f in pipeline._hospital_files(os.path.join(env.data, ds), "MA", "H2"):
                os.remove(f)                                      # the old pipeline dropped H2
        assert env.rows() == {"H1": 2}

        res = env.run(only_state="MA", only_ids={"H1"})           # H1 is live: appending would double it
        assert res["skipped"] == ["H1"] and env.rows()["H1"] == 2 and not res["alert"]

        for ds in ("hospital_rates", "payer_rates"):                  # an old dataset-dir mtime...
            os.utime(os.path.join(env.data, ds), (nov9, nov9))
        res = env.run(only_state="MA", only_ids={"H2"}, restore_from=snap)
        assert env.rows() == {"H1": 2, "H2": 2} and env.rows("payer_rates")["H2"] > 0
        for ds in ("hospital_rates", "payer_rates"):                  # ...is bumped, so mtime-keyed caches see it
            assert os.path.getmtime(os.path.join(env.data, ds)) > nov9 + 86400
        assert res["carried"][0]["last_good"] == "2026-11-09" and res["alert"]
        assert env.status()["H2"]["status"] == "carried"

        res = env.run(only_state="MA", only_ids={"H2"}, restore_from=snap)   # idempotent
        assert res["skipped"] == ["H2"] and env.rows()["H2"] == 2

        res = env.run(only_state="MA")                            # next good rebuild clears the flag
        assert not res["alert"] and env.status()["H2"]["status"] == "ok"


def test_main_exits_nonzero_when_a_hospital_is_carried_or_missing():
    with tempfile.TemporaryDirectory() as tmp:
        env = Env(tmp)
        env.manifest(("H1", ""), ("H2", ""))
        old, pipeline.ROOT = pipeline.ROOT, tmp
        try:
            assert pipeline.main(["--state", "MA"]) == 0
            os.remove(os.path.join(tmp, "mrf", "H2.csv"))
            assert pipeline.main(["--state", "MA"]) == pipeline.ALERT_EXIT == 3   # not 1: that is a crash
        finally:
            pipeline.ROOT = old


def test_fetch_context_verifies_and_trusts_the_godaddy_r1_root():
    ctx = pipeline.ssl_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    subjects = [dict(x[0] for x in c["subject"]).get("commonName") for c in ctx.get_ca_certs()]
    assert "GoDaddy TLS Root CA - R1" in subjects
    assert pipeline.ssl_context(insecure=True).verify_mode == ssl.CERT_NONE


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
