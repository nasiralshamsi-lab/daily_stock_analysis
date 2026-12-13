#!/usr/bin/env python3
"""Four-floor PAPER research desk.

Observes public market data for four research "floors" (Pump.fun, Robinhood,
Fomo, Hyperliquid), applies six screening rules, and simulates long-only paper
trades from human-approved setups against one shared virtual balance.

Safety properties (enforced in code, covered by tests):
  * No trading APIs, no wallet keys, no order endpoints. The only network calls
    are GET to the DEX Screener pairs endpoint and POST {"type": "l2Book"} to the
    Hyperliquid /info endpoint. Any other URL raises ExecutionBlocked.
  * WATCH is never a fill. A paper fill needs a valid human approval, a LATER
    observed quote, fresh passing gates, and risk-cap sizing.
  * Missing/stale data is skipped, never filled in.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import math
import os
import shutil
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

FLOORS = ("Pump.fun", "Robinhood", "Fomo", "Hyperliquid")
DEX_PAIRS_PREFIX = "https://api.dexscreener.com/latest/dex/pairs/"
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
ALLOWED_INFO_TYPES = {"l2Book"}
MANUAL_PAIR = "MANUAL"
RULES = ("R1", "R2", "R3", "R4", "R5", "R6")
RULE_NAMES = {
    "R1": "liquidity",
    "R2": "1h volume",
    "R3": "no surge (5m)",
    "R4": "sell/buy pressure",
    "R5": "two-loss block",
    "R6": "verified evidence",
}

SNAPSHOT_FIELDS = [
    "snapshot_id", "retrieved_at", "source_time", "floors", "chain", "token_id",
    "pair_id", "label", "kind", "status", "error", "price_usd", "liquidity_usd",
    "volume_h1_usd", "buys_h1", "sells_h1", "change_m5_pct", "best_bid",
    "best_ask", "bid_depth_usd", "ask_depth_usd", "source", "raw_path",
]
DECISION_FIELDS = [
    "time_utc", "floor", "also_on", "chain", "token_id", "snapshot_id", "action",
    "R1", "R2", "R3", "R4", "R5", "R6", "reason", "detail", "review_label",
]
TRADE_FIELDS = [
    "trade_id", "approval_id", "floor", "chain", "token_id", "review_label",
    "opened_at", "entry_obs_price", "entry_fill_price", "units", "stop", "target",
    "last_mark_price", "closed_at", "exit_obs_price", "exit_fill_price",
    "exit_reason", "costs", "net_pnl", "status",
]
EQUITY_FIELDS = [
    "time_utc", "cash", "open_value", "equity", "exposure", "open_positions",
    "peak_equity", "drawdown_pct", "halted", "entries_stopped",
]
APPROVAL_FIELDS = [
    "approval_id", "snapshot_id", "approved_at_utc", "chain", "token_id",
    "trigger_type", "entry_trigger", "stop", "target", "contract_reviewed",
    "social_only", "setup_note", "reviewer",
]
MANUAL_SNAPSHOT_FIELDS = [
    "chain", "token_id", "pair_id", "observed_at_utc", "price_usd",
    "liquidity_usd", "volume_h1_usd", "buys_h1", "sells_h1", "change_m5_pct",
    "source", "verified_by",
]


class ExecutionBlocked(RuntimeError):
    """Raised for any attempt to reach a non-read-only endpoint."""


class FetchError(RuntimeError):
    pass


# --------------------------------------------------------------------------- utils

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: Optional[datetime]) -> str:
    if dt is None:
        return ""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    s = (value or "").strip()
    if not s:
        raise ValueError("empty timestamp")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        raise ValueError(f"timestamp {value!r} has no timezone; use UTC with a trailing Z")
    return dt.astimezone(timezone.utc)


def num(value: Any) -> Optional[float]:
    """Parse a finite number; None for missing/invalid."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def count(value: Any) -> Optional[int]:
    f = num(value)
    if f is None or f < 0 or f != int(f):
        return None
    return int(f)


def norm_token(token: str) -> str:
    """EVM addresses are case-insensitive; Solana base58 addresses are not."""
    t = (token or "").strip()
    return t.lower() if t.lower().startswith("0x") else t


def token_key(chain: str, token: str) -> str:
    return f"{(chain or '').strip().lower()}:{norm_token(token)}"


def short_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:8]


def append_csv(path: Path, fields: list[str], rows: list[dict]) -> None:
    if not rows:
        return
    new = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in fields})


def write_csv(path: Path, fields: list[str], rows: list[dict]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in fields})
    os.replace(tmp, path)


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as fh:
        return [
            {(k or "").strip(): (v or "").strip() for k, v in row.items()}
            for row in csv.DictReader(fh)
        ]


def round_units(units: float) -> float:
    return math.floor(max(units, 0.0) * 1e6) / 1e6


# --------------------------------------------------------------------------- config

DEFAULT_CONFIG: dict[str, Any] = {
    "watchlist_file": "watchlist.csv",
    "approvals_file": "approvals.csv",
    "manual_snapshots_file": "manual_snapshots.csv",
    "output_dir": "output",
    "interval_seconds": 300,
    "gates": {
        "min_liquidity_usd": 40000,
        "min_volume_h1_usd": 50000,
        "max_change_m5_pct": 10,
        "max_sell_to_buy_ratio": 2,
        "max_closed_losses": 2,
        "max_data_age_seconds": 600,
    },
    "approval": {"ttl_seconds": 300},
    "paper": {
        "starting_cash": 150.0,
        "max_positions": 5,
        "max_token_pct": 0.10,
        "max_total_exposure_pct": 0.30,
        "max_planned_loss_pct": 0.01,
        "halt_drawdown_pct": 0.05,
        "fee_pct_per_side": 0.005,
        "slippage_pct_per_side": 0.005,
        "fixed_fee_per_side": 0.0,
        "end_of_session": "mark",
    },
    "http": {"timeout_seconds": 10, "retries": 3, "backoff_seconds": 2},
    "hyperliquid": {"depth_levels": 10},
    "jev": {"enabled": False, "min_a": 0.80, "max_b": 0.20},
}


def merge(base: dict, override: dict) -> dict:
    out = json.loads(json.dumps(base))
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data = {k: v for k, v in data.items() if not k.startswith("_")}
    cfg = merge(DEFAULT_CONFIG, data)
    validate_config(cfg)
    return cfg


