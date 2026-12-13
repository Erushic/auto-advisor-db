import hashlib
import html
import io
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

import requests
from PIL import Image, ImageOps

REPO_BASE_PAGES_URL = os.getenv(
    "PAGES_BASE_URL",
    "https://erushic.github.io/auto-advisor-db",
).rstrip("/")

USER_AGENT = os.getenv(
    "WIKIMEDIA_USER_AGENT",
    "CarWingmanImageBot/1.2 (https://github.com/erushic/auto-advisor-db; contact: support@erush.com)",
)

MIN_IMAGES_PER_CAR = 3
MAX_IMAGES_PER_CAR = 5
MAX_IMAGE_WIDTH_PX = 800
MIN_SOURCE_WIDTH_PX = 600
WEBP_QUALITY = 80
REQUEST_DELAY_SEC = 0.55

MAX_CARS_PER_RUN = int(os.getenv("MAX_CARS_PER_RUN", "0"))
CURRENT_YEAR = datetime.now(timezone.utc).year

WIKIMEDIA_API = "https://commons.wikimedia.org/w/api.php"
IMAGES_DIR = Path("images")
MANIFEST_PATH = Path("images_manifest.json")
BLACKLIST_PATH = Path("images_blacklist.json")
VERSION_PATH = Path("version.json")
CARS_DB_PATH = Path("cars_db.json")
BATCHES_DIR = Path("batches")

EXCLUDED_KEYWORDS = [
    "logo", "emblem", "badge", "wordmark", "monogram", "nameplate",
    "diagram", "schematic", "blueprint", "patent", "sketch", "chart", "graph", "flag", "map",
    "headlight", "headlamp", "taillight", "taillamp", "fog light", "foglamp",
    "front light", "rear light", "brake light", "daytime running", "running light",
    "signal light", "turn signal", "blinker", "indicator", "drl",
    "led headlight", "led headlamp", "led taillight", "led light", "led lamp",
    "matrix led", "laser light", "lamp", "bladescan", "lens", "reflector",
    "cluster", "optic", "detail", "close up", "closeup",
    "door handle", "door card", "door panel", "side mirror", "wing mirror",
    "grille", "tailpipe", "exhaust tip", "bumper", "fender", "bonnet", "hood",
    "spoiler", "diffuser", "splitter", "sunroof", "panoramic roof", "wiper",
    "windshield", "pillar", "tailgate", "trunk lid", "alloy", "hubcap",
    "engine", "cutaway", "transaxle", "powertrain", "drivetrain", "gearbox", "transmission",
    "chassis", "underbody", "undercarriage", "suspension", "exhaust", "manifold", "throttle",
    "turbocharger", "supercharger", "intercooler", "radiator", "alternator", "crankshaft",
    "camshaft", "piston", "cylinder", "differential", "caliper", "brake", "battery",
    "inverter", "converter", "wiring", "harness", "connector", "airbag", "seatbelt",
    "interior", "interieur", "innenraum", "lenkrad",
    "steering", "steering wheel", "dashboard", "instrument panel",
    "center console", "centre console", "console",
    "cargo", "cargo space", "trunk", "luggage", "boot",
    "seats", "front seat", "rear seat", "driver seat", "passenger seat",
    "child seat", "car seat", "leather seat", "heated seat", "bucket seat", "bench seat",
    "backseat", "armrest",
    "infotainment", "gear lever", "shifter", "pedal", "glovebox", "cockpit", "cabin",
    "speedometer", "odometer", "tachometer", "speedo", "tacho",
    "instrument cluster", "gauge", "keyfob", "fob",
    "wheel", "rim", "tire", "tyre",
    "electric motor", "traction motor", "drive unit", "power unit", "control unit",
    "hybrid system", "hybrid synergy", "power split", "tnga", "dynamic force", "a25a",
    "diecast", "tomica", "hot wheels", "matchbox", "lego", "scale model", "toy", "miniature",
    "crash", "crashed", "crashing", "wreck", "wrecked", "wreckage",
    "damage", "damaged", "damages", "salvage", "salvaged", "accident", "accidents", "accidental",
    "collision", "collided", "smash", "smashed", "destroyed", "totaled", "totalled",
    "writeoff", "write-off", "burnt", "burned", "fire", "rust", "corrosion", "rusted",
    "unfall", "unfallwagen", "schaden", "beschädigt", "beschadigt", "totalschaden", "wrack",
    "accidenté", "accidente", "endommagé", "endommage", "épave", "epave",
    "битый", "авария", "дтп", "разбитый", "разбит", "сгорел", "пожар",
]

