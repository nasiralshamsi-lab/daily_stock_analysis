"""Synthetic-fixture tests for the four-floor paper desk. No network access."""
from __future__ import annotations

import csv
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import floors  # noqa: E402

T0 = datetime(2026, 12, 13, 22, 30, tzinfo=timezone.utc)
SOL_TOKEN = "So1aNaTestToken1111111111111111111111111111"
SOL_PAIR = "PaIrTest11111111111111111111111111111111111"
EVM_TOKEN = "0xAbCdEf0000000000000000000000000000000001"
EVM_PAIR = "0xPAIR000000000000000000000000000000000001"


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


def dex_pair(chain, pair, token, price=1.0, liq=62000, vol=81000, buys=35, sells=18, m5=4.0):
    return {"pairs": [{
        "chainId": chain, "pairAddress": pair, "baseToken": {"address": token, "symbol": "TST"},
        "priceUsd": str(price), "liquidity": {"usd": liq}, "volume": {"h1": vol},
        "txns": {"h1": {"buys": buys, "sells": sells}}, "priceChange": {"m5": m5},
    }]}


class FakeHttp:
    """Serves synthetic payloads; records every call."""

    def __init__(self, clock):
        self.clock = clock
        self.dex: dict[str, dict] = {}
        self.calls: list[tuple] = []

    def get_json(self, url):
        floors.assert_read_only("GET", url)
        self.calls.append(("GET", url))
        if url not in self.dex:
            raise floors.FetchError("timeout (synthetic)")
        return self.dex[url]

    def post_info(self, body):
        floors.assert_read_only("POST", floors.HL_INFO_URL, body)
        self.calls.append(("POST", body))
        ms = int(self.clock().timestamp() * 1000)
        return {"coin": body["coin"], "time": ms, "levels": [
            [{"px": "100000", "sz": "0.5", "n": 3}, {"px": "99990", "sz": "1", "n": 2}],
            [{"px": "100010", "sz": "0.4", "n": 1}],
        ]}

    def set(self, chain, pair, token, **kw):
        self.dex[f"{floors.DEX_PAIRS_PREFIX}{chain}/{pair}"] = dex_pair(chain, pair, token, **kw)


def write_rows(path: Path, header: list[str], rows: list[dict]):
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=header)
        w.writeheader()
        for r in rows:
            w.writerow(r)


@pytest.fixture
def env(tmp_path):
    clock = Clock()
    http = FakeHttp(clock)
    write_rows(tmp_path / "watchlist.csv", ["floor", "chain", "token_id", "pair_id", "label"], [
        {"floor": "Pump.fun", "chain": "solana", "token_id": SOL_TOKEN, "pair_id": SOL_PAIR, "label": "a"},
        {"floor": "Hyperliquid", "chain": "hyperliquid", "token_id": "BTC", "pair_id": "BTC", "label": "b"},
    ])
    http.set("solana", SOL_PAIR, SOL_TOKEN)

    def make(**cfg):
        return floors.Desk(tmp_path, config=cfg, http=http, now_fn=clock,
                           sleep_fn=clock.advance, echo=lambda *_: None)

    return tmp_path, clock, http, make


def approve(root, snapshot_id, at, aid="A1", **kw):
    row = {"approval_id": aid, "snapshot_id": snapshot_id, "approved_at_utc": floors.iso(at),
           "chain": "solana", "token_id": SOL_TOKEN, "trigger_type": "at_or_above",
           "entry_trigger": "1.0", "stop": "0.95", "target": "1.10", "contract_reviewed": "yes",
           "social_only": "no", "setup_note": "reclaim of 1.00 after base", "reviewer": "me"}
    row.update(kw)
    path = root / "approvals.csv"
    existing = floors.read_csv(path)
    write_rows(path, floors.APPROVAL_FIELDS, existing + [row])


def decisions(root):
    return floors.read_csv(root / "output" / "decisions.csv")


