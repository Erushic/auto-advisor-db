#!/usr/bin/env python3
"""
Generates market_prices.json for https://erushic.github.io/auto-advisor-db/market_prices.json
using keyless/free sources and dynamically covering every car in cars_db.json and batches/*.json:
  - Live ECB EUR -> USD rate from api.frankfurter.app (keyless)
  - Ukraine (ua_usd): keyless public AUTO.RIA catalog (/api/categories/1/marks & /models)
    + search PINIA JSON extraction (1 request per model, IQR outlier-trimmed)
  - USA (us_usd): optional open CarGurus dataset CSV (CARGURUS_CSV_PATH)
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import os
import re
import statistics
import time
import unicodedata
import urllib.request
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
MIN_UA_SUCCESS_RATIO = 0.20    # Abort write if <20% of cars updated during active UA scrape


def http_get_text(url: str, headers: dict[str, str] | None = None, timeout: int = 20) -> str:
    req_headers = {"User-Agent": USER_AGENT, "Accept-Language": "uk,ru;q=0.9,en;q=0.8"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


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
        data = json.loads(http_get_text(FRANKFURTER_URL))
        rate = float(data["rates"]["USD"])
        if 0.80 <= rate <= 1.50:
            return round(rate, 4)
    except Exception as exc:
        print(f"[FX] Fallback rate used due to: {exc}")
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
    m = re.search(r"window\.__PINIA__\s*=\s*(\{.*?\});\s*</script>", html, re.S)
    if m:
        try:
            pinia = json.loads(m.group(1))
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


def fetch_ua_prices_keyless(
    brand: str,
    model: str,
    year_from: int,
    year_to: int,
    mark_by_compact: dict[str, dict[str, Any]],
    models_cache: dict[int, list[dict[str, Any]]],
) -> dict[str, Any] | None:
    b_compact = compact(brand)
    mark = mark_by_compact.get(b_compact)
    if not mark:
        for k, v in mark_by_compact.items():
            if b_compact and (b_compact in k or k in b_compact):
                mark = v
                break
    if not mark:
        return None

    mark_id = int(mark["value"])
    if mark_id not in models_cache:
        try:
            models_cache[mark_id] = json.loads(http_get_text(f"{AUTO_RIA_MARKS_URL}/{mark_id}/models"))
        except Exception as exc:
            print(f"[UA] Failed loading models for {brand}: {exc}")
            return None

    ria_models = models_cache[mark_id]
    ria_by_compact = {compact(rm["name"]): rm for rm in ria_models}

    found_model = None
    candidates = clean_model_candidates(brand, model)
    for cand in candidates:
        c = compact(cand)
        if c and c in ria_by_compact:
            found_model = ria_by_compact[c]
            break

    if not found_model and candidates:
        c_full = compact(candidates[0])
        matches = [
            rm for rm in ria_models
            if c_full and (c_full in compact(rm["name"]) or compact(rm["name"]) in c_full)
        ]
        if matches:
            found_model = min(matches, key=lambda x: len(x["name"]))

    if not found_model:
        return None

    model_id = int(found_model["value"])
    search_url = (
        f"https://auto.ria.com/uk/search/?indexName=auto"
        f"&marka_id[0]={mark_id}&model_id[0]={model_id}"
        f"&year[0].gte={max(1995, year_from)}&year[0].lte={min(2030, max(year_from, year_to))}"
    )
    try:
        html = http_get_text(search_url)
    except Exception as exc:
        print(f"[UA] Search fetch failed for {brand} {model}: {exc}")
        return None

    prices = extract_usd_prices_from_search_html(html)
    return trim_outliers_and_summarize(prices, source="AUTO.RIA")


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
            print(f"[WARN] Could not parse {path}: {exc}")
            continue

        if isinstance(payload, dict):
            cars_list = payload.get("cars", [])
        elif isinstance(payload, list):
            cars_list = payload
        else:
            print(f"[WARN] Unexpected root type {type(payload).__name__} in {path}")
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
    # Validate syntax before touching target file
    parsed = json.loads(serialized)
    if not isinstance(parsed.get("prices"), dict) or not parsed["prices"]:
        raise SystemExit("[ABORT] Refusing to write empty prices map to market_prices.json")

    tmp_path = target_path.with_suffix(".json.tmp")
    tmp_path.write_text(serialized, encoding="utf-8")
    os.replace(tmp_path, target_path)


def main() -> None:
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
            print(f"[WARN] Could not load existing {out_path.name}: {exc}")
            previous_prices = {}

    fx_eur_usd = fetch_fx_eur_usd(previous_payload.get("fx_eur_usd"))
    us_index = load_us_cargurus_index(os.getenv("CARGURUS_CSV_PATH"))
    enable_ua_scrape = os.getenv("ENABLE_UA_SCRAPE", "true").lower() == "true"

    mark_by_compact: dict[str, dict[str, Any]] = {}
    models_cache: dict[int, list[dict[str, Any]]] = {}
    if enable_ua_scrape:
        try:
            marks = json.loads(http_get_text(AUTO_RIA_MARKS_URL))
            mark_by_compact = {compact(m["name"]): m for m in marks}
        except Exception as exc:
            print(f"[UA] Failed loading marks catalog: {exc}")
            if previous_prices:
                raise SystemExit("[ABORT] AUTO.RIA marks catalog unavailable; keeping existing market_prices.json")

    # Preserve existing entries even if a batch file temporarily fails to parse
    result_prices: dict[str, Any] = {
        k: dict(v) for k, v in previous_prices.items() if isinstance(v, dict)
    }

    ua_updated_count = 0
    for car in cars:
        car_id = str(car.get("id") or "").split("__")[0].strip()
        brand = str(car.get("brand") or car.get("make") or "").strip()
        model = str(car.get("model") or "").strip()
        if not car_id or not brand or not model:
            print(f"[WARN] Skipping malformed car entry: id={car_id!r}, brand={brand!r}, model={model!r}")
            continue

        year_from = int(car.get("year_from") or car.get("year_start") or 2010)
        year_to = int(car.get("year_to") or car.get("year_end") or 2026)

        prev_entry = previous_prices.get(car_id) if isinstance(previous_prices.get(car_id), dict) else {}
        entry = dict(prev_entry)

        if enable_ua_scrape and mark_by_compact:
            ua_quote = fetch_ua_prices_keyless(
                brand=brand,
                model=model,
                year_from=year_from,
                year_to=year_to,
                mark_by_compact=mark_by_compact,
                models_cache=models_cache,
            )
            if ua_quote:
                sane, reason = is_quote_sane(ua_quote, prev_entry.get("ua_usd"))
                if sane:
                    entry["ua_usd"] = ua_quote
                    ua_updated_count += 1
                    print(f"[UA] {car_id}: median=${ua_quote['median']} (n={ua_quote['sample_count']})")
                else:
                    print(f"[WARN] Rejected UA quote for {car_id}: {reason} (keeping previous)")
            time.sleep(0.25)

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
                print(f"[WARN] Rejected US quote for {car_id}: {reason} (keeping previous)")

        if entry:
            result_prices[car_id] = entry

    # Global sanity checks before overwriting market_prices.json
    if enable_ua_scrape and previous_prices:
        ua_success_ratio = ua_updated_count / max(1, len(cars))
        if ua_success_ratio < MIN_UA_SUCCESS_RATIO:
            raise SystemExit(
                f"[ABORT] Only {ua_updated_count}/{len(cars)} ({ua_success_ratio:.1%}) UA quotes updated. "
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
    print(
        f"Wrote {out_path} with {len(result_prices)}/{len(cars)} car entries "
        f"(UA updated: {ua_updated_count}, EUR/USD={fx_eur_usd})"
    )


if __name__ == "__main__":
    main()