EXCLUDED_REGEX = re.compile(
    r"(?:^|[^a-z0-9])(?:" + "|".join(re.escape(k) for k in EXCLUDED_KEYWORDS) + r")(?:e?s|ed|ing)?\d*(?:[^a-z0-9]|$)"
)

GENERIC_MODEL_WORDS = {
    "class", "series", "generation", "hybrid", "electric",
    "allspace", "phev", "awd", "4wd", "fwd", "rwd", "ev",
}

NON_CHASSIS_UPPER_TOKENS = {
    "STLA", "CMF", "TNGA", "MEB", "PPE", "MQB", "MLB", "UKL", "CLAR", "EMP2",
    "SUV", "AWD", "4WD", "FWD", "RWD", "PHEV", "EV", "XL", "LWB", "MY", "II", "III", "IV", "VI",
}

EXTERIOR_BOOST_KEYWORDS = (
    "front", "rear", "quarter", "side", "facelift",
    "sedan", "suv", "crossover", "wagon", "hatchback",
)

DATE_ISO_RE = re.compile(r"(?<!\d)(19\d\d|20[0-2]\d)-\d{2}-\d{2}(?!\d)")
DATE_DMY_RE = re.compile(r"(?<!\d)\d{1,2}[.\-]\d{1,2}[.\-](19\d\d|20[0-2]\d)(?!\d)")
DATE_MONTH_RE = re.compile(
    r"(?i)(?<!\d)\d{1,2}\.?[\s_]+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|"
    r"january|february|march|april|june|july|august|september|october|november|december|"
    r"januar|februar|märz|maerz|oktober|dezember)[a-z.]*[,\s_]+(19\d\d|20[0-2]\d)(?!\d)"
)
METRIC_FOUR_DIGIT_RE = re.compile(
    r"(?i)(?<!\d)(19\d\d|20[0-2]\d)(?:cc|kg|mm|cm|hp|ps|kw|nm|mph|km)(?![a-zA-Z0-9])"
)
FOUR_DIGIT_YEAR_RE = re.compile(r"(?<!\d)(19\d\d|20[0-2]\d)(?!\d)")

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": USER_AGENT})


def request_with_retry(url: str, params: dict | None = None, timeout: int = 25, max_attempts: int = 3):
    for attempt in range(max_attempts):
        try:
            resp = SESSION.get(url, params=params, timeout=timeout)
            time.sleep(REQUEST_DELAY_SEC)
            if resp.status_code == 200:
                return resp
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts - 1:
                retry_after = resp.headers.get("Retry-After")
                wait_sec = float(retry_after) if retry_after and retry_after.isdigit() else (2.5 * (attempt + 1))
                time.sleep(min(wait_sec, 15.0))
                continue
            return resp
        except Exception:
            if attempt < max_attempts - 1:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise
    return None


def load_json(path: Path, default):
    if not path.exists():
        return default
    text = path.read_text(encoding="utf-8-sig").strip()
    if not text:
        return default
    return json.loads(text)


def save_json(path: Path, data) -> None:
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def extract_cars_list(db_data, path: Path) -> list[dict]:
    if isinstance(db_data, dict):
        raw = db_data.get("cars", [])
    elif isinstance(db_data, list):
        raw = db_data
    else:
        print(f"[WARN] Неожиданный тип корня JSON ({type(db_data).__name__}) в {path}")
        return []
    return [c for c in raw if isinstance(c, dict)]


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    no_tags = re.sub(r"<[^>]+>", " ", raw)
    unescaped = html.unescape(no_tags)
    return re.sub(r"\s+", " ", unescaped).strip()