def validate_config(cfg: dict) -> None:
    p = cfg["paper"]
    for k in ("max_token_pct", "max_total_exposure_pct", "max_planned_loss_pct",
              "halt_drawdown_pct", "fee_pct_per_side", "slippage_pct_per_side"):
        if not (0 <= float(p[k]) < 1):
            raise ValueError(f"paper.{k} must be a fraction in [0, 1)")
    if float(p["starting_cash"]) <= 0:
        raise ValueError("paper.starting_cash must be > 0")
    if p["end_of_session"] not in ("mark", "close"):
        raise ValueError("paper.end_of_session must be 'mark' or 'close'")
    if int(cfg["interval_seconds"]) < 30:
        raise ValueError("interval_seconds must be >= 30")
    j = cfg["jev"]
    if not (0 <= float(j["min_a"]) <= 1 and 0 <= float(j["max_b"]) <= 1):
        raise ValueError("jev thresholds must be probabilities")


# --------------------------------------------------------------------------- HTTP (read-only)

def assert_read_only(method: str, url: str, body: Optional[dict] = None) -> None:
    if "/exchange" in url:
        raise ExecutionBlocked("order endpoints are never called")
    if method == "GET" and url.startswith(DEX_PAIRS_PREFIX):
        return
    if method == "POST" and url == HL_INFO_URL and isinstance(body, dict) \
            and body.get("type") in ALLOWED_INFO_TYPES:
        return
    raise ExecutionBlocked(f"blocked non read-only request: {method} {url}")


class HttpClient:
    def __init__(self, cfg: dict, sleep_fn: Callable[[float], None] = time.sleep):
        self.timeout = float(cfg["timeout_seconds"])
        self.retries = int(cfg["retries"])
        self.backoff = float(cfg["backoff_seconds"])
        self.sleep = sleep_fn

    def get_json(self, url: str) -> Any:
        return self._request("GET", url, None)

    def post_info(self, body: dict) -> Any:
        return self._request("POST", HL_INFO_URL, body)

    def _request(self, method: str, url: str, body: Optional[dict]) -> Any:
        assert_read_only(method, url, body)
        import requests  # local import keeps tests independent of network stack

        last: Exception = FetchError("no attempt")
        for attempt in range(self.retries + 1):
            try:
                resp = requests.request(
                    method, url, json=body, timeout=self.timeout,
                    headers={"User-Agent": "four-floor-paper-desk/1.0"},
                )
                if resp.status_code in (429, 500, 502, 503, 504):
                    raise FetchError(f"HTTP {resp.status_code}")
                resp.raise_for_status()
                return resp.json()
            except (requests.Timeout, requests.ConnectionError, FetchError, ValueError) as exc:
                last = exc
                if attempt < self.retries:
                    self.sleep(self.backoff * (2 ** attempt))
            except requests.HTTPError as exc:  # 4xx other than 429: do not retry
                raise FetchError(str(exc)) from exc
        raise FetchError(f"{method} {url} failed after {self.retries + 1} attempts: {last}")


# --------------------------------------------------------------------------- data

@dataclass
class WatchItem:
    floors: list[str]
    chain: str
    token_id: str
    pair_id: str
    label: str

    @property
    def key(self) -> str:
        return token_key(self.chain, self.token_id)

    @property
    def is_book(self) -> bool:
        return self.floors[0] == "Hyperliquid"


@dataclass
class Snapshot:
    snapshot_id: str
    retrieved_at: str
    floors: list[str]
    chain: str
    token_id: str
    pair_id: str
    label: str
    kind: str  # dex | manual | book
    status: str = "ok"  # ok | missing | stale | mismatch | error
    error: str = ""
    source_time: str = ""
    price_usd: Optional[float] = None
    liquidity_usd: Optional[float] = None
    volume_h1_usd: Optional[float] = None
    buys_h1: Optional[int] = None
    sells_h1: Optional[int] = None
    change_m5_pct: Optional[float] = None
    best_bid: Optional[float] = None
    best_ask: Optional[float] = None
    bid_depth_usd: Optional[float] = None
    ask_depth_usd: Optional[float] = None
    source: str = ""
    raw_path: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return token_key(self.chain, self.token_id)

    def row(self) -> dict:
        d = asdict(self)
        d["floors"] = "|".join(self.floors)
        d.pop("notes", None)
        return d


def load_watchlist(path: Path) -> list[WatchItem]:
    """Load and deduplicate by chain/token (first floor listed is primary)."""
    items: dict[str, WatchItem] = {}
    for i, row in enumerate(read_csv(path), start=2):
        floor = row.get("floor", "")
        if floor not in FLOORS:
            raise ValueError(f"{path.name} line {i}: floor must be one of {FLOORS}, got {floor!r}")
        chain, token, pair = row.get("chain", ""), row.get("token_id", ""), row.get("pair_id", "")
        if not chain or not token or not pair:
            raise ValueError(f"{path.name} line {i}: chain, token_id and pair_id are required")
        key = token_key(chain, token)
        if key in items:
            if floor not in items[key].floors:
                items[key].floors.append(floor)
            continue
        items[key] = WatchItem([floor], chain.strip(), token.strip(), pair.strip(), row.get("label", ""))
    return list(items.values())


def parse_dex_payload(payload: Any, item: WatchItem, snap: Snapshot) -> None:
    pairs = []
    if isinstance(payload, dict):
        if isinstance(payload.get("pairs"), list):
            pairs = [p for p in payload["pairs"] if isinstance(p, dict)]
        elif isinstance(payload.get("pair"), dict):
            pairs = [payload["pair"]]
    match = next((p for p in pairs if norm_token(str(p.get("pairAddress", ""))) == norm_token(item.pair_id)), None)
    if match is None:
        snap.status, snap.error = "missing", "pair not found in response"
        return
    if str(match.get("chainId", "")).lower() != item.chain.lower():
        snap.status, snap.error = "mismatch", f"chainId {match.get('chainId')!r} != {item.chain!r}"
        return
    base = (match.get("baseToken") or {}).get("address", "")
    if norm_token(str(base)) != norm_token(item.token_id):
        snap.status, snap.error = "mismatch", f"baseToken.address {base!r} != token_id"
        return
    txns = (match.get("txns") or {}).get("h1") or {}
    snap.price_usd = num(match.get("priceUsd"))
    snap.liquidity_usd = num((match.get("liquidity") or {}).get("usd"))
    snap.volume_h1_usd = num((match.get("volume") or {}).get("h1"))
    snap.buys_h1 = count(txns.get("buys"))
    snap.sells_h1 = count(txns.get("sells"))
    snap.change_m5_pct = num((match.get("priceChange") or {}).get("m5"))
    snap.source = "dexscreener"
    snap.notes.append("source time unavailable; freshness = retrieval time only")
    missing = [n for n in ("price_usd", "liquidity_usd", "volume_h1_usd", "buys_h1",
                           "sells_h1", "change_m5_pct") if getattr(snap, n) is None]
    if snap.price_usd is not None and snap.price_usd <= 0:
        missing.append("price_usd>0")
    if missing:
        snap.status, snap.error = "missing", "missing: " + ",".join(missing)