def sol_snapshot_id(results):
    return next(s.snapshot_id for s, _ in results if s.chain == "solana")


# ----------------------------------------------------------------------------- gates

def snap(**kw):
    s = floors.Snapshot("id", floors.iso(T0), ["Pump.fun"], "solana", SOL_TOKEN, SOL_PAIR, "", "dex",
                        source="dexscreener")
    base = dict(price_usd=1.0, liquidity_usd=62000, volume_h1_usd=81000, buys_h1=35, sells_h1=18,
                change_m5_pct=4.0)
    base.update(kw)
    for k, v in base.items():
        setattr(s, k, v)
    return s


G = floors.DEFAULT_CONFIG["gates"]


def test_guide_example_passes_all_numeric_rules():
    g = floors.evaluate_gates(snap(), 0, G)
    assert all(ok for ok, _ in g.values())


@pytest.mark.parametrize("field,value,rule,expect", [
    ("liquidity_usd", 40000, "R1", True),
    ("liquidity_usd", 39999.99, "R1", False),
    ("volume_h1_usd", 50000, "R2", False),
    ("volume_h1_usd", 50000.01, "R2", True),
    ("change_m5_pct", 9.99, "R3", True),
    ("change_m5_pct", 10.0, "R3", False),
    ("change_m5_pct", None, "R3", False),
    ("buys_h1", 0, "R4", False),
    ("sells_h1", 70, "R4", False),   # exactly 2x buys (35) -> reject
    ("sells_h1", 69, "R4", True),
    ("liquidity_usd", None, "R1", False),
])
def test_gate_boundaries(field, value, rule, expect):
    g = floors.evaluate_gates(snap(**{field: value}), 0, G)
    assert g[rule][0] is expect, g[rule]


def test_two_loss_block_gate():
    assert floors.evaluate_gates(snap(), 1, G)["R5"][0] is True
    assert floors.evaluate_gates(snap(), 2, G)["R5"][0] is False


def test_r6_requires_verified_ok_observation():
    s = snap()
    s.status, s.error = "stale", "old"
    assert floors.evaluate_gates(s, 0, G)["R6"][0] is False


def test_ranking_by_vol_over_liq_then_liquidity():
    a = snap(liquidity_usd=100000, volume_h1_usd=200000)  # 2.0
    b = snap(liquidity_usd=50000, volume_h1_usd=100000)   # 2.0, lower liquidity
    c = snap(liquidity_usd=50000, volume_h1_usd=150000)   # 3.0
    ranked = floors.rank_watch([(x, floors.evaluate_gates(x, 0, G)) for x in (a, b, c)])
    assert ranked == [c, a, b]


# ----------------------------------------------------------------------------- data

def test_deduplicates_by_chain_and_token(tmp_path):
    write_rows(tmp_path / "w.csv", ["floor", "chain", "token_id", "pair_id", "label"], [
        {"floor": "Fomo", "chain": "base", "token_id": EVM_TOKEN, "pair_id": EVM_PAIR, "label": ""},
        {"floor": "Robinhood", "chain": "base", "token_id": EVM_TOKEN.lower(), "pair_id": EVM_PAIR, "label": ""},
        {"floor": "Pump.fun", "chain": "solana", "token_id": SOL_TOKEN, "pair_id": SOL_PAIR, "label": ""},
        # same letters, different case on Solana = different token
        {"floor": "Pump.fun", "chain": "solana", "token_id": SOL_TOKEN.lower(), "pair_id": SOL_PAIR, "label": ""},
    ])
    items = floors.load_watchlist(tmp_path / "w.csv")
    assert len(items) == 3
    assert items[0].floors == ["Fomo", "Robinhood"]


def test_rejects_unknown_floor(tmp_path):
    write_rows(tmp_path / "w.csv", ["floor", "chain", "token_id", "pair_id", "label"],
               [{"floor": "Twitter", "chain": "x", "token_id": "t", "pair_id": "p", "label": ""}])
    with pytest.raises(ValueError):
        floors.load_watchlist(tmp_path / "w.csv")