def evaluate_license(extmetadata: dict) -> dict | None:
    raw_short = strip_html(extmetadata.get("LicenseShortName", {}).get("value", ""))
    raw_url = strip_html(extmetadata.get("LicenseUrl", {}).get("value", ""))
    norm = raw_short.lower().strip()

    if not norm:
        return None

    forbidden_tokens = [
        "nc", "nd", "non-commercial", "noncommercial",
        "no-derivatives", "noderivs", "fair use", "copyrighted",
        "restricted", "all rights reserved",
    ]
    if any(re.search(rf"(?:^|[^a-z]){re.escape(tok)}(?:[^a-z]|$)", norm) for tok in forbidden_tokens):
        return None

    if "gfdl" in norm and "cc" not in norm:
        return None

    if norm == "cc0" or "cc-zero" in norm or "public domain" in norm or norm.startswith("pd"):
        return {
            "license": raw_short or "Public Domain / CC0",
            "license_url": raw_url or "https://creativecommons.org/publicdomain/zero/1.0/",
            "attribution_required": False,
            "share_alike": False,
        }

    if re.search(r"cc[\s\-]*by[\s\-]*sa", norm):
        return {
            "license": raw_short,
            "license_url": raw_url or "https://creativecommons.org/licenses/by-sa/4.0/",
            "attribution_required": True,
            "share_alike": True,
        }

    if re.search(r"cc[\s\-]*by", norm):
        return {
            "license": raw_short,
            "license_url": raw_url or "https://creativecommons.org/licenses/by/4.0/",
            "attribution_required": True,
            "share_alike": False,
        }

    return None


def is_junk_title(title: str) -> bool:
    normalized = re.sub(r"\s+", " ", title.lower().replace("_", " ").replace("-", " ")).strip()
    return bool(EXCLUDED_REGEX.search(normalized))


def split_clean_variants(raw: str) -> list[str]:
    without_parens = re.sub(r"\s*\([^)]*\)", " ", raw)
    parts = [re.sub(r"\s+", " ", p).strip(" -") for p in without_parens.split("/")]
    return [p for p in parts if p]


def clean_brand_variants(brand: str) -> list[str]:
    primary_parts = split_clean_variants(brand)
    aliases = [m.strip() for m in re.findall(r"\(([^)]+)\)", brand) if m.strip() and not re.search(r"[а-яА-ЯёЁ]", m)]
    return list(dict.fromkeys([*primary_parts, *aliases]))


def clean_model_variants(model: str) -> list[str]:
    primary_parts = split_clean_variants(model)
    expanded = []
    first_prefix = primary_parts[0].split()[0] if primary_parts else ""

    for part in primary_parts:
        expanded.append(part)
        clean_part = part.replace("#", "").strip()
        if clean_part:
            expanded.append(clean_part)
        if first_prefix and not part.lower().startswith(first_prefix.lower()):
            expanded.append(f"{first_prefix} {part}")
            if clean_part:
                expanded.append(f"{first_prefix} {clean_part}")

    aliases = [m.strip() for m in re.findall(r"\(([^)]+)\)", model) if m.strip() and not re.search(r"[а-яА-ЯёЁ]", m)]
    return list(dict.fromkeys([*expanded, *aliases]))


def extract_chassis_codes(generation: str) -> list[str]:
    codes = []
    for tok in re.findall(r"\b[A-Z]{1,3}\d{1,3}[A-Z]?\b|\b[A-Z]{2}\b", generation):
        if tok not in NON_CHASSIS_UPPER_TOKENS and tok not in codes:
            codes.append(tok)
    return codes


def extract_generation_tokens(generation: str) -> list[str]:
    head = generation.split("(")[0]
    result = []
    for part in head.split("/"):
        cleaned = re.sub(r"\b\d+-[а-яА-ЯёЁ]+", " ", part)
        cleaned = re.sub(r"[^a-zA-Z0-9 -]", " ", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" -")
        if cleaned and re.search(r"[a-zA-Z0-9]{2,}", cleaned) and cleaned.lower() not in GENERIC_MODEL_WORDS:
            if cleaned not in result:
                result.append(cleaned)
    for code in extract_chassis_codes(generation):
        if code not in result:
            result.append(code)
    return result