def parse_book_payload(payload: Any, levels: int, snap: Snapshot) -> None:
    try:
        bids, asks = payload["levels"][0], payload["levels"][1]
        snap.source_time = iso(datetime.fromtimestamp(int(payload["time"]) / 1000, tz=timezone.utc))
        snap.best_bid = num(bids[0]["px"]) if bids else None
        snap.best_ask = num(asks[0]["px"]) if asks else None
        snap.bid_depth_usd = round(sum(float(l["px"]) * float(l["sz"]) for l in bids[:levels]), 2)
        snap.ask_depth_usd = round(sum(float(l["px"]) * float(l["sz"]) for l in asks[:levels]), 2)
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        snap.status, snap.error = "missing", f"bad l2Book payload: {exc}"
        return
    snap.source = "hyperliquid l2Book"
    if snap.best_bid is None or snap.best_ask is None:
        snap.status, snap.error = "missing", "empty book side"


def apply_manual_snapshot(row: Optional[dict], snap: Snapshot) -> None:
    if row is None:
        snap.status, snap.error = "missing", "no manual snapshot row for this token"
        return
    try:
        snap.source_time = iso(parse_iso(row.get("observed_at_utc", "")))
    except ValueError as exc:
        snap.status, snap.error = "missing", f"observed_at_utc: {exc}"
        return
    snap.price_usd = num(row.get("price_usd"))
    snap.liquidity_usd = num(row.get("liquidity_usd"))
    snap.volume_h1_usd = num(row.get("volume_h1_usd"))
    snap.buys_h1 = count(row.get("buys_h1"))
    snap.sells_h1 = count(row.get("sells_h1"))
    snap.change_m5_pct = num(row.get("change_m5_pct"))
    snap.source = f"manual: {row.get('source', '')} (verified by {row.get('verified_by', '')})"
    if not row.get("source") or not row.get("verified_by"):
        snap.status, snap.error = "missing", "manual snapshot needs source and verified_by"
        return
    missing = [n for n in ("price_usd", "liquidity_usd", "volume_h1_usd", "buys_h1",
                           "sells_h1", "change_m5_pct") if getattr(snap, n) is None]
    if missing:
        snap.status, snap.error = "missing", "missing: " + ",".join(missing)


def check_freshness(snap: Snapshot, now: datetime, max_age: float) -> None:
    if snap.status != "ok":
        return
    ref = parse_iso(snap.source_time) if snap.source_time else parse_iso(snap.retrieved_at)
    age = (now - ref).total_seconds()
    if age < -60:
        snap.status, snap.error = "stale", f"timestamp {iso(ref)} is in the future"
    elif age > max_age:
        snap.status, snap.error = "stale", f"data age {int(age)}s > {int(max_age)}s"


# --------------------------------------------------------------------------- gates

def evaluate_gates(snap: Snapshot, closed_losses: int, g: dict) -> dict[str, tuple[bool, str]]:
    out: dict[str, tuple[bool, str]] = {}
    liq, vol, chg = snap.liquidity_usd, snap.volume_h1_usd, snap.change_m5_pct
    min_liq, min_vol = float(g["min_liquidity_usd"]), float(g["min_volume_h1_usd"])
    max_chg, ratio = float(g["max_change_m5_pct"]), float(g["max_sell_to_buy_ratio"])

    if liq is None:
        out["R1"] = (False, "liquidity missing")
    else:
        ok = liq >= min_liq
        out["R1"] = (ok, f"liquidity ${liq:,.0f} {'>=' if ok else '<'} ${min_liq:,.0f}")
    if vol is None:
        out["R2"] = (False, "1h volume missing")
    else:
        ok = vol > min_vol
        out["R2"] = (ok, f"1h volume ${vol:,.0f} {'>' if ok else '<='} ${min_vol:,.0f}")
    if chg is None:
        out["R3"] = (False, "5m change missing")
    else:
        ok = chg < max_chg
        out["R3"] = (ok, f"5m change {chg:+.2f}% {'<' if ok else '>='} +{max_chg:g}%")
    b, s = snap.buys_h1, snap.sells_h1
    if b is None or s is None:
        out["R4"] = (False, "1h buys/sells missing")
    elif b == 0:
        out["R4"] = (False, "zero 1h buys")
    else:
        ok = s < ratio * b
        out["R4"] = (ok, f"1h sells {s} {'<' if ok else '>='} {ratio:g} x buys {b}")
    max_losses = int(g["max_closed_losses"])
    ok = closed_losses < max_losses
    out["R5"] = (ok, f"{closed_losses} closed losses" + ("" if ok else " - blocked for session"))
    if snap.status != "ok":
        out["R6"] = (False, f"no verified market data ({snap.status}: {snap.error})")
    elif snap.kind not in ("dex", "manual"):
        out["R6"] = (False, "not a pool observation")
    else:
        out["R6"] = (True, f"verified observation from {snap.source}")
    return out


def gate_signature(gates: dict[str, tuple[bool, str]]) -> str:
    return ",".join(f"{r}={'P' if gates[r][0] else 'F'}" for r in RULES)


def rank_watch(results: list[tuple[Snapshot, dict]]) -> list[Snapshot]:
    watch = [s for s, g in results if s.kind != "book" and all(v[0] for v in g.values())]
    return sorted(watch, key=lambda s: (-(s.volume_h1_usd / s.liquidity_usd), -s.liquidity_usd))


# --------------------------------------------------------------------------- Jev reviewer

