"""IP-to-state resolution, fallback, and the state dropdown override.

Standalone: `python tests/test_iploc.py`. No live geo API — the lookup table is local,
and the app tests stub `state_for_ip` so they don't depend on the shipped database.
"""
import ipaddress
import os
import sys
import tempfile

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "src"))

import iploc  # noqa: E402


def test_client_ip_behind_caddy_and_cloudflare():
    # Caddy writes the TCP client. A spoofed left-hand address must not win.
    assert iploc.client_ip({"x-forwarded-for": "9.9.9.9, 1.2.3.4"}, "172.17.0.2") == "1.2.3.4"
    # The appended peer can be the docker bridge; skip it and keep the last public one.
    assert iploc.client_ip({"x-forwarded-for": "1.2.3.4, 10.0.0.8"}, "172.17.0.2") == "1.2.3.4"
    # X-Real-IP is client-controlled here (Caddy doesn't set it): never trusted.
    assert iploc.client_ip({"x-real-ip": "8.8.8.8", "x-forwarded-for": "10.0.0.1"}, "172.17.0.2") is None
    # No Cloudflare in front, so CF headers are client-typed too (audit HC-4): a forged
    # CF-Ray + CF-Connecting-IP must neither pick the address nor rotate the rate limit.
    assert iploc.client_ip({"cf-connecting-ip": "8.8.4.4", "cf-ray": "abc",
                            "x-forwarded-for": "1.2.3.4"}) == "1.2.3.4"
    assert iploc.client_ip({"cf-connecting-ip": "8.8.4.4", "cf-ray": "abc"}, "172.17.0.2") is None
    assert iploc.client_ip({"cf-connecting-ip": "8.8.4.4", "x-forwarded-for": "1.2.3.4"}) == "1.2.3.4"
    assert iploc.client_ip({}, "127.0.0.1") is None
    assert iploc.client_ip({"x-forwarded-for": "not-an-ip, 192.168.1.9"}, "testclient") is None
    assert iploc.client_ip({"x-forwarded-for": "8.8.8.8:443"}) == "8.8.8.8"


def test_choose_state_query_cookie_ip_then_default():
    live = {"AZ", "CA"}
    assert iploc.choose_state("CA", "AZ", "TX", live, "AZ") == ("CA", "query")
    assert iploc.choose_state("nope", "AZ", "CA", live, "AZ") == ("AZ", "cookie")
    assert iploc.choose_state("", "", "CA", live, "AZ") == ("CA", "ip")
    # A detected state with no data in the app does not get selected.
    assert iploc.choose_state("", "", "NV", live, "AZ") == ("AZ", "default")
    assert iploc.choose_state("", "", None, live, "AZ") == ("AZ", "default")
    assert iploc.choose_state("nope", "nope", None, set(), "AZ") == ("AZ", "default")


def test_lookup_table_roundtrip_and_private_ips():
    path = os.path.join(tempfile.mkdtemp(), "states.bin")
    start = int(ipaddress.ip_address("1.2.3.0"))
    end = int(ipaddress.ip_address("1.2.3.255"))
    v6 = int(ipaddress.ip_address("2001:4860:4860::"))
    iploc.write_db(path, [(start, end, "CA")], [(v6, v6 + 0xFFFF, "TX")])
    try:
        assert iploc.load(path)
        assert iploc.state_for_ip("1.2.3.4") == "CA"
        assert iploc.state_for_ip("1.2.4.1") is None
        assert iploc.state_for_ip("2001:4860:4860::1") == "TX"
        assert iploc.state_for_ip("127.0.0.1") is None
        assert iploc.state_for_ip("10.1.2.3") is None
        assert iploc.state_for_ip("100.64.1.1") is None
        assert iploc.state_for_ip(None) is None
        assert iploc.state_for_ip("not-an-ip") is None
    finally:
        iploc.reset()


def test_missing_table_returns_none_without_raising():
    iploc.load(os.path.join(tempfile.mkdtemp(), "nope.bin"))
    try:
        assert iploc.state_for_ip("8.8.8.8") is None
    finally:
        iploc.reset()


# --- app integration: stub the lookup so nothing here calls a network geo API ---
from fastapi.testclient import TestClient  # noqa: E402
import app as webapp  # noqa: E402

client = TestClient(webapp.app)