def extract_identity_tokens(brand: str, model: str, generation: str) -> list[str]:
    brand_words = {
        re.sub(r"[^a-z0-9]", "", b.lower())
        for b in clean_brand_variants(brand)
    }
    tokens = []

    for mv in clean_model_variants(model):
        for part in re.split(r"[^a-z0-9]+", mv.lower()):
            if len(part) >= 2 and part not in GENERIC_MODEL_WORDS and not re.match(r"^(mk|gen)\d+$", part) and part not in brand_words:
                tokens.append(part)
        mv_alnum = re.sub(r"[^a-z0-9]", "", mv.lower())
        if len(mv_alnum) >= 2 and mv_alnum not in GENERIC_MODEL_WORDS:
            tokens.append(mv_alnum)

    clean_gen = generation.split("(")[0].strip().lower()
    for part in re.split(r"[^a-z0-9]+", clean_gen):
        if len(part) >= 2 and part not in GENERIC_MODEL_WORDS and not re.match(r"^(mk|gen)\d+$", part) and part not in brand_words:
            tokens.append(part)

    return list(dict.fromkeys(tokens))


def matches_identity(title: str, brand: str, model: str, generation: str) -> bool:
    norm_title = re.sub(r"[^a-z0-9]", "", title.lower())
    if not norm_title:
        return False
    tokens = extract_identity_tokens(brand, model, generation)
    return any(tok in norm_title for tok in tokens)


def extract_capture_years(filename: str) -> list[int]:
    years = []
    for regex in (DATE_ISO_RE, DATE_DMY_RE, DATE_MONTH_RE):
        for m in regex.finditer(filename):
            years.append(int(m.group(1)))
    return years


def extract_model_years(filename: str, model: str) -> list[int]:
    model_numbers = set(FOUR_DIGIT_YEAR_RE.findall(model))
    stripped = DATE_ISO_RE.sub(" ", filename)
    stripped = DATE_DMY_RE.sub(" ", stripped)
    stripped = DATE_MONTH_RE.sub(" ", stripped)
    stripped = METRIC_FOUR_DIGIT_RE.sub(" ", stripped)
    return [int(y) for y in FOUR_DIGIT_YEAR_RE.findall(stripped) if y not in model_numbers]


def extract_exif_year(extmetadata: dict | None) -> int | None:
    if not extmetadata:
        return None
    raw_dt = strip_html(extmetadata.get("DateTimeOriginal", {}).get("value", ""))
    m = FOUR_DIGIT_YEAR_RE.search(raw_dt)
    return int(m.group(1)) if m else None


def matches_year_range(
    title: str,
    model: str,
    generation: str,
    year_from: int | None,
    year_to: int | None,
    extmetadata: dict | None = None,
) -> bool:
    if year_from is None:
        return True

    min_allowed = year_from - 1
    if year_to is None or year_to >= CURRENT_YEAR:
        max_allowed = CURRENT_YEAR + 1
    else:
        max_allowed = year_to + 1

    capture_years = extract_capture_years(title)
    if any(y < min_allowed for y in capture_years):
        return False

    exif_year = extract_exif_year(extmetadata)
    if exif_year is not None and exif_year < min_allowed:
        return False

    model_years = extract_model_years(title, model)
    if any(y < min_allowed or y > max_allowed for y in model_years):
        return False

    if year_from >= 2024:
        has_valid_year = (
            any(min_allowed <= y <= max_allowed for y in model_years + capture_years)
            or (exif_year is not None and min_allowed <= exif_year <= max_allowed)
        )
        chassis_codes = extract_chassis_codes(generation)
        norm_title = re.sub(r"[^a-z0-9]", "", title.lower())
        has_chassis = any(c.lower() in norm_title for c in chassis_codes)
        if not has_valid_year and not has_chassis:
            return False

    return True