class JevReviewer:
    """Optional second reviewer. It can only BLOCK; it never overrides numeric gates.

    The TypeSafe API request/response shape is intentionally NOT hard-coded here
    because it was not verified against current documentation. Pass `api_call`
    (state_text, question) -> probability, implemented from the current TypeSafe
    docs. Until then an enabled reviewer fails closed (tickets are skipped).
    """

    QUESTION_A = ("Does the state contain complete verified evidence and a "
                  "documented setup?")
    QUESTION_B = "Is the entry based solely on a social post?"

    def __init__(self, cfg: dict, api_call: Optional[Callable[[str, str], Any]] = None):
        self.enabled = bool(cfg.get("enabled"))
        self.min_a = float(cfg["min_a"])
        self.max_b = float(cfg["max_b"])
        self.api_call = api_call

    def review(self, state: dict) -> tuple[bool, str, str]:
        """Return (allowed, label, detail). Without Jev, label MANUAL."""
        if not self.enabled:
            return True, "MANUAL", "Jev disabled; human review required and recorded"
        if not os.environ.get("TYPESAFE_API_KEY"):
            return False, "JEV", "Jev enabled but TYPESAFE_API_KEY is not set"
        if self.api_call is None:
            return False, "JEV", "Jev enabled but no TypeSafe API adapter configured"
        text = json.dumps(state, sort_keys=True, default=str)
        try:
            a = self._prob(self.api_call(text, self.QUESTION_A))
            b = self._prob(self.api_call(text, self.QUESTION_B))
        except Exception as exc:  # any reviewer error blocks; never logs secrets
            return False, "JEV", f"Jev error: {type(exc).__name__}"
        ok = a >= self.min_a and b <= self.max_b
        return ok, "JEV", f"A={a:.2f} (need >= {self.min_a:.2f}), B={b:.2f} (need <= {self.max_b:.2f})"

    @staticmethod
    def _prob(value: Any) -> float:
        p = num(value)
        if p is None or not (0.0 <= p <= 1.0):
            raise ValueError("invalid probability")
        return p


# --------------------------------------------------------------------------- desk