def test_base_token_mismatch_is_skipped(env):
    root, clock, http, make = env
    http.set("solana", SOL_PAIR, "SomeOtherToken")
    results = make().scan()
    s = next(s for s, _ in results if s.chain == "solana")
    assert s.status == "mismatch"
    assert decisions(root)[0]["action"] == "SKIP"


def test_missing_field_and_fetch_error_are_skipped(env):
    root, clock, http, make = env
    payload = dex_pair("solana", SOL_PAIR, SOL_TOKEN)
    del payload["pairs"][0]["priceChange"]
    http.dex[f"{floors.DEX_PAIRS_PREFIX}solana/{SOL_PAIR}"] = payload
    s = next(s for s, _ in make().scan() if s.chain == "solana")
    assert s.status == "missing" and "change_m5_pct" in s.error
    http.dex.clear()
    s = next(s for s, _ in make().scan() if s.chain == "solana")
    assert s.status == "error"


def test_stale_manual_snapshot_is_skipped(env):
    root, clock, http, make = env
    write_rows(root / "watchlist.csv", ["floor", "chain", "token_id", "pair_id", "label"],
               [{"floor": "Robinhood", "chain": "robinhood", "token_id": EVM_TOKEN, "pair_id": "MANUAL", "label": ""}])
    base = {"chain": "robinhood", "token_id": EVM_TOKEN, "pair_id": "MANUAL", "price_usd": "1",
            "liquidity_usd": "60000", "volume_h1_usd": "90000", "buys_h1": "30", "sells_h1": "10",
            "change_m5_pct": "1", "source": "dexscreener web pair page", "verified_by": "me"}
    write_rows(root / "manual_snapshots.csv", floors.MANUAL_SNAPSHOT_FIELDS,
               [dict(base, observed_at_utc=floors.iso(T0 - timedelta(minutes=30)))])
    s, g = make().scan()[0]
    assert s.status == "stale" and not g["R6"][0]
    write_rows(root / "manual_snapshots.csv", floors.MANUAL_SNAPSHOT_FIELDS,
               [dict(base, observed_at_utc=floors.iso(T0 - timedelta(minutes=1)))])
    s, g = make().scan()[0]
    assert s.status == "ok" and all(v[0] for v in g.values())


def test_unverified_manual_snapshot_is_skipped(env):
    root, clock, http, make = env
    write_rows(root / "watchlist.csv", ["floor", "chain", "token_id", "pair_id", "label"],
               [{"floor": "Fomo", "chain": "base", "token_id": EVM_TOKEN, "pair_id": "MANUAL", "label": ""}])
    write_rows(root / "manual_snapshots.csv", floors.MANUAL_SNAPSHOT_FIELDS, [{
        "chain": "base", "token_id": EVM_TOKEN, "pair_id": "MANUAL", "observed_at_utc": floors.iso(T0),
        "price_usd": "1", "liquidity_usd": "60000", "volume_h1_usd": "90000", "buys_h1": "30",
        "sells_h1": "10", "change_m5_pct": "1", "source": "a tweet", "verified_by": ""}])
    s, _ = make().scan()[0]
    assert s.status == "missing"


def test_hyperliquid_is_observation_only(env):
    root, clock, http, make = env
    results = make().scan()
    book = next(s for s, _ in results if s.kind == "book")
    assert book.best_bid == 100000 and book.ask_depth_usd == pytest.approx(40004)
    d = next(d for d in decisions(root) if d["chain"] == "hyperliquid")
    assert d["action"] == "OBSERVE" and "not pool liquidity" in d["reason"]


# ----------------------------------------------------------------------------- no execution

@pytest.mark.parametrize("method,url,body", [
    ("POST", "https://api.hyperliquid.xyz/exchange", {"type": "order"}),
    ("POST", floors.HL_INFO_URL, {"type": "order"}),
    ("GET", "https://example.com/api", None),
    ("POST", floors.DEX_PAIRS_PREFIX + "solana/x", {}),
])
def test_no_execution_endpoints(method, url, body):
    with pytest.raises(floors.ExecutionBlocked):
        floors.assert_read_only(method, url, body)