def build_queries(brand: str, model: str, generation: str, year_from: int | None, year_to: int | None) -> list[str]:
    brand_variants = clean_brand_variants(brand) or [brand]
    model_variants = [m.replace("-", " ") for m in clean_model_variants(model)] or [model.replace("-", " ")]
    gen_tokens = extract_generation_tokens(generation)

    target_years = []
    if year_from:
        target_years.append(year_from)
        if year_to:
            recent = min(year_to, CURRENT_YEAR)
            if recent not in target_years:
                target_years.append(recent)
        if year_from + 1 <= CURRENT_YEAR and (year_from + 1) not in target_years:
            target_years.append(year_from + 1)

    queries = []
    if len(brand_variants) > 1 and len(model_variants) >= len(brand_variants):
        pairs = list(zip(brand_variants, model_variants))
    else:
        pairs = [(b, m) for b in brand_variants[:2] for m in model_variants[:4]]

    for b, m in pairs:
        for yr in target_years:
            for gen in gen_tokens[:2]:
                queries.append(f"{yr} {b} {m} {gen}")
            queries.append(f"{yr} {b} {m}")

    for b, m in pairs:
        for gen in gen_tokens[:3]:
            queries.append(f"{b} {m} {gen}")
        queries.append(f"{b} {m}")
        if year_from and year_from >= 2025:
            base_m = re.sub(r"\b(?:EV|Hybrid|PHEV)\b", "", m, flags=re.IGNORECASE).strip()
            if base_m:
                queries.append(f"{b} {base_m} Prototype")
                queries.append(f"{b} {base_m}")

    return list(dict.fromkeys(queries))


def search_wikimedia_candidates(
    brand: str,
    model: str,
    generation: str,
    year_from: int | None,
    year_to: int | None,
    blacklist_filenames: set[str],
    blacklist_urls: set[str],
) -> list[dict]:
    queries = build_queries(brand, model, generation, year_from, year_to)
    candidates_by_title: dict[str, dict] = {}

    for query in queries:
        if len(candidates_by_title) >= MAX_IMAGES_PER_CAR * 2:
            break

        params = {
            "action": "query",
            "generator": "search",
            "gsrsearch": query.replace("-", " "),
            "gsrnamespace": "6",
            "gsrlimit": "25",
            "prop": "imageinfo",
            "iiprop": "url|size|extmetadata",
            "iiurlwidth": "1280",
            "format": "json",
        }
        try:
            resp = request_with_retry(WIKIMEDIA_API, params=params, timeout=25)
            if resp is None or resp.status_code != 200:
                continue
            pages = resp.json().get("query", {}).get("pages", {}).values()
        except Exception as exc:
            print(f"  [WARN] Wikimedia request failed for '{query}': {exc}")
            continue

        for page in pages:
            title = page.get("title", "")
            lower_title = title.lower()

            if not lower_title.endswith((".jpg", ".jpeg", ".png", ".webp")):
                continue
            if is_junk_title(title):
                continue

            filename = title.removeprefix("File:")
            if filename.lower() in blacklist_filenames or lower_title in blacklist_filenames:
                continue

            infos = page.get("imageinfo") or []
            if not infos:
                continue
            info = infos[0]

            download_url = info.get("thumburl") or info.get("url")
            source_url = info.get("descriptionurl") or f"https://commons.wikimedia.org/wiki/{title.replace(' ', '_')}"
            if not download_url or download_url in blacklist_urls or source_url in blacklist_urls:
                continue

            width = info.get("thumbwidth") or info.get("width") or 0
            height = info.get("thumbheight") or info.get("height") or 0
            if width < MIN_SOURCE_WIDTH_PX or height <= 0 or width < height:
                continue

            extmetadata = info.get("extmetadata") or {}
            lic = evaluate_license(extmetadata)
            if lic is None:
                continue

            if not matches_identity(title, brand, model, generation):
                continue
            if not matches_year_range(title, model, generation, year_from, year_to, extmetadata):
                continue

            author = strip_html(extmetadata.get("Artist", {}).get("value", "")) or "Wikimedia Commons contributor"
            exterior_bonus = 25_000 if any(w in lower_title for w in EXTERIOR_BOOST_KEYWORDS) else 0
            model_years = extract_model_years(title, model)
            in_range_year = any(
                (year_from - 1) <= y <= ((year_to or CURRENT_YEAR) + 1)
                for y in model_years
            ) if year_from else False
            year_bonus = 50_000 if in_range_year else 0
            score = width + exterior_bonus + year_bonus
            if title not in candidates_by_title or score > candidates_by_title[title]["score"]:
                candidates_by_title[title] = {
                    "title": title,
                    "filename": filename,
                    "download_url": download_url,
                    "source_url": source_url,
                    "author": author[:180],
                    "license": lic["license"],
                    "license_url": lic["license_url"],
                    "attribution_required": lic["attribution_required"],
                    "share_alike": lic["share_alike"],
                    "score": score,
                }

    return sorted(candidates_by_title.values(), key=lambda x: x["score"], reverse=True)