class Desk:
    def __init__(self, root: Path, config: Optional[dict] = None, http: Any = None,
                 now_fn: Callable[[], datetime] = utcnow,
                 sleep_fn: Callable[[float], None] = time.sleep,
                 jev: Optional[JevReviewer] = None, echo: Callable[[str], None] = print):
        self.root = Path(root)
        self.cfg = merge(DEFAULT_CONFIG, config) if config is not None else load_config(self.root / "config.json")
        validate_config(self.cfg)
        self.out = self.root / self.cfg["output_dir"]
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "raw").mkdir(exist_ok=True)
        self.now = now_fn
        self.sleep = sleep_fn
        self.http = http or HttpClient(self.cfg["http"], sleep_fn)
        self.jev = jev or JevReviewer(self.cfg["jev"])
        self.echo = echo
        self.state_path = self.out / "state.json"
        self.state = self._load_state()

    # ---- persistence
    def _load_state(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        cash = float(self.cfg["paper"]["starting_cash"])
        return {
            "version": 1, "session_started_at": iso(self.now()), "starting_cash": cash,
            "cash": cash, "peak_equity": cash, "halted": False, "entries_stopped": False,
            "positions": {}, "closed": [], "used_approvals": {}, "snapshots": {},
            "last_cycle_at": "", "trade_seq": 0,
        }

    def save(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.state_path)
        self._write_trades()

    # ---- collection
    def collect(self, persist: bool = True) -> list[Snapshot]:
        now = self.now()
        items = load_watchlist(self.root / self.cfg["watchlist_file"])
        manual_rows = self._latest_manual_rows()
        snaps = []
        for item in items:
            sid = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{short_hash(item.key)}"
            kind = "book" if item.is_book else ("manual" if item.pair_id.upper() == MANUAL_PAIR else "dex")
            snap = Snapshot(sid, iso(now), list(item.floors), item.chain, item.token_id,
                            item.pair_id, item.label, kind)
            payload: Any = None
            try:
                if kind == "book":
                    payload = self.http.post_info({"type": "l2Book", "coin": item.token_id})
                    parse_book_payload(payload, int(self.cfg["hyperliquid"]["depth_levels"]), snap)
                elif kind == "manual":
                    row = manual_rows.get(item.key)
                    payload = row
                    apply_manual_snapshot(row, snap)
                else:
                    payload = self.http.get_json(f"{DEX_PAIRS_PREFIX}{item.chain}/{item.pair_id}")
                    parse_dex_payload(payload, item, snap)
            except ExecutionBlocked:
                raise
            except Exception as exc:
                snap.status, snap.error = "error", f"{type(exc).__name__}: {exc}"[:300]
            check_freshness(snap, now, float(self.cfg["gates"]["max_data_age_seconds"]))
            if persist and payload is not None:
                raw = self.out / "raw" / f"{sid}.json"
                raw.write_text(json.dumps({"retrieved_at": iso(now), "payload": payload}, default=str),
                               encoding="utf-8")
                snap.raw_path = str(raw.relative_to(self.root))
            snaps.append(snap)
        if persist:
            append_csv(self.out / "snapshots.csv", SNAPSHOT_FIELDS, [s.row() for s in snaps])
        return snaps

    def _latest_manual_rows(self) -> dict[str, dict]:
        latest: dict[str, tuple[datetime, dict]] = {}
        for row in read_csv(self.root / self.cfg["manual_snapshots_file"]):
            try:
                t = parse_iso(row.get("observed_at_utc", ""))
            except ValueError:
                continue
            k = token_key(row.get("chain", ""), row.get("token_id", ""))
            if k not in latest or t > latest[k][0]:
                latest[k] = (t, row)
        return {k: v[1] for k, v in latest.items()}

    def closed_losses(self, key: str) -> int:
        return sum(1 for t in self.state["closed"] if t["key"] == key and t["net_pnl"] < 0)

    # ---- scan
    def scan(self) -> list[tuple[Snapshot, dict]]:
        snaps = self.collect()
        results, decisions = [], []
        for s in snaps:
            if s.kind == "book":
                gates: dict = {}
                action = "OBSERVE"
                reason = (f"observation only: bid {s.best_bid} / ask {s.best_ask}; "
                          f"top-book depth bid ${s.bid_depth_usd} ask ${s.ask_depth_usd} (not pool liquidity)")
                if s.status != "ok":
                    reason = f"{s.status}: {s.error}"
            else:
                gates = evaluate_gates(s, self.closed_losses(s.key), self.cfg["gates"])
                failed = [r for r in RULES if not gates[r][0]]
                action = "SKIP" if failed else "WATCH"
                reason = "; ".join(f"{r} {gates[r][1]}" for r in failed) if failed else "all six numeric/evidence gates pass"
                self.state["snapshots"][s.snapshot_id] = {
                    "key": s.key, "retrieved_at": s.retrieved_at, "passed": not failed,
                    "sig": gate_signature(gates), "price": s.price_usd,
                }
            results.append((s, gates))
            decisions.append(self._decision(s, action, reason, gates, detail="; ".join(s.notes)))
        ranked = rank_watch(results)
        for i, s in enumerate(ranked, start=1):
            for d in decisions:
                if d["snapshot_id"] == s.snapshot_id:
                    d["detail"] = (f"rank {i} vol/liq={s.volume_h1_usd / s.liquidity_usd:.2f}; "
                                   f"WATCH is not an entry. " + d["detail"]).strip()
        append_csv(self.out / "decisions.csv", DECISION_FIELDS, decisions)
        return results

    def _decision(self, s: Optional[Snapshot], action: str, reason: str,
                  gates: Optional[dict] = None, detail: str = "", review_label: str = "",
                  floor: str = "", chain: str = "", token: str = "") -> dict:
        gates = gates or {}
        d = {
            "time_utc": iso(self.now()), "action": action, "reason": reason, "detail": detail,
            "review_label": review_label,
            "floor": s.floors[0] if s else floor, "also_on": "|".join(s.floors[1:]) if s else "",
            "chain": s.chain if s else chain, "token_id": s.token_id if s else token,
            "snapshot_id": s.snapshot_id if s else "",
        }
        for r in RULES:
            d[r] = ("PASS" if gates[r][0] else "FAIL") if r in gates else ""
        return d

    # ---- equity
    def _costs(self) -> tuple[float, float, float]:
        p = self.cfg["paper"]
        return float(p["fee_pct_per_side"]), float(p["slippage_pct_per_side"]), float(p["fixed_fee_per_side"])

    def equity(self) -> tuple[float, float, float]:
        fee, slip, fixed = self._costs()
        open_value = 0.0
        exposure = 0.0
        for pos in self.state["positions"].values():
            open_value += max(pos["units"] * pos["last_mark_price"] * (1 - fee - slip) - fixed, 0.0)
            exposure += pos["units"] * pos["entry_obs_price"]
        return self.state["cash"] + open_value, open_value, exposure

    def record_equity(self) -> float:
        eq, open_value, exposure = self.equity()
        self.state["peak_equity"] = max(self.state["peak_equity"], eq)
        dd = (self.state["peak_equity"] - eq) / self.state["peak_equity"] if self.state["peak_equity"] else 0
        append_csv(self.out / "equity.csv", EQUITY_FIELDS, [{
            "time_utc": iso(self.now()), "cash": round(self.state["cash"], 6),
            "open_value": round(open_value, 6), "equity": round(eq, 6),
            "exposure": round(exposure, 6), "open_positions": len(self.state["positions"]),
            "peak_equity": round(self.state["peak_equity"], 6), "drawdown_pct": round(dd * 100, 4),
            "halted": self.state["halted"], "entries_stopped": self.state["entries_stopped"],
        }])
        return eq

    # ---- sizing
    def size_position(self, price: float, stop: float) -> tuple[float, str]:
        p = self.cfg["paper"]
        fee, slip, fixed = self._costs()
        eq, _, exposure = self.equity()
        if len(self.state["positions"]) >= int(p["max_positions"]):
            return 0.0, f"max {p['max_positions']} open positions reached"
        risk_per_unit = (price - stop) + price * 2 * (fee + slip)
        risk_budget = eq * float(p["max_planned_loss_pct"]) - 2 * fixed
        if risk_per_unit <= 0 or risk_budget <= 0:
            return 0.0, "planned-loss budget cannot cover modeled costs"
        caps = {
            "risk": risk_budget / risk_per_unit,
            "token": eq * float(p["max_token_pct"]) / price,
            "exposure": (eq * float(p["max_total_exposure_pct"]) - exposure) / price,
            "cash": (self.state["cash"] - fixed) / (price * (1 + fee + slip)),
        }
        binding = min(caps, key=caps.get)
        units = round_units(caps[binding])
        detail = ", ".join(f"{k}={max(v, 0):.4f}" for k, v in caps.items())
        if units <= 0:
            return 0.0, f"no room under {binding} cap ({detail})"
        return units, f"units limited by {binding} cap ({detail})"

    # ---- paper step
    def paper_step(self) -> None:
        now = self.now()
        interval = float(self.cfg["interval_seconds"])
        if self.state["last_cycle_at"]:
            gap = (now - parse_iso(self.state["last_cycle_at"])).total_seconds()
            if gap > 1.5 * interval:
                append_csv(self.out / "decisions.csv", DECISION_FIELDS, [self._decision(
                    None, "GAP", f"{int(gap)}s since previous cycle; missed intervals are not back-filled")])
        self.state["last_cycle_at"] = iso(now)
        results = self.scan()
        by_key = {s.key: (s, g) for s, g in results}
        self._manage_positions(by_key, close_all=False)
        eq, _, _ = self.equity()
        halt_at = self.state["starting_cash"] * (1 - float(self.cfg["paper"]["halt_drawdown_pct"]))
        if not self.state["halted"] and eq <= halt_at:
            self.state["halted"] = True
            append_csv(self.out / "decisions.csv", DECISION_FIELDS, [self._decision(
                None, "HALT", f"equity {eq:.2f} <= {halt_at:.2f}; no new entries this session")])
        self._process_approvals(by_key)
        self.record_equity()
        self.save()

    def _manage_positions(self, by_key: dict, close_all: bool) -> None:
        fee, slip, fixed = self._costs()
        rows = []
        for tid, pos in list(self.state["positions"].items()):
            snap = by_key.get(pos["key"], (None, None))[0]
            if snap is None or snap.status != "ok" or snap.price_usd is None:
                why = "not in watchlist" if snap is None else f"{snap.status}: {snap.error}"
                rows.append(self._decision(snap, "UNRESOLVED", f"{tid} no fresh quote ({why}); position stays OPEN",
                                           floor=pos["floor"], chain=pos["chain"], token=pos["token_id"]))
                continue
            price = snap.price_usd
            pos["last_mark_price"] = price
            pos["last_mark_at"] = snap.retrieved_at
            reason = ""
            if price <= pos["stop"]:
                reason = "STOP"
            elif price >= pos["target"]:
                reason = "TARGET"
            elif close_all:
                reason = "SESSION_END"
            if not reason:
                continue
            exit_fill = price * (1 - slip)
            proceeds = pos["units"] * exit_fill
            exit_fee = proceeds * fee + fixed
            self.state["cash"] += proceeds - exit_fee
            costs = pos["entry_costs"] + exit_fee + pos["units"] * price * slip
            net = proceeds - exit_fee - pos["entry_outlay"]
            pos.update({
                "closed_at": snap.retrieved_at, "exit_obs_price": price, "exit_fill_price": exit_fill,
                "exit_reason": reason, "costs": round(costs, 6), "net_pnl": round(net, 6), "status": "CLOSED",
            })
            self.state["closed"].append(pos)
            del self.state["positions"][tid]
            rows.append(self._decision(snap, "EXIT", f"{tid} {reason} at observed {price:g} "
                                       f"(fill {exit_fill:g}); net P&L {net:+.4f}",
                                       detail="stop exits use the observed (adverse) price, not the stop level"))
        append_csv(self.out / "decisions.csv", DECISION_FIELDS, rows)

    # ---- approvals -> paper tickets
    def load_approvals(self) -> list[dict]:
        return read_csv(self.root / self.cfg["approvals_file"])

    def _process_approvals(self, by_key: dict) -> None:
        rows = []
        for ap in self.load_approvals():
            aid = ap.get("approval_id") or f"row-{short_hash(json.dumps(ap, sort_keys=True))}"
            if aid in self.state["used_approvals"]:
                continue
            outcome, reason, label, snap = self._evaluate_ticket(ap, by_key)
            action = {"FILLED": "TICKET_FILLED", "WAIT": "TICKET_UNFILLED",
                      "SKIPPED": "TICKET_SKIPPED", "EXPIRED": "TICKET_EXPIRED"}[outcome]
            if outcome != "WAIT":
                self.state["used_approvals"][aid] = {"outcome": outcome, "at": iso(self.now())}
            rows.append(self._decision(snap, action, f"{aid}: {reason}", review_label=label,
                                       chain=ap.get("chain", ""), token=ap.get("token_id", "")))
            # persist after every terminal outcome so a crash cannot double-fill
            if outcome != "WAIT":
                self.save()
        append_csv(self.out / "decisions.csv", DECISION_FIELDS, rows)

    def _evaluate_ticket(self, ap: dict, by_key: dict) -> tuple[str, str, str, Optional[Snapshot]]:
        now = self.now()
        missing = [f for f in APPROVAL_FIELDS if not ap.get(f)]
        if missing:
            return "SKIPPED", "approval incomplete: " + ",".join(missing), "", None
        if self.state["entries_stopped"] or self.state["halted"]:
            return "SKIPPED", "entries stopped for this session", "", None
        try:
            approved_at = parse_iso(ap["approved_at_utc"])
        except ValueError as exc:
            return "SKIPPED", f"approved_at_utc invalid: {exc}", "", None
        entry, stop, target = num(ap["entry_trigger"]), num(ap["stop"]), num(ap["target"])
        trig = ap["trigger_type"].lower()
        if None in (entry, stop, target) or not (0 < stop < entry < target):
            return "SKIPPED", "need 0 < stop < entry_trigger < target", "", None
        if trig not in ("at_or_above", "at_or_below"):
            return "SKIPPED", "trigger_type must be at_or_above or at_or_below", "", None
        if ap["contract_reviewed"].lower() != "yes":
            return "SKIPPED", "manual contract safety review not confirmed", "", None
        if ap["social_only"].lower() != "no":
            return "SKIPPED", "R6: setup relies only on a social post (or unanswered)", "", None
        key = token_key(ap["chain"], ap["token_id"])
        ref = self.state["snapshots"].get(ap["snapshot_id"])
        if ref is None or ref["key"] != key:
            return "SKIPPED", "snapshot_id unknown or for a different token", "", None
        if approved_at < parse_iso(ref["retrieved_at"]):
            return "SKIPPED", "approval predates its snapshot", "", None
        if not ref["passed"]:
            return "SKIPPED", f"approved snapshot failed gates ({ref['sig']})", "", None
        if (now - approved_at).total_seconds() > float(self.cfg["approval"]["ttl_seconds"]):
            return "EXPIRED", "approval older than TTL without a fill", "", None
        snap, gates = by_key.get(key, (None, None))
        if snap is None or snap.status != "ok":
            return "WAIT", "no fresh quote this cycle", "", snap
        if parse_iso(snap.retrieved_at) <= approved_at:
            return "WAIT", "waiting for a quote observed after approval", "", snap
        sig = gate_signature(gates)
        if sig != ref["sig"]:
            return "EXPIRED", f"gate conditions changed ({ref['sig']} -> {sig})", "", snap
        if key in {p["key"] for p in self.state["positions"].values()}:
            return "SKIPPED", "already holding this token", "", snap
        price = snap.price_usd
        if price <= stop:
            return "SKIPPED", f"observed {price:g} at/below stop {stop:g}", "", snap
        met = price >= entry if trig == "at_or_above" else price <= entry
        if not met:
            return "WAIT", f"trigger {trig} {entry:g} not met (observed {price:g})", "", snap
        ok, label, detail = self.jev.review({
            "snapshot": snap.row(), "gates": {r: gates[r][1] for r in RULES},
            "setup": {k: ap[k] for k in ("trigger_type", "entry_trigger", "stop", "target", "setup_note")},
            "contract_reviewed": ap["contract_reviewed"], "social_only": ap["social_only"],
        })
        if not ok:
            return "SKIPPED", f"review blocked: {detail}", label, snap
        units, why = self.size_position(price, stop)
        if units <= 0:
            return "SKIPPED", why, label, snap
        self._open(ap, snap, units, stop, target, label)
        return "FILLED", f"{units:g} units at observed {price:g}; {why}; {detail}", label, snap

    def _open(self, ap: dict, snap: Snapshot, units: float, stop: float, target: float, label: str) -> None:
        fee, slip, fixed = self._costs()
        fill = snap.price_usd * (1 + slip)
        notional = units * fill
        entry_fee = notional * fee + fixed
        self.state["cash"] -= notional + entry_fee
        self.state["trade_seq"] += 1
        tid = f"T{self.state['trade_seq']:04d}"
        self.state["positions"][tid] = {
            "trade_id": tid, "approval_id": ap["approval_id"], "key": snap.key,
            "floor": snap.floors[0], "chain": snap.chain, "token_id": snap.token_id,
            "review_label": label, "opened_at": snap.retrieved_at,
            "entry_obs_price": snap.price_usd, "entry_fill_price": fill, "units": units,
            "stop": stop, "target": target, "last_mark_price": snap.price_usd,
            "entry_outlay": notional + entry_fee,
            "entry_costs": entry_fee + units * snap.price_usd * slip, "status": "OPEN",
        }
        # journal shows costs incurred so far; closing replaces this with the round-trip total
        self.state["positions"][tid]["costs"] = round(self.state["positions"][tid]["entry_costs"], 6)

    def _write_trades(self) -> None:
        rows = list(self.state["closed"]) + list(self.state["positions"].values())
        write_csv(self.out / "trades.csv", TRADE_FIELDS, rows)

    # ---- session
    def end_session(self) -> None:
        self.state["entries_stopped"] = True
        results = self.scan()
        by_key = {s.key: (s, g) for s, g in results}
        close = self.cfg["paper"]["end_of_session"] == "close"
        self._manage_positions(by_key, close_all=close)
        append_csv(self.out / "decisions.csv", DECISION_FIELDS, [self._decision(
            None, "END", f"session ended; entries stopped; {len(self.state['positions'])} position(s) remain OPEN")])
        self.record_equity()
        self.save()

    def run(self, minutes: float) -> None:
        interval = float(self.cfg["interval_seconds"])
        end = self.now() + timedelta(minutes=minutes)
        next_at = self.now()
        while self.now() < end:
            wait = (next_at - self.now()).total_seconds()
            if wait > 0:
                self.sleep(min(wait, (end - self.now()).total_seconds()))
                if self.now() >= end:
                    break
            self.echo(f"[{iso(self.now())}] cycle")
            try:
                self.paper_step()
            except ExecutionBlocked:
                raise
            except Exception as exc:  # keep the log, pause this cycle, continue
                self.echo(f"cycle failed: {type(exc).__name__}: {exc}")
            next_at += timedelta(seconds=interval)
            while next_at <= self.now():
                next_at += timedelta(seconds=interval)
        self.end_session()
        self.echo(f"session ended at {iso(self.now())}")


# --------------------------------------------------------------------------- report

def build_report(desk: Desk) -> Path:
    out = desk.out
    decisions = read_csv(out / "decisions.csv")
    equity = read_csv(out / "equity.csv")
    trades = read_csv(out / "trades.csv")
    e = html.escape

    latest: dict[str, dict] = {}
    for d in decisions:
        if d["action"] in ("WATCH", "SKIP", "OBSERVE"):
            latest[token_key(d["chain"], d["token_id"])] = d
    rejections: dict[str, dict[str, int]] = {f: {} for f in FLOORS}
    seen: dict[str, set] = {f: set() for f in FLOORS}
    for d in decisions:
        if d["action"] in ("WATCH", "SKIP", "OBSERVE") and d["floor"] in seen:
            seen[d["floor"]].add(token_key(d["chain"], d["token_id"]))
        if d["action"] == "SKIP" and d["floor"] in rejections:
            for r in RULES:
                if d.get(r) == "FAIL":
                    rejections[d["floor"]][r] = rejections[d["floor"]].get(r, 0) + 1

    cards = []
    for f in FLOORS:
        rows = [d for d in latest.values() if d["floor"] == f]
        body = "".join(
            f"<tr><td>{e(d['token_id'][:14])}</td><td>{e(d['chain'])}</td>"
            f"<td class='{e(d['action'].lower())}'>{e(d['action'])}</td><td>{e(d['reason'])}</td></tr>"
            for d in rows) or "<tr><td colspan=4 class='muted'>No observations yet</td></tr>"
        rej = ", ".join(f"{r} {RULE_NAMES[r]}: {n}" for r, n in sorted(rejections[f].items())) or "none"
        cards.append(
            f"<section class='card'><h2>{e(f)}</h2>"
            f"<p class='muted'>{len(seen[f])} unique token(s) screened &middot; rejections by rule: {e(rej)}</p>"
            f"<table><tr><th>Token</th><th>Chain</th><th>Latest</th><th>Reason</th></tr>{body}</table></section>")

    eq_vals = [float(r["equity"]) for r in equity if r.get("equity")]
    svg = ""
    if len(eq_vals) >= 2:
        lo, hi = min(eq_vals), max(eq_vals)
        span = (hi - lo) or 1.0
        pts = " ".join(f"{i * 600 / (len(eq_vals) - 1):.1f},{110 - (v - lo) / span * 100:.1f}"
                       for i, v in enumerate(eq_vals))
        svg = (f"<svg viewBox='0 0 600 120' preserveAspectRatio='none' role='img' aria-label='Equity curve'>"
               f"<polyline fill='none' stroke='currentColor' stroke-width='2' vector-effect='non-scaling-stroke' points='{pts}'/></svg>"
               f"<p class='muted'>min ${lo:.2f} &middot; max ${hi:.2f}</p>")
    peak, mdd = 0.0, 0.0
    for v in eq_vals:
        peak = max(peak, v)
        mdd = max(mdd, (peak - v) / peak if peak else 0)
    last = equity[-1] if equity else {}
    closed = [t for t in trades if t["status"] == "CLOSED"]
    realized = sum(float(t["net_pnl"] or 0) for t in closed)
    costs = sum(float(t["costs"] or 0) for t in closed)
    stats = (f"Start ${desk.state['starting_cash']:.2f} &middot; Equity ${float(last.get('equity', desk.state['cash'])):.2f}"
             f" &middot; Cash ${desk.state['cash']:.2f} &middot; Open {len(desk.state['positions'])}"
             f" &middot; Realized P&amp;L {'-' if realized < 0 else '+'}${abs(realized):.2f} &middot; Modeled costs (closed) ${costs:.2f}"
             f" &middot; Max drawdown {mdd * 100:.2f}%"
             f" &middot; Wins {sum(float(t['net_pnl'] or 0) > 0 for t in closed)} / Losses "
             f"{sum(float(t['net_pnl'] or 0) < 0 for t in closed)}")
    trade_rows = "".join(
        "<tr>" + "".join(f"<td>{e(str(t.get(k, '')))}</td>" for k in
                         ("trade_id", "floor", "token_id", "review_label", "opened_at", "entry_fill_price",
                          "units", "stop", "target", "exit_reason", "net_pnl", "status")) + "</tr>"
        for t in trades) or "<tr><td colspan=12 class='muted'>No paper trades</td></tr>"
    log = "".join(
        f"<tr><td>{e(d['time_utc'])}</td><td>{e(d['floor'])}</td><td>{e(d['token_id'][:14])}</td>"
        f"<td>{e(d['action'])}</td><td>{e(d['reason'])}</td></tr>" for d in reversed(decisions[-200:]))

    doc = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Four-floor paper desk report</title>
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<style>
body{{font:14px/1.45 system-ui,sans-serif;margin:24px;color:#1d1d1f;background:#fafafa}}
h1{{font-size:20px}} h2{{font-size:16px;margin:0 0 4px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(380px,1fr));gap:16px}}
.card{{background:#fff;border:1px solid #ddd;border-radius:8px;padding:14px;overflow:auto}}
table{{border-collapse:collapse;width:100%;font-size:12px}} td,th{{border-bottom:1px solid #eee;padding:4px 6px;text-align:left;vertical-align:top}}
.muted{{color:#777}} .watch{{color:#0a6b2d;font-weight:600}} .skip{{color:#a3261b}} .observe{{color:#2457a6}}
svg{{width:100%;height:120px;color:#2457a6}}
.banner{{background:#fff4d6;border:1px solid #e8c46a;padding:8px 12px;border-radius:6px}}
@media (prefers-color-scheme:dark){{body{{background:#141414;color:#eee}}.card{{background:#1e1e1e;border-color:#333}}td,th{{border-color:#2a2a2a}}.banner{{background:#3a2f12;border-color:#6b5a26}}}}
</style></head><body>
<h1>Four-floor paper research desk</h1>
<p class="banner">PAPER ONLY. Simulated fills from observed quotes with modeled costs. Not live performance. Generated {e(iso(desk.now()))}; session started {e(desk.state['session_started_at'])}.</p>
<p>{stats}</p>
<div class="grid">{''.join(cards)}</div>
<section class="card" style="margin-top:16px"><h2>Equity</h2>{svg or "<p class='muted'>Not enough points yet</p>"}</section>
<section class="card" style="margin-top:16px"><h2>Paper trades</h2><table><tr><th>ID</th><th>Floor</th><th>Token</th><th>Review</th><th>Opened</th><th>Entry fill</th><th>Units</th><th>Stop</th><th>Target</th><th>Exit</th><th>Net P&amp;L</th><th>Status</th></tr>{trade_rows}</table></section>
<section class="card" style="margin-top:16px"><h2>Activity log (latest 200)</h2><table><tr><th>UTC</th><th>Floor</th><th>Token</th><th>Action</th><th>Reason</th></tr>{log}</table></section>
</body></html>"""
    path = out / "report.html"
    path.write_text(doc, encoding="utf-8")
    return path


# --------------------------------------------------------------------------- CLI

def cmd_check_data(desk: Desk) -> int:
    snaps = desk.collect(persist=False)
    if not snaps:
        print("watchlist is empty")
        return 1
    bad = 0
    for s in snaps:
        if s.kind == "book":
            vals = f"bid={s.best_bid} ask={s.best_ask} depth_bid=${s.bid_depth_usd} depth_ask=${s.ask_depth_usd}"
        else:
            vals = (f"price={s.price_usd} liq={s.liquidity_usd} vol1h={s.volume_h1_usd} "
                    f"buys={s.buys_h1} sells={s.sells_h1} m5={s.change_m5_pct}")
        print(f"{s.status.upper():8} {'|'.join(s.floors):18} {s.chain}:{s.token_id[:16]:16} {vals} {s.error}")
        bad += s.status != "ok"
    print(f"{len(snaps) - bad}/{len(snaps)} sources OK")
    return 0 if bad == 0 else 2


def cmd_scan(desk: Desk) -> int:
    results = desk.scan()
    desk.save()
    for s, g in results:
        if s.kind == "book":
            print(f"OBSERVE  Hyperliquid  {s.token_id:8} bid={s.best_bid} ask={s.best_ask} {s.status}")
            continue
        verdict = "WATCH" if all(v[0] for v in g.values()) else "SKIP"
        fails = "; ".join(f"{r}:{g[r][1]}" for r in RULES if not g[r][0])
        print(f"{verdict:8} {s.floors[0]:12} {s.chain}:{s.token_id[:16]:16} {s.snapshot_id} {fails}")
    ranked = rank_watch(results)
    if ranked:
        print("\nWATCH ranking (vol/liq desc, then liquidity). WATCH is not an entry:")
        for i, s in enumerate(ranked, 1):
            print(f" {i}. {s.chain}:{s.token_id} snapshot={s.snapshot_id} "
                  f"vol/liq={s.volume_h1_usd / s.liquidity_usd:.2f} liq=${s.liquidity_usd:,.0f}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Four-floor PAPER research desk (no trading, no keys).")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent), help="project folder")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check-data", help="fetch every watchlist source once and print status")
    sub.add_parser("scan", help="collect, apply the six gates, log WATCH/SKIP/OBSERVE")
    sub.add_parser("paper-step", help="scan, manage paper positions, process approvals once")
    r = sub.add_parser("run", help="repeat paper-step every interval, then end the session")
    r.add_argument("--minutes", type=float, required=True)
    sub.add_parser("report", help="write output/report.html")
    sub.add_parser("new-session", help="archive output/ and start a fresh $150 session")
    args = ap.parse_args(argv)
    root = Path(args.root)

    if args.cmd == "new-session":
        cfg = load_config(root / "config.json")
        out = root / cfg["output_dir"]
        if out.exists() and any(p.name != "archive" for p in out.iterdir()):
            dest = out / "archive" / utcnow().strftime("%Y%m%dT%H%M%SZ")
            dest.mkdir(parents=True)
            for p in list(out.iterdir()):
                if p.name != "archive":
                    shutil.move(str(p), dest / p.name)
            print(f"archived previous session to {dest}")
        Desk(root).save()
        print("new session initialised")
        return 0

    desk = Desk(root)
    if args.cmd == "check-data":
        return cmd_check_data(desk)
    if args.cmd == "scan":
        return cmd_scan(desk)
    if args.cmd == "paper-step":
        desk.paper_step()
        eq, _, exp = desk.equity()
        print(f"equity ${eq:.2f}, exposure ${exp:.2f}, open {len(desk.state['positions'])}; "
              f"see {desk.out / 'decisions.csv'}")
        return 0
    if args.cmd == "run":
        if args.minutes <= 0:
            ap.error("--minutes must be > 0")
        if desk.state["entries_stopped"]:
            print("This session already ended. Run `new-session` to start another.")
            return 1
        desk.run(args.minutes)
        print(f"report: {build_report(desk)}")
        return 0
    if args.cmd == "report":
        print(build_report(desk))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
