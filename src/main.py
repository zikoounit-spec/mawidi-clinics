import argparse
import hashlib
import html
import json
import os
import re
import time
import urllib.parse
from datetime import date, datetime
from pathlib import Path
from typing import Any

import requests

try:
    from ddgs import DDGS
except ImportError:
    from duckduckgo_search import DDGS

from google import genai
from google.genai import types

ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = ROOT / "data" / "state.json"
LOG_PATH = ROOT / "data" / "clinics_log.json"
TEMPLATE_PATH = ROOT / "template" / "index.html"
DOCS_CLINICS_DIR = ROOT / "docs" / "clinics"

GEMINI_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
]

MOROCCO_CITIES = [
    ("Casablanca", "الدار البيضاء"),
    ("Rabat", "الرباط"),
    ("Tangier", "طنجة"),
    ("Marrakech", "مراكش"),
    ("Fes", "فاس"),
    ("Agadir", "أكادير"),
]

GULF_CITIES = [
    ("Riyadh", "الرياض", "SA"),
    ("Jeddah", "جدة", "SA"),
    ("Dubai", "دبي", "AE"),
    ("Abu Dhabi", "أبوظبي", "AE"),
    ("Doha", "الدوحة", "QA"),
    ("Kuwait City", "الكويت", "KW"),
]

PHONE_REGEX = {
    "MA": re.compile(r"^212[67]\d{8}$"),
    "SA": re.compile(r"^9665\d{8}$"),
    "AE": re.compile(r"^9715\d{8}$"),
    "QA": re.compile(r"^974[3567]\d{7}$"),
    "KW": re.compile(r"^965[569]\d{7}$"),
}


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def get_or_init_start_date() -> date:
    state = load_json(STATE_PATH, {})
    if not state.get("start_date"):
        today_str = datetime.utcnow().strftime("%Y-%m-%d")
        state["start_date"] = today_str
        save_json(STATE_PATH, state)
    return datetime.strptime(state["start_date"], "%Y-%m-%d").date()


def get_daily_quotas(start_date: date, today: date | None = None) -> dict[str, int]:
    ref_day = today or datetime.utcnow().date()
    days = max(0, (ref_day - start_date).days)
    if days < 30:
        return {"MA": 10, "GULF": 0}
    if days < 60:
        return {"MA": 10, "GULF": 5}
    return {"MA": 5, "GULF": 10}


def normalize_phone(raw_phone: str, country_code: str) -> str | None:
    if not raw_phone:
        return None
    digits = re.sub(r"\D", "", str(raw_phone))
    if digits.startswith("00"):
        digits = digits[2:]

    if country_code == "MA":
        if digits.startswith("0") and len(digits) == 10:
            digits = "212" + digits[1:]
        elif len(digits) == 9 and digits[0] in ("6", "7"):
            digits = "212" + digits
    elif country_code in ("SA", "AE"):
        code = "966" if country_code == "SA" else "971"
        if digits.startswith("05") and len(digits) == 10:
            digits = code + digits[1:]
        elif digits.startswith("5") and len(digits) == 9:
            digits = code + digits
    elif country_code in ("QA", "KW"):
        code = "974" if country_code == "QA" else "965"
        if len(digits) == 8:
            digits = code + digits

    pattern = PHONE_REGEX.get(country_code)
    if pattern and pattern.match(digits):
        return digits
    return None


def make_ascii_slug(name: str, phone: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    short_hash = hashlib.md5(phone.encode("utf-8")).hexdigest()[:6]
    if base:
        return f"{base[:36]}-{short_hash}"
    return f"clinic-{short_hash}"


def fetch_overpass_clinics(city_en: str, limit: int = 20) -> list[dict[str, str]]:
    query = f"""
    [out:json][timeout:20];
    area["name:en"="{city_en}"]->.searchArea;
    (
      node["amenity"~"dentist|clinic"](area.searchArea);
      way["amenity"~"dentist|clinic"](area.searchArea);
    );
    out center {limit};
    """
    results: list[dict[str, str]] = []
    try:
        resp = requests.post(
            "https://overpass-api.de/api/interpreter",
            data={"data": query},
            timeout=25,
        )
        if resp.status_code != 200:
            return results
        for el in resp.json().get("elements", []):
            tags = el.get("tags", {})
            name = tags.get("name") or tags.get("name:ar") or tags.get("name:fr")
            phone = tags.get("phone") or tags.get("contact:phone") or tags.get("contact:whatsapp")
            website = tags.get("website") or tags.get("contact:website") or ""
            if name and phone and not website:
                results.append(
                    {
                        "name": name,
                        "phone": phone,
                        "website": website,
                        "source": "osm",
                    }
                )
    except Exception:
        pass
    return results


def fetch_ddg_clinics(city_ar: str, city_en: str, country_code: str) -> list[dict[str, str]]:
    queries = [
        f"عيادة أسنان {city_ar} واتساب 06 OR 07" if country_code == "MA" else f"عيادة أسنان وتجميل {city_ar} واتساب 05",
        f"centre dentaire esthetique {city_en} whatsapp" if country_code == "MA" else f"dental aesthetic clinic {city_en} whatsapp",
    ]
    results: list[dict[str, str]] = []
    try:
        with DDGS() as ddgs:
            for q in queries:
                for item in ddgs.text(q, max_results=8):
                    results.append(
                        {
                            "title": item.get("title", ""),
                            "snippet": item.get("body", ""),
                            "url": item.get("href", ""),
                            "source": "ddg",
                        }
                    )
    except Exception:
        pass
    return results


def qualify_with_gemini(
    client: genai.Client,
    raw_candidates: list[dict[str, str]],
    city_ar: str,
    country_code: str,
    needed: int,
) -> list[dict[str, Any]]:
    if not raw_candidates or needed <= 0:
        return []

    currency = {
        "MA": "درهم",
        "SA": "ريال",
        "AE": "درهم إماراتي",
        "