def download_and_convert_webp(url: str, dest_path: Path) -> str | None:
    try:
        resp = request_with_retry(url, timeout=30)
        if resp is None or resp.status_code != 200 or len(resp.content) < 5_000:
            code = resp.status_code if resp is not None else "no-response"
            print(f"  [WARN] Skip {url}: HTTP {code}")
            return None

        with Image.open(io.BytesIO(resp.content)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode in ("RGBA", "LA", "P"):
                background = Image.new("RGB", img.size, (15, 23, 42))
                if img.mode == "P":
                    img = img.convert("RGBA")
                background.paste(img, mask=img.split()[-1] if "A" in img.getbands() else None)
                img = background
            elif img.mode != "RGB":
                img = img.convert("RGB")

            if img.width > MAX_IMAGE_WIDTH_PX:
                ratio = MAX_IMAGE_WIDTH_PX / float(img.width)
                new_height = max(1, int(round(img.height * ratio)))
                img = img.resize((MAX_IMAGE_WIDTH_PX, new_height), Image.Resampling.LANCZOS)

            dest_path.parent.mkdir(parents=True, exist_ok=True)
            img.save(dest_path, format="WEBP", quality=WEBP_QUALITY, method=6)

        return hashlib.sha256(dest_path.read_bytes()).hexdigest()
    except Exception as exc:
        print(f"  [WARN] Failed to convert {url}: {exc}")
        if dest_path.exists():
            dest_path.unlink(missing_ok=True)
        return None


def collect_db_files() -> list[Path]:
    files = []
    if CARS_DB_PATH.exists():
        files.append(CARS_DB_PATH)
    if BATCHES_DIR.exists():
        files.extend(sorted(BATCHES_DIR.glob("*.json")))
    return files


def safe_car_slug(car_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_\-]", "_", car_id).strip("_").lower()


def main() -> None:
    db_files = collect_db_files()
    if not db_files:
        print("Не найдены cars_db.json или batches/*.json — нечего обрабатывать.")
        return

    blacklist = load_json(BLACKLIST_PATH, {"blocked_filenames": [], "blocked_urls": []})
    blocked_filenames = {x.lower() for x in blacklist.get("blocked_filenames", [])}
    blocked_urls = set(blacklist.get("blocked_urls", []))

    manifest = load_json(
        MANIFEST_PATH,
        {
            "manifest_version": 1,
            "base_url": f"{REPO_BASE_PAGES_URL}/images/",
            "generated_at": "",
            "cars": {},
        },
    )
    manifest["base_url"] = f"{REPO_BASE_PAGES_URL}/images/"
    manifest_cars: dict = manifest.setdefault("cars", {})

    parsed_dbs = [(path, load_json(path, {})) for path in db_files]

    unique_cars: dict[str, dict] = {}
    for path, db_data in parsed_dbs:
        for car in extract_cars_list(db_data, path):
            cid = car.get("id")
            if cid and cid not in unique_cars:
                unique_cars[cid] = car

    processed_new = 0
    manifest_changed = False

    for cid, entries in list(manifest_cars.items()):
        car = unique_cars.get(cid)
        valid_entries = []
        for entry in entries:
            rel_file = entry.get("file", "")
            src_url = entry.get("source_url", "")
            orig_name = unquote(src_url.rsplit("/", 1)[-1]).removeprefix("File:")
            file_path = IMAGES_DIR / rel_file
            wrong_year = (
                car is not None
                and not matches_year_range(
                    orig_name,
                    car.get("model", ""),
                    car.get("generation", ""),
                    car.get("year_from"),
                    car.get("year_to"),
                )
            )
            is_blocked = (
                src_url in blocked_urls
                or orig_name.lower() in blocked_filenames
                or is_junk_title(orig_name)
                or wrong_year
            )
            if is_blocked:
                if file_path.exists():
                    file_path.unlink()
                manifest_changed = True
                continue
            if file_path.exists() and file_path.stat().st_size > 1000:
                valid_entries.append(entry)
            else:
                manifest_changed = True
        manifest_cars[cid] = valid_entries

    for cid, car in unique_cars.items():
        existing_entries = manifest_cars.get(cid, [])
        if len(existing_entries) >= MIN_IMAGES_PER_CAR:
            continue

        if MAX_CARS_PER_RUN > 0 and processed_new >= MAX_CARS_PER_RUN:
            print(f"Достигнут лимит MAX_CARS_PER_RUN={MAX_CARS_PER_RUN}. Остальные обработаются при следующем запуске.")
            break

        brand = car.get("brand", "")
        model = car.get("model", "")
        generation = car.get("generation", "")
        year_from = car.get("year_from")
        year_to = car.get("year_to")
        print(f"Поиск фото для [{cid}] {brand} {model} ({generation}, {year_from}-{year_to})...")

        candidates = search_wikimedia_candidates(
            brand=brand,
            model=model,
            generation=generation,
            year_from=year_from,
            year_to=year_to,
            blacklist_filenames=blocked_filenames,
            blacklist_urls=blocked_urls,
        )

        existing_sources = {e.get("source_url") for e in existing_entries}
        slug = safe_car_slug(cid)
        next_index = 1
        existing_files = {e.get("file") for e in existing_entries}

        for cand in candidates:
            if len(existing_entries) >= MAX_IMAGES_PER_CAR:
                break
            if cand["source_url"] in existing_sources:
                continue

            while f"{slug}/{next_index}.webp" in existing_files:
                next_index += 1

            rel_path = f"{slug}/{next_index}.webp"
            dest_path = IMAGES_DIR / rel_path
            sha256 = download_and_convert_webp(cand["download_url"], dest_path)
            if not sha256:
                continue

            existing_entries.append(
                {
                    "file": rel_path,
                    "sha256": sha256,
                    "size_bytes": dest_path.stat().st_size,
                    "author": cand["author"],
                    "license": cand["license"],
                    "license_url": cand["license_url"],
                    "source_url": cand["source_url"],
                    "attribution_required": cand["attribution_required"],
                    "share_alike": cand["share_alike"],
                    "modified": True,
                }
            )
            existing_sources.add(cand["source_url"])
            existing_files.add(rel_path)
            next_index += 1
            manifest_changed = True

        manifest_cars[cid] = existing_entries
        processed_new += 1
        print(f"  -> Итого фото для {cid}: {len(existing_entries)}")

    db_files_changed = False
    for path, db_data in parsed_dbs:
        file_modified = False
        for car in extract_cars_list(db_data, path):
            cid = car.get("id")
            entries = manifest_cars.get(cid, [])
            new_urls = "|".join(f"{REPO_BASE_PAGES_URL}/images/{e['file']}" for e in entries)
            if (car.get("image_url") or "") != new_urls:
                car["image_url"] = new_urls
                file_modified = True

        if file_modified:
            save_json(path, db_data)
            db_files_changed = True

    if manifest_changed:
        manifest["manifest_version"] = int(manifest.get("manifest_version", 0)) + 1
        manifest["generated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        save_json(MANIFEST_PATH, manifest)

    if manifest_changed or db_files_changed:
        version_data = load_json(
            VERSION_PATH,
            {
                "version": 1,
                "db_version": 1,
                "schema_version": 3,
                "download_url": f"{REPO_BASE_PAGES_URL}/cars_db.json",
            },
        )
        new_ver = max(int(version_data.get("version", 0)), int(version_data.get("db_version", 0))) + 1
        version_data["version"] = new_ver
        version_data["db_version"] = new_ver
        version_data["images_manifest_version"] = manifest.get("manifest_version", 1)
        version_data["images_manifest_url"] = f"{REPO_BASE_PAGES_URL}/images_manifest.json"
        version_data["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        save_json(VERSION_PATH, version_data)
        print(f"Готово! Обновлён version.json -> v{new_ver}")
    else:
        print("Изменений нет, все картинки уже актуальны.")


if __name__ == "__main__":
    main()