def test_http_client_blocks_before_any_network(monkeypatch):
    import requests

    def boom(*a, **k):
        raise AssertionError("network must not be touched")

    monkeypatch.setattr(requests, "request", boom)
    client = floors.HttpClient(floors.DEFAULT_CONFIG["http"], sleep_fn=lambda s: None)
    with pytest.raises(floors.ExecutionBlocked):
        client._request("POST", "https://api.hyperliquid.xyz/exchange", {"type": "order"})


def test_http_retries_with_backoff(monkeypatch):
    import requests
    sleeps, calls = [], []

    def flaky(*a, **k):
        calls.append(1)
        raise requests.Timeout("slow")

    monkeypatch.setattr(requests, "request", flaky)
    client = floors.HttpClient({"timeout_seconds": 1, "retries": 2, "backoff_seconds": 1}, sleeps.append)
    with pytest.raises(floors.FetchError):
        client.get_json(floors.DEX_PAIRS_PREFIX + "solana/x")
    assert len(calls) == 3 and sleeps == [1, 2]


def test_source_has_no_keys_or_order_calls():
    src = (Path(floors.__file__)).read_text()
    for needle in ("private_key", "PRIVATE_KEY", "mnemonic", "signTransaction", "eth_sendTransaction"):
        assert needle not in src
    assert '"type": "order"' not in src


# ----------------------------------------------------------------------------- sizing & costs

def test_sizing_matches_guide_example(env):
    desk = env[3]()
    units, why = desk.size_position(1.0, 0.95)
    # risk allows 1.50 / 0.07 = 21.43 units; 10% allocation caps at 15
    assert units == 15.0 and "token cap" in why


def test_risk_cap_binds_on_wide_stop(env):
    desk = env[3]()
    units, why = desk.size_position(1.0, 0.80)  # risk/unit 0.22 -> 6.818
    assert units == pytest.approx(6.818181, abs=1e-6) and "risk cap" in why


def test_exposure_and_position_caps(env):
    desk = env[3]()
    desk.state["cash"] = 100.0
    for i in range(2):
        desk.state["positions"][f"X{i}"] = {"key": f"k{i}", "units": 15, "entry_obs_price": 1.0,
                                            "last_mark_price": 1.0}
    eq, _, exposure = desk.equity()
    units, why = desk.size_position(1.0, 0.95)
    assert units == pytest.approx(eq * 0.30 - exposure, abs=1e-5)
    assert "limited by exposure cap" in why
    for i in range(2, 5):
        desk.state["positions"][f"X{i}"] = {"key": f"k{i}", "units": 0.0, "entry_obs_price": 1.0,
                                            "last_mark_price": 1.0}
    units, why = desk.size_position(1.0, 0.95)
    assert units == 0 and "max 5 open positions" in why


# ----------------------------------------------------------------------------- tickets

def first_scan(make, clock):
    desk = make()
    desk.paper_step()
    sid = next(k for k, v in desk.state["snapshots"].items() if v["key"].startswith("solana"))
    return desk, sid


def test_watch_alone_never_fills(env):
    root, clock, http, make = env
    desk = make()
    for _ in range(3):
        desk.paper_step()
        clock.advance(300)
    assert desk.state["positions"] == {} and desk.state["cash"] == 150.0


def test_missing_approval_fields_skip(env):
    root, clock, http, make = env
    desk, sid = first_scan(make, clock)
    approve(root, sid, clock() + timedelta(seconds=10), contract_reviewed="")
    clock.advance(60)
    desk.paper_step()
    assert desk.state["positions"] == {}
    assert any(d["action"] == "TICKET_SKIPPED" and "contract_reviewed" in d["reason"] for d in decisions(root))


