#!/usr/bin/env python3
"""
Generates market_prices.json for https://erushic.github.io/auto-advisor-db/market_prices.json
using keyless/free sources and dynamically covering every car in cars_db.json and batches/*.json:
  - Live ECB EUR -> USD rate from api.frankfurter.app (keyless)
  - Ukraine (ua_usd): keyless public AUTO.RIA catalog (/api/categories/1/marks & /models)
    + search PINIA JSON extraction (1 request per unique model/year range, IQR outlier-trimmed)
  - USA (us_usd): optional open CarGurus dataset CSV (CARGURUS_CSV_PATH)
"""

from __future__ import annotations

import csv
import datetime as dt
import gzip
import http.client
import json
import os
import re
import statistics
import threading
import time
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
FRANKFURTER_URL = "https://api.frankfurter.app/latest?from=EUR&to=USD"
AUTO_RIA_MARKS_URL = "https://auto.ria.com/api/categories/1/marks"

# Safety thresholds to prevent corrupted/blocked scrapes from overwriting valid data
MIN_VALID_PRICE_USD = 1500
MAX_VALID_PRICE_USD = 250_000
MAX_MEDIAN_SHIFT_RATIO = 0.40  # Reject >40% jump vs previous median as likely wrong model/currency
MIN_UA_SUCCESS_RATIO = 0.20    # Abort write if <20% of attempted cars updated during active UA scrape

# Performance / rate-limit defaults (override via env vars in workflow if needed)
HTTP_TIMEOUT = max(3, int(os.getenv("HTTP_TIMEOUT") or "10"))
UA_MAX_WORKERS = max(1, int(os.getenv("UA_MAX_WORKERS") or "4"))
UA_MIN_INTERVAL = max(0.0, float(os.getenv("UA_MIN_INTERVAL") or "0.20"))
UA_MAX_CONSECUTIVE_FAILS = max(3, int(os.getenv("UA_MAX_CONSECUTIVE_FAILS") or "12"))


def log(message: str) -> None:
    print(message, flush=True)


class HttpStatusError(Exception):
    def __init__(self, status: int, url: str) -> None:
        super().__init__(f"HTTP {status} for {url}")
        self.status = status
        self.url = url