def _live_ca():
    """Pretend California's partition has landed. Returns a cleanup callback."""
    path = os.path.join(webapp.RATES_DIR, "state=CA")
    made = not os.path.isdir(path)
    if made:
        os.makedirs(path, exist_ok=True)
    real_tiles, real_lookup = webapp._tiles, iploc.state_for_ip

    def tiles(st, mk=None):
        if st == "CA":
            return [{"slug": "mri", "label": "MRI", "blurb": "", "code": "73721", "desc": "MRI",
                     "typical": None, "n_fac": 1, "cash_low": None, "url": "/california/mri", "n_codes": 1}]
        return real_tiles(st, mk)

    def lookup(ip):
        return "CA" if ip == "1.2.3.4" else ("AZ" if ip == "8.8.8.8" else None)

    webapp._tiles = tiles
    iploc.state_for_ip = lookup

    def done():
        webapp._tiles = real_tiles
        iploc.state_for_ip = real_lookup
        if made:
            os.rmdir(path)
    return done


def test_ip_defaults_live_state_and_selection_overrides_it():
    done = _live_ca()
    try:
        ip = {"X-Forwarded-For": "9.9.9.9, 1.2.3.4"}
        r = client.get("/", headers=ip)
        assert r.status_code == 200
        assert 'data-source="ip"' in r.text
        assert 'value="CA" selected' in r.text
        assert "What should your care cost in California?" in r.text
        assert 'href="/california/mri"' in r.text
        # Dropdown / cookie wins over the same IP.
        c = client.get("/", headers=ip, cookies={"traq_state": "AZ"})
        assert 'data-source="cookie"' in c.text and 'value="AZ" selected' in c.text
        assert "What should your care cost in Arizona?" in c.text
        # URL param wins over both, and is stored so the next page keeps it.
        q = client.get("/", headers=ip, params={"state": "AZ"})
        assert 'data-source="query"' in q.text and 'value="AZ" selected' in q.text
        assert "traq_state=AZ" in q.headers.get("set-cookie", "")
        # The control that writes the cookie is on the page.
        assert "function rememberState" in r.text and "traq_state" in r.text
        # A public IP we can't map (and no saved choice) stays on the default market.
        # Clear the cookie the ?state= response just stored on this client.
        client.cookies.clear()
        nv = client.get("/", headers={"X-Forwarded-For": "9.9.9.9"})
        assert nv.status_code == 200 and 'data-source="default"' in nv.text
        assert 'value="AZ" selected' in nv.text
    finally:
        done()


def test_private_ip_and_arizona_routes_still_render():
    client.cookies.clear()
    r = client.get("/", headers={"X-Forwarded-For": "10.1.2.3", "X-Real-IP": "127.0.0.1"})
    assert r.status_code == 200 and 'data-source="default"' in r.text
    assert "Negotiation Coach" in r.text
    for path in ("/arizona", "/arizona/phoenix", "/arizona/hospitals", "/procedure/73721"):
        assert client.get(path).status_code == 200, path


def test_dropdown_selection_follows_search_and_hospitals():
    done = _live_ca()
    try:
        cookie = {"traq_state": "CA"}
        redir = client.get("/search", params={"q": "73721"}, cookies=cookie, follow_redirects=False)
        assert redir.status_code == 302 and redir.headers["location"] == "/california/procedure/73721"
        hosp = client.get("/hospitals", cookies=cookie, follow_redirects=False)
        assert hosp.headers["location"] == "/california/hospitals"
        # No saved choice and no usable IP: the original Arizona URLs.
        plain = client.get("/search", params={"q": "73721"}, follow_redirects=False)
        assert plain.headers["location"] == "/procedure/73721"
        assert client.get("/hospitals", follow_redirects=False).headers["location"] == "/arizona/hospitals"
        # With two live states the header control is on the other pages, not only the home tool.
        page = client.get("/procedures", cookies=cookie)
        assert page.status_code == 200
        assert 'id="nav-state"' in page.text and 'value="CA" selected' in page.text
        assert 'href="/california/procedure/73721"' in page.text or 'href="/california/procedure/' in page.text
        assert "Arizona imaging" not in page.text
    finally:
        done()


def test_homepage_lookup_does_not_call_the_network():
    import urllib.request

    def boom(*_a, **_k):
        raise AssertionError("homepage geo must not call the network")

    real = urllib.request.urlopen
    urllib.request.urlopen = boom
    try:
        r = client.get("/", headers={"X-Forwarded-For": "8.8.8.8"})
        assert r.status_code == 200
    finally:
        urllib.request.urlopen = real


def test_shipped_table_is_local_and_safe():
    """The committed table, when present, answers from disk. Shape only — allocations move."""
    if not os.path.isfile(iploc.DEFAULT_PATH):
        return
    iploc.reset()
    try:
        assert iploc.state_for_ip("127.0.0.1") is None
        st = iploc.state_for_ip("8.8.8.8")
        assert st is None or (len(st) == 2 and st.isalpha())
    finally:
        iploc.reset()


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn(); print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")


if __name__ == "__main__":
    _run_all()