def test_social_only_setup_is_rejected(env):
    root, clock, http, make = env
    desk, sid = first_scan(make, clock)
    approve(root, sid, clock() + timedelta(seconds=10), social_only="yes")
    clock.advance(60)
    desk.paper_step()
    assert desk.state["positions"] == {}


def test_fill_requires_later_quote_and_models_costs(env):
    root, clock, http, make = env
    desk, sid = first_scan(make, clock)
    approve(root, sid, clock() + timedelta(seconds=5))
    clock.advance(60)
    desk.paper_step()
    assert len(desk.state["positions"]) == 1
    pos = next(iter(desk.state["positions"].values()))
    assert pos["units"] == 15.0
    assert pos["entry_fill_price"] == pytest.approx(1.005)            # 0.5% slippage
    assert pos["entry_outlay"] == pytest.approx(15 * 1.005 * 1.005)   # + 0.5% fee
    assert desk.state["cash"] == pytest.approx(150 - 15 * 1.005 * 1.005)
    assert pos["review_label"] == "MANUAL"
    journal = floors.read_csv(root / "output" / "trades.csv")
    assert journal[0]["status"] == "OPEN"
    assert float(journal[0]["costs"]) == pytest.approx(15 * 1.005 * 0.005 + 15 * 1.0 * 0.005)
    # restart: same approval file, new Desk instance -> no duplicate fill
    clock.advance(60)
    desk2 = make()
    desk2.paper_step()
    assert len(desk2.state["positions"]) == 1
    assert sum(d["action"] == "TICKET_FILLED" for d in decisions(root)) == 1


def test_approval_expires_after_ttl(env):
    root, clock, http, make = env
    desk, sid = first_scan(make, clock)
    approve(root, sid, clock() + timedelta(seconds=5), entry_trigger="1.05", target="1.2")
    clock.advance(60)
    desk.paper_step()
    assert any(d["action"] == "TICKET_UNFILLED" for d in decisions(root))
    clock.advance(400)
    desk.paper_step()
    assert any(d["action"] == "TICKET_EXPIRED" for d in decisions(root))
    http.set("solana", SOL_PAIR, SOL_TOKEN, price=1.06)
    clock.advance(60)
    desk.paper_step()
    assert desk.state["positions"] == {}


def test_approval_expires_when_gates_change(env):
    root, clock, http, make = env
    desk, sid = first_scan(make, clock)
    approve(root, sid, clock() + timedelta(seconds=5))
    http.set("solana", SOL_PAIR, SOL_TOKEN, m5=12.0)  # surge -> R3 fails
    clock.advance(60)
    desk.paper_step()
    assert desk.state["positions"] == {}
    assert any(d["action"] == "TICKET_EXPIRED" and "gate conditions changed" in d["reason"]
               for d in decisions(root))


def test_stop_exit_uses_adverse_observed_price(env):
    root, clock, http, make = env
    desk, sid = first_scan(make, clock)
    approve(root, sid, clock() + timedelta(seconds=5))
    clock.advance(60)
    desk.paper_step()
    http.set("solana", SOL_PAIR, SOL_TOKEN, price=0.90)  # gapped through 0.95 stop
    clock.advance(300)
    desk.paper_step()
    t = desk.state["closed"][0]
    assert t["exit_reason"] == "STOP" and t["exit_obs_price"] == 0.90
    assert t["exit_fill_price"] == pytest.approx(0.90 * 0.995)
    expected = 15 * 0.90 * 0.995 * 0.995 - 15 * 1.005 * 1.005
    assert t["net_pnl"] == pytest.approx(expected, abs=1e-6)


def test_two_losses_block_token_for_session(env):
    root, clock, http, make = env
    desk = make()
    key = floors.token_key("solana", SOL_TOKEN)
    desk.state["closed"] = [{"key": key, "net_pnl": -1.0}, {"key": key, "net_pnl": -0.5}]
    desk.save()
    desk.paper_step()
    d = next(d for d in decisions(root) if d["chain"] == "solana")
    assert d["action"] == "SKIP" and d["R5"] == "FAIL"