class RateLimiter:
    """Spaces request starts smoothly across threads to avoid burst rate limits."""

    def __init__(self, min_interval: float) -> None:
        self.min_interval = max(0.0, min_interval)
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def wait(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            if now < self._next_allowed:
                sleep_for = self._next_allowed - now
                self._next_allowed += self.min_interval
            else:
                sleep_for = 0.0
                self._next_allowed = now + self.min_interval
        if sleep_for > 0:
            time.sleep(sleep_for)


class CircuitBreaker:
    """Stops hammering AUTO.RIA if the runner IP gets rate-limited or blocked."""

    def __init__(self, max_consecutive_failures: int) -> None:
        self.max_consecutive_failures = max_consecutive_failures
        self._lock = threading.Lock()
        self._consecutive = 0
        self.tripped = threading.Event()

    def record_success(self) -> None:
        with self._lock:
            self._consecutive = 0

    def record_failure(self, status: int | None = None, is_timeout: bool = False) -> None:
        if not is_timeout and status not in (403, 429, 503):
            return
        with self._lock:
            self._consecutive += 1
            if self._consecutive >= self.max_consecutive_failures and not self.tripped.is_set():
                self.tripped.set()
                log(
                    f"[UA] Circuit breaker tripped after {self._consecutive} consecutive "
                    "blocks/timeouts; skipping remaining UA requests."
                )


class KeepAliveHttpClient:
    """Thread-local HTTP/HTTPS client with keep-alive, gzip, and redirect support."""

    def __init__(self, timeout: int = HTTP_TIMEOUT) -> None:
        self.timeout = timeout
        self._local = threading.local()

    def _conns(self) -> dict[tuple[str, str, int], http.client.HTTPConnection]:
        conns = getattr(self._local, "conns", None)
        if conns is None:
            conns = {}
            self._local.conns = conns
        return conns

    def _drop_conn(self, key: tuple[str, str, int]) -> None:
        conn = self._conns().pop(key, None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _get_conn(self, scheme: str, host: str, port: int, timeout: int) -> http.client.HTTPConnection:
        key = (scheme, host, port)
        conns = self._conns()
        conn = conns.get(key)
        if conn is None:
            if scheme == "https":
                conn = http.client.HTTPSConnection(host, port, timeout=timeout)
            else:
                conn = http.client.HTTPConnection(host, port, timeout=timeout)
            conns[key] = conn
        else:
            conn.timeout = timeout
        return conn

    def get_text(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: int | None = None,
        max_redirects: int = 5,
    ) -> str:
        req_timeout = timeout or self.timeout
        req_headers = {
            "User-Agent": USER_AGENT,
            "Accept-Language": "uk,ru;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip",
            "Connection": "keep-alive",
        }
        if headers:
            req_headers.update(headers)

        current_url = url
        for _ in range(max_redirects + 1):
            parsed = urllib.parse.urlsplit(current_url)
            scheme = parsed.scheme.lower()
            if scheme not in ("http", "https") or not parsed.hostname:
                raise ValueError(f"Unsupported URL: {current_url}")
            host = parsed.hostname
            port = parsed.port or (443 if scheme == "https" else 80)
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"
            key = (scheme, host, port)

            for attempt in range(2):
                try:
                    conn = self._get_conn(scheme, host, port, req_timeout)
                    conn.request("GET", path, headers=req_headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                    conn_hdr = (resp.getheader("Connection") or "").lower()
                    if conn_hdr == "close":
                        self._drop_conn(key)
                    break
                except (
                    http.client.RemoteDisconnected,
                    http.client.BadStatusLine,
                    BrokenPipeError,
                    ConnectionResetError,
                ):
                    self._drop_conn(key)
                    if attempt == 1:
                        raise
                except Exception:
                    self._drop_conn(key)
                    raise

            status = resp.status
            if status in (301, 302, 303, 307, 308):
                location = resp.getheader("Location")
                if not location:
                    raise HttpStatusError(status, current_url)
                current_url = urllib.parse.urljoin(current_url, location)
                continue

            if status >= 400:
                raise HttpStatusError(status, current_url)

            encoding = (resp.getheader("Content-Encoding") or "").lower()
            if "gzip" in encoding:
                raw = gzip.decompress(raw)
            return raw.decode("utf-8", errors="replace")

        raise RuntimeError(f"Too many redirects for {url}")


HTTP = KeepAliveHttpClient()


def strip_accents(value: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", value) if not unicodedata.combining(ch))


def compact(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", strip_accents(value).lower())


def clean_model_candidates(brand: str, model: str) -> list[str]:
    m = strip_accents(model).strip()
    b = strip_accents(brand).strip()
    m = re.sub(rf"^{re.escape(b)}\s+", "", m, flags=re.I)
    m = re.sub(r"\(.*?\)", " ", m).strip()

    parts = [p.strip() for p in m.split("/") if p.strip()]
    candidates: list[str] = []
    for base in [m] + parts:
        candidates.append(base)
        candidates.append(re.sub(r"\belectric\b", "EV", base, flags=re.I))
        candidates.append(re.sub(r"\bplug-in hybrid\b", "PHEV", base, flags=re.I))
        stripped = re.sub(r"\b(electric|ev|hybrid|phev|plug-in|e-hybrid)\b", " ", base, flags=re.I)
        stripped = " ".join(stripped.split())
        if stripped:
            candidates.append(stripped)
        tokens = stripped.split()
        if len(tokens) >= 2:
            candidates.append(" ".join(tokens[:-1]))
    return list(dict.fromkeys(c for c in candidates if c))


def fetch_fx_eur_usd(previous_fx: float | None = None) -> float:
    try:
        data = json.loads(HTTP.get_text(FRANKFURTER_URL))
        rate = float(data["rates"]["USD"])
        if 0.80 <= rate <= 1.50:
            return round(rate, 4)
    except Exception as exc:
        log(f"[FX] Fallback rate used due to: {exc}")
    if previous_fx and 0.80 <= previous_fx <= 1.50:
        return previous_fx
    return 1.09


def trim_outliers_and_summarize(prices: list[int], source: str) -> dict[str, Any] | None:
    clean = sorted(p for p in prices if MIN_VALID_PRICE_USD <= p <= MAX_VALID_PRICE_USD)
    if len(clean) < 3:
        return None
    if len(clean) >= 5:
        quartiles = statistics.quantiles(clean, n=4)
        q1, _, q3 = quartiles[0], quartiles[1], quartiles[2]
        iqr = q3 - q1
        filtered = [p for p in clean if (q1 - 1.5 * iqr) <= p <= (q3 + 1.5 * iqr)]
        if len(filtered) >= 4:
            clean = filtered
    if len(clean) >= 4:
        fq = statistics.quantiles(clean, n=4)
        p25, median, p75 = fq[0], fq[1], fq[2]
    else:
        median = statistics.median(clean)
        p25, p75 = clean[0], clean[-1]

    med_rounded = int(round(median, -2))
    return {
        "median": med_rounded,
        "p25": min(int(round(p25, -2)), med_rounded),
        "p75": max(int(round(p75, -2)), med_rounded),
        "sample_count": len(clean),
        "source": source,
    }


def is_quote_sane(
    new_quote: dict[str, Any] | None,
    old_quote: dict[str, Any] | None,
) -> tuple[bool, str]:
    if not new_quote or not isinstance(new_quote, dict):
        return False, "empty quote"

    median = new_quote.get("median")
    p25 = new_quote.get("p25")
    p75 = new_quote.get("p75")
    count = new_quote.get("sample_count", 0)

    if not isinstance(median, int) or not (MIN_VALID_PRICE_USD <= median <= MAX_VALID_PRICE_USD):
        return False, f"median out of bounds: {median}"
    if not isinstance(p25, int) or not isinstance(p75, int) or not (p25 <= median <= p75):
        return False, f"invalid quartile order: {p25}/{median}/{p75}"
    if not isinstance(count, int) or count < 3:
        return False, f"insufficient sample_count: {count}"

    if isinstance(old_quote, dict):
        old_median = old_quote.get("median")
        if isinstance(old_median, (int, float)) and old_median > 0:
            shift = abs(median - old_median) / old_median
            if shift > MAX_MEDIAN_SHIFT_RATIO:
                return False, f"anomalous median jump ${old_median} -> ${median} ({shift:.0%})"

    return True, "ok"


def extract_usd_prices_from_search_html(html: str) -> list[int]:
    m = re.search(r"window\.__PINIA__\s*=\s*\{", html)
    if m:
        try:
            pinia, _ = json.JSONDecoder().raw_decode(html, m.end() - 1)
            if isinstance(pinia, dict):
                items = pinia.get("list", {}).get("lists", {}).get("items", {}).get("items", [])
                seen_links: set[str] = set()
                prices: list[int] = []
                for item in items:
                    data = (item.get("component") or {}).get("advertisementCard", {}).get("data", {})
                    link = data.get("link") or f"idx_{len(seen_links)}"
                    if link in seen_links:
                        continue
                    seen_links.add(link)
                    usd = (data.get("price") or {}).get("USD")
                    if isinstance(usd, (int, float)) and MIN_VALID_PRICE_USD <= usd <= MAX_VALID_PRICE_USD:
                        prices.append(int(usd))
                if prices:
                    return prices
        except Exception:
            pass

    pairs = re.findall(r'"price"\s*:\s*\{[^}]*"USD"\s*:\s*(\d+)[^}]{0,500}"link"\s*:\s*"([^"]+)"', html)
    seen: dict[str, int] = {}
    for usd_s, link in pairs:
        usd = int(usd_s)
        if MIN_VALID_PRICE_USD <= usd <= MAX_VALID_PRICE_USD and link not in seen:
            seen[link] = usd
    return list(seen.values())


def resolve_mark(brand: str, mark_by_compact: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    b_compact = compact(brand)
    mark = mark_by_compact.get(b_compact)
    if mark:
        return mark
    for k, v in mark_by_compact.items():
        if b_compact and (b_compact in k or k in b_compact):
            return v
    return None


def resolve_model(
    brand: str,
    model: str,
    ria_models: list[dict[str, Any]],
    ria_by_compact: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    candidates = clean_model_candidates(brand, model)
    for cand in candidates:
        c = compact(cand)
        if c and c in ria_by_compact:
            return ria_by_compact[c]

    if candidates:
        c_full = compact(candidates[0])
        matches = [
            rm for rm in ria_models
            if c_full and (c_full in compact(rm["name"]) or compact(rm["name"]) in c_full)
        ]
        if matches:
            return min(matches, key=lambda x: len(x["name"]))
    return None


def fetch_ua_models_for_mark(
    mark_id: int,
    brand: str,
    limiter: RateLimiter,
    breaker: CircuitBreaker,
) -> tuple[int, list[dict[str, Any]] | None]:
    if breaker.tripped.is_set():
        return mark_id, None
    limiter.wait()
    if breaker.tripped.is_set():
        return mark_id, None
    try:
        models = json.loads(HTTP.get_text(f"{AUTO_RIA_MARKS_URL}/{mark_id}/models"))
        breaker.record_success()
        return mark_id, models if isinstance(models, list) else None
    except HttpStatusError as exc:
        breaker.record_failure(status=exc.status)
        log(f"[UA] Failed loading models for {brand}: {exc}")
        return mark_id, None
    except TimeoutError as exc:
        breaker.record_failure(is_timeout=True)
        log(f"[UA] Timeout loading models for {brand}: {exc}")
        return mark_id, None
    except Exception as exc:
        log(f"[UA] Failed loading models for {brand}: {exc}")
        return mark_id, None


def fetch_ua_quote_for_query(
    query_key: tuple[int, int, int, int],
    label: str,
    limiter: RateLimiter,
    breaker: CircuitBreaker,
) -> tuple[tuple[int, int, int, int], dict[str, Any] | None]:
    if breaker.tripped.is_set():
        return query_key, None
    mark_id, model_id, y_from, y_to = query_key
    search_url = (
        f"https://auto.ria.com/uk/search/?indexName=auto"
        f"&marka_id[0]={mark_id}&model_id[0]={model_id}"
        f"&year[0].gte={y_from}&year[0].lte={y_to}"
    )
    limiter.wait()
    if breaker.tripped.is_set():
        return query_key, None
    try:
        html = HTTP.get_text(search_url)
        breaker.record_success()
    except HttpStatusError as exc:
        breaker.record_failure(status=exc.status)
        log(f"[UA] Search fetch failed for {label}: {exc}")
        return query_key, None
    except TimeoutError as exc:
        breaker.record_failure(is_timeout=True)
        log(f"[UA] Search timeout for {label}: {exc}")
        return query_key, None
    except Exception as exc:
        log(f"[UA] Search fetch failed for {label}: {exc}")
        return query_key, None

    prices = extract_usd_prices_from_search_html(html)
    return query_key, trim_outliers_and_summarize(prices, source="AUTO.RIA")


def load_all_cars_from_repo(repo_root: Path) -> list[dict[str, Any]]:
    cars_by_id: dict[str, dict[str, Any]] = {}
    sources: list[Path] = []
    main_db = repo_root / "cars_db.json"
    if main_db.exists():
        sources.append(main_db)
    batches_dir = repo_root / "batches"
    if batches_dir.exists():
        sources.extend(sorted(batches_dir.glob("*.json")))

    for path in sources:
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            log(f"[WARN] Could not parse {path}: {exc}")
            continue

        if isinstance(payload, dict):
            cars_list = payload.get("cars", [])
        elif isinstance(payload, list):
            cars_list = payload
        else:
            log(f"[WARN] Unexpected root type {type(payload).__name__} in {path}")
            continue

        for car in cars_list:
            if not isinstance(car, dict):
                continue
            cid = str(car.get("id") or "").split("__")[0].strip()
            if cid and cid not in cars_by_id:
                cars_by_id[cid] = car
    return list(cars_by_id.values())


def load_us_cargurus_index(csv_path: str | None) -> dict[tuple[str, str], list[tuple[int, int]]]:
    index: dict[tuple[str, str], list[tuple[int, int]]] = {}
    if not csv_path or not Path(csv_path).exists():
        return index

    with open(csv_path, newline="", encoding="utf-8", errors="replace") as f:
        reader = csv.DictReader(f)
        for row in reader:
            make = (row.get("make_name") or row.get("make") or "").strip().lower()
            model = (row.get("model_name") or row.get("model") or "").strip().lower()
            try:
                year = int(row.get("year") or 0)
                price = int(float(row.get("price") or 0))
            except ValueError:
                continue
            if make and model and year >= 1995 and price >= MIN_VALID_PRICE_USD:
                index.setdefault((make, model), []).append((year, price))
    return index


def write_json_atomically(target_path: Path, payload: dict[str, Any]) -> None:
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    parsed = json.loads(serialized)
    if not isinstance(parsed.get("prices"), dict) or not parsed["prices"]:
        raise SystemExit("[ABORT] Refusing to write empty prices map to market_prices.json")

    tmp_path = target_path.with_suffix(".json.tmp")
    tmp_path.write_text(serialized, encoding="utf-8")
    os.replace(tmp_path, target_path)


def main() -> None:
    started_at = time.monotonic()
    repo_root = Path(os.getenv("DB_REPO_ROOT", ".")).resolve()
    out_path = repo_root / "market_prices.json"
    cars = load_all_cars_from_repo(repo_root)
    if not cars:
        raise SystemExit(f"No cars found in cars_db.json or batches/*.json under {repo_root}")

    previous_payload: dict[str, Any] = {}
    previous_prices: dict[str, Any] = {}
    if out_path.exists():
        try:
            previous_payload = json.loads(out_path.read_text(encoding="utf-8"))
            if isinstance(previous_payload, dict):
                previous_prices = previous_payload.get("prices", {})
                if not isinstance(previous_prices, dict):
                    previous_prices = {}
        except Exception as exc:
            log(f"[WARN] Could not load existing {out_path.name}: {exc}")
            previous_prices = {}

    fx_eur_usd = fetch_fx_eur_usd(previous_payload.get("fx_eur_usd"))
    us_index = load_us_cargurus_index(os.getenv("CARGURUS_CSV_PATH"))
    enable_ua_scrape = os.getenv("ENABLE_UA_SCRAPE", "true").lower() == "true"
    ua_only_missing = os.getenv("UA_ONLY_MISSING", "false").lower() == "true"

    parsed_cars: list[tuple[str, str, str, int, int]] = []
    for car in cars:
        car_id = str(car.get("id") or "").split("__")[0].strip()
        brand = str(car.get("brand") or car.get("make") or "").strip()
        model = str(car.get("model") or "").strip()
        if not car_id or not brand or not model:
            log(f"[WARN] Skipping malformed car entry: id={car_id!r}, brand={brand!r}, model={model!r}")
            continue
        year_from = int(car.get("year_from") or car.get("year_start") or 2010)
        year_to = int(car.get("year_to") or car.get("year_end") or 2026)
        parsed_cars.append((car_id, brand, model, year_from, year_to))

    mark_by_compact: dict[str, dict[str, Any]] = {}
    if enable_ua_scrape:
        try:
            marks = json.loads(HTTP.get_text(AUTO_RIA_MARKS_URL))
            mark_by_compact = {compact(m["name"]): m for m in marks}
        except Exception as exc:
            log(f"[UA] Failed loading marks catalog: {exc}")
            if previous_prices:
                raise SystemExit("[ABORT] AUTO.RIA marks catalog unavailable; keeping existing market_prices.json")

    limiter = RateLimiter(UA_MIN_INTERVAL)
    breaker = CircuitBreaker(UA_MAX_CONSECUTIVE_FAILS)

    ua_query_by_car: dict[str, tuple[int, int, int, int]] = {}
    quotes_by_query: dict[tuple[int, int, int, int], dict[str, Any] | None] = {}
    attempted_ua_cars = 0

    if enable_ua_scrape and mark_by_compact:
        ua_candidates: list[tuple[str, str, str, int, int, dict[str, Any]]] = []
        unique_marks: dict[int, str] = {}
        for car_id, brand, model, year_from, year_to in parsed_cars:
            prev_entry = previous_prices.get(car_id) if isinstance(previous_prices.get(car_id), dict) else {}
            if ua_only_missing and isinstance(prev_entry.get("ua_usd"), dict):
                continue
            attempted_ua_cars += 1
            mark = resolve_mark(brand, mark_by_compact)
            if mark:
                mark_id = int(mark["value"])
                unique_marks.setdefault(mark_id, brand)
                ua_candidates.append((car_id, brand, model, year_from, year_to, mark))

        log(
            f"[UA] Starting scrape: cars={attempted_ua_cars}/{len(parsed_cars)}, "
            f"marks={len(unique_marks)}, workers={UA_MAX_WORKERS}, "
            f"min_interval={UA_MIN_INTERVAL}s, timeout={HTTP_TIMEOUT}s, only_missing={ua_only_missing}"
        )

        # Phase 1: pre-load /models once per unique mark (with negative caching)
        models_cache: dict[int, list[dict[str, Any]] | None] = {}
        models_by_compact: dict[int, dict[str, dict[str, Any]]] = {}
        with ThreadPoolExecutor(max_workers=UA_MAX_WORKERS) as pool:
            futures = [
                pool.submit(fetch_ua_models_for_mark, mark_id, brand, limiter, breaker)
                for mark_id, brand in unique_marks.items()
            ]
            for fut in as_completed(futures):
                mark_id, ria_models = fut.result()
                models_cache[mark_id] = ria_models
                if ria_models:
                    models_by_compact[mark_id] = {compact(rm["name"]): rm for rm in ria_models}

        # Phase 2: resolve & deduplicate search queries
        unique_queries: dict[tuple[int, int, int, int], str] = {}
        for car_id, brand, model, year_from, year_to, mark in ua_candidates:
            mark_id = int(mark["value"])
            ria_models = models_cache.get(mark_id)
            if not ria_models:
                continue
            found_model = resolve_model(brand, model, ria_models, models_by_compact[mark_id])
            if not found_model:
                continue
            model_id = int(found_model["value"])
            query_key = (mark_id, model_id, max(1995, year_from), min(2030, max(year_from, year_to)))
            ua_query_by_car[car_id] = query_key
            unique_queries.setdefault(query_key, f"{brand} {model}")

        log(
            f"[UA] Deduplicated {len(ua_query_by_car)} matched cars into "
            f"{len(unique_queries)} unique search requests (elapsed {time.monotonic() - started_at:.1f}s)"
        )

        # Phase 3: fetch search pages concurrently with smooth spacing
        done_queries = 0
        total_queries = len(unique_queries)
        with ThreadPoolExecutor(max_workers=UA_MAX_WORKERS) as pool:
            futures = [
                pool.submit(fetch_ua_quote_for_query, qkey, label, limiter, breaker)
                for qkey, label in unique_queries.items()
            ]
            for fut in as_completed(futures):
                qkey, quote = fut.result()
                quotes_by_query[qkey] = quote
                done_queries += 1
                if done_queries % 25 == 0 or done_queries == total_queries:
                    log(
                        f"[UA] Progress: {done_queries}/{total_queries} queries "
                        f"(elapsed {time.monotonic() - started_at:.1f}s)"
                    )

    # Preserve existing entries even if a batch file temporarily fails to parse
    result_prices: dict[str, Any] = {
        k: dict(v) for k, v in previous_prices.items() if isinstance(v, dict)
    }

    ua_updated_count = 0
    for car_id, brand, model, year_from, year_to in parsed_cars:
        prev_entry = previous_prices.get(car_id) if isinstance(previous_prices.get(car_id), dict) else {}
        entry = dict(prev_entry)

        qkey = ua_query_by_car.get(car_id)
        if qkey is not None:
            ua_quote = quotes_by_query.get(qkey)
            if ua_quote:
                ua_quote_copy = dict(ua_quote)
                sane, reason = is_quote_sane(ua_quote_copy, prev_entry.get("ua_usd"))
                if sane:
                    entry["ua_usd"] = ua_quote_copy
                    ua_updated_count += 1
                    log(f"[UA] {car_id}: median=${ua_quote_copy['median']} (n={ua_quote_copy['sample_count']})")
                else:
                    log(f"[WARN] Rejected UA quote for {car_id}: {reason} (keeping previous)")

        us_candidates = [
            p for (yr, p) in us_index.get((brand.lower(), model.lower()), [])
            if year_from <= yr <= year_to
        ]
        us_quote = trim_outliers_and_summarize(us_candidates, source="CarGurus US")
        if us_quote:
            sane, reason = is_quote_sane(us_quote, prev_entry.get("us_usd"))
            if sane:
                entry["us_usd"] = us_quote
            else:
                log(f"[WARN] Rejected US quote for {car_id}: {reason} (keeping previous)")

        if entry:
            result_prices[car_id] = entry

    # Global sanity checks before overwriting market_prices.json
    if enable_ua_scrape and previous_prices and attempted_ua_cars >= 5:
        ua_success_ratio = ua_updated_count / attempted_ua_cars
        if ua_success_ratio < MIN_UA_SUCCESS_RATIO:
            raise SystemExit(
                f"[ABORT] Only {ua_updated_count}/{attempted_ua_cars} ({ua_success_ratio:.1%}) UA quotes updated. "
                "Possible AUTO.RIA block or markup change; preserving existing market_prices.json."
            )

    if previous_prices and len(result_prices) < len(previous_prices):
        raise SystemExit(
            f"[ABORT] Entry count dropped from {len(previous_prices)} to {len(result_prices)}. "
            "Preserving existing market_prices.json."
        )

    payload = {
        "schema_version": 1,
        "updated_at": dt.date.today().isoformat(),
        "fx_eur_usd": fx_eur_usd,
        "prices": result_prices,
    }
    write_json_atomically(out_path, payload)
    log(
        f"Wrote {out_path} with {len(result_prices)}/{len(parsed_cars)} car entries "
        f"(UA updated: {ua_updated_count}/{attempted_ua_cars}, EUR/USD={fx_eur_usd}, "
        f"elapsed={time.monotonic() - started_at:.1f}s)"
    )


if __name__ == "__main__":
    main()
