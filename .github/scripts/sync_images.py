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
    "crash", "wreck", "damaged", "salvage", "accident", "rust", "corrosion",
]

EXCLUDED_REGEX = re.compile(
    r"(?:^|[^a-z0-9])(?:" + "|".join(re.escape(k) for k in EXCLUDED_KEYWORDS) + r")(?:e?s)?\d*(?:[^a-z0-9]|$)"
)

GENERIC_MODEL_WORDS = {
    "class", "series", "generation", "hybrid", "electric",
    "allspace", "phev", "awd", "4wd", "fwd", "rwd", "ev",
}

NON_CHASSIS_UPPER_TOKENS = {
    "STLA", "CMF", "TNGA", "MEB", "PPE", "MQB", "MLB", "UKL", "CLAR", "EMP