def test_missing_quote_keeps_position_open(env):
    root, clock, http, make = env
    desk, sid = first_scan(make, clock)
    approve(root, sid, clock() + timedelta(seconds=5))
    clock.advance(60)
    desk.paper_step()
    http.dex.clear()
    clock.advance(300)
    desk.state["entries_stopped"] = False
    desk.end_session()
    assert len(desk.state["positions"]) == 1
    assert any(d["action"] == "UNRESOLVED" for d in decisions(root))


def test_drawdown_halt_blocks_new_entries(env):
    root, clock, http, make = env
    desk = make()
    desk.state["cash"] = 142.0
    desk.paper_step()
    assert desk.state["halted"]
    sid = next(k for k, v in desk.state["snapshots"].items() if v["key"].startswith("solana"))
    approve(root, sid, clock() + timedelta(seconds=5))
    clock.advance(60)
    desk.paper_step()
    assert desk.state["positions"] == {}


# ----------------------------------------------------------------------------- Jev

def test_jev_thresholds_and_errors(monkeypatch):
    cfg = {"enabled": True, "min_a": 0.8, "max_b": 0.2}
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    assert floors.JevReviewer(cfg, lambda s, q: 0.9).review({})[0] is False
    monkeypatch.setenv("TYPESAFE_API_KEY", "dummy")
    answers = {floors.JevReviewer.QUESTION_A: 0.85, floors.JevReviewer.QUESTION_B: 0.1}
    assert floors.JevReviewer(cfg, lambda s, q: answers[q]).review({})[:2] == (True, "JEV")
    answers[floors.JevReviewer.QUESTION_A] = 0.79
    assert floors.JevReviewer(cfg, lambda s, q: answers[q]).review({})[0] is False
    assert floors.JevReviewer(cfg, lambda s, q: 1.5).review({})[0] is False
    assert floors.JevReviewer(cfg, lambda s, q: float("nan")).review({})[0] is False

    def boom(s, q):
        raise RuntimeError("dummy secret leaked?")
    ok, _, detail = floors.JevReviewer(cfg, boom).review({})
    assert not ok and "dummy" not in detail
    assert floors.JevReviewer(cfg, None).review({})[0] is False  # no adapter -> fail closed
    assert floors.JevReviewer({"enabled": False, "min_a": .8, "max_b": .2}).review({})[1] == "MANUAL"


# ----------------------------------------------------------------------------- run & report

def test_run_collects_on_schedule_and_ends_session(env):
    root, clock, http, make = env
    desk = make()
    desk.run(15)
    eq = floors.read_csv(root / "output" / "equity.csv")
    assert len(eq) == 4  # cycles at 0, 5, 10 min + session end
    assert desk.state["entries_stopped"]
    assert decisions(root)[-1]["action"] == "END"
    for name in ("snapshots.csv", "decisions.csv", "trades.csv", "equity.csv", "state.json"):
        assert (root / "output" / name).exists()


def test_gap_is_logged_not_backfilled(env):
    root, clock, http, make = env
    desk = make()
    desk.paper_step()
    clock.advance(1200)
    desk.paper_step()
    assert any(d["action"] == "GAP" for d in decisions(root))
    assert len(floors.read_csv(root / "output" / "equity.csv")) == 2


def test_report_escapes_and_has_four_floors(env):
    root, clock, http, make = env
    write_rows(root / "watchlist.csv", ["floor", "chain", "token_id", "pair_id", "label"],
               [{"floor": "Fomo", "chain": "solana", "token_id": "<script>x</script>", "pair_id": "p", "label": ""}])
    desk = make()
    desk.paper_step()
    html_text = floors.build_report(desk).read_text()
    assert "<script>x" not in html_text and "&lt;script&gt;" in html_text
    for f in floors.FLOORS:
        assert f"<h2>{f}</h2>" in html_text
    assert "http://" not in html_text and "https://" not in html_text
