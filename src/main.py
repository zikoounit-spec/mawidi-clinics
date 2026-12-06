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
        "QA": "ريال قطري",
        "KW": "د.ك",
    }.get(country_code, "درهم")

    prompt = f"""
أنت محلل بيانات طبية صارم. أمامك نتائج خام لعيادات في مدينة {city_ar} (رمز الدولة: {country_code}).
استخرج منها فقط العيادات الحقيقية المؤهلة (بحد أقصى {needed} عيادات) التي تحقق جميع هذه الشروط:
1. عيادة أسنان أو تجميل طبي/ليزر ولديها رقم هاتف محمول واضح في النص (تجاهل الأرقام الأرضية الثابتة أو الإعلانات العامة).
2. لا يظهر أنها تمتلك موقع حجز إلكتروني متطور.
3. أعطني مصفوفة JSON فقط بالشكل التالي:
[
  {{
    "name": "اسم العيادة الحقيقي",
    "phone": "الرقم كما ورد",
    "specialty": "طب الأسنان التجميلي والزراعة أو التجميل الطبي",
    "slug_hint": "english-ascii-name",
    "treatments": [
      {{"name": "استشارة وفحص شامل", "name_alt": "Consultation", "price": "200 {currency}"}},
      {{"name": "تبييض الأسنان بالليزر", "name_alt": "Blanchiment Laser", "price": "1500 {currency}"}},
      {{"name": "زراعة وتقويم الأسنان", "name_alt": "Implant / Orthodontie", "price": "حسب الحالة"}},
      {{"name": "تنظيف وعلاج اللثة", "name_alt": "Détartrage", "price": "400 {currency}"}}
    ]
  }}
]

البيانات الخام:
{json.dumps(raw_candidates[:20], ensure_ascii=False)}
"""
    for model_name in GEMINI_MODELS:
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.2,
                    ),
                )
                parsed = json.loads(response.text)
                if isinstance(parsed, list):
                    print(f"[{city_ar}] Used {model_name}: {len(parsed)} candidates")
                    return parsed
            except Exception as exc:
                print(f"[{city_ar}] {model_name} attempt {attempt + 1} failed: {exc}")
                time.sleep(3)
    return []


def render_clinic_page(clinic: dict[str, Any], country_code: str) -> str:
    tpl = TEMPLATE_PATH.read_text(encoding="utf-8")
    secondary_lang = "fr" if country_code == "MA" else "en"
    maps_q = urllib.parse.quote(f"{clinic['name']} {clinic['city']}")
    maps_url = f"https://www.google.com/maps/search/?api=1&query={maps_q}"

    replacements = {
        "{{CLINIC_NAME}}": html.escape(clinic["name"]),
        "{{CLINIC_NAME_JS}}": json.dumps(clinic["name"], ensure_ascii=False),
        "{{CITY}}": html.escape(clinic["city"]),
        "{{SPECIALTY}}": html.escape(clinic["specialty"]),
        "{{CLINIC_PHONE}}": clinic["phone"],
        "{{MAPS_URL}}": maps_url,
        "{{SECONDARY_LANG}}": secondary_lang,
        "{{APPS_SCRIPT_URL}}": "",
        "{{TREATMENTS_JSON}}": json.dumps(clinic["treatments"], ensure_ascii=False),
    }
    rendered = tpl
    for k, v in replacements.items():
        rendered = rendered.replace(k, v)
    return rendered


def validate_rendered_html(rendered: str, phone: str) -> bool:
    if "{{" in rendered or "}}" in rendered:
        return False
    if f"https://wa.me/{phone}" not in rendered and f'CLINIC_PHONE = "{phone}"' not in rendered:
        return False
    if len(rendered) < 500:
        return False
    return True


def build_outreach_pitch(clinic_name: str, city: str, demo_url: str, country_code: str) -> str:
    if country_code == "MA":
        return (
            f"السلام عليكم، تبارك الله على {clinic_name} فـ{city}. "
            f"لاحظت أن المرضى لي كيجيو من إنستغرام وخرائط جوجل كيحتاجو يتسناو الرد باش ياخدو موعد. "
            f"جهزت لكم نموذج حجز أوتوماتيكي باسم عيادتكم يمنع تضارب المواعيد وكيوصل الطلب مرتب لواتساب السكرتيرة في 5 ثواني.\n"
            f"جربوه مجاناً هنا: {demo_url}\n"
            f"التفعيل الكامل والربط مع جدول العيادة بباقة واحدة شاملة (2500 درهم للسنة كاملة). إلا عجبكم نفعلوه لكم اليوم."
        )
    return (
        f"السلام عليكم، يعطيكم العافية في {clinic_name} ({city}). "
        f"لاحظت أن الحجز يتم بالرد اليدوي على الرسائل، وهذا أحياناً يضيع مراجعين مستعجلين. "
        f"صممت لكم نظام حجز فوري باسم عيادتكم يمنع تضارب المواعيد ويرسل بيانات المراجع مرتبة مباشرة لواتساب الاستقبال.\n"
        f"جربوا النموذج الآن: {demo_url}\n"
        f"الباقة الكاملة شاملة الربط مع جدول العيادة والتحديثات بـ 650 دولاراً للسنة كاملة. إذا ناسبكم نفعّله لكم اليوم."
    )


def send_telegram_clinic(bot_token: str, chat_id: str, clinic: dict[str, Any], demo_url: str) -> None:
    pitch = build_outreach_pitch(clinic["name"], clinic["city"], demo_url, clinic["country"])
    wa_outreach_url = f"https://wa.me/{clinic['phone']}?text={urllib.parse.quote(pitch)}"
    text = (
        f"🏥 <b>{html.escape(clinic['name'])}</b>\n"
        f"📍 {html.escape(clinic['city'])} ({clinic['country']}) | {html.escape(clinic['specialty'])}\n"
        f"📱 <code>+{clinic['phone']}</code>\n\n"
        f"🔗 <a href=\"{html.escape(demo_url)}\">معاينة نموذج العيادة</a>\n"
        f"💬 <a href=\"{html.escape(wa_outreach_url)}\">إرسال العرض على واتساب الآن</a>"
    )
    resp = requests.post(
        f"https://api.telegram.org/bot{bot_token}/sendMessage",
        json={
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=20,
    )
    resp.raise_for_status()


def get_pages_base_url() -> str:
    env_url = os.getenv("PAGES_BASE_URL", "").strip().rstrip("/")
    if env_url:
        return env_url
    repo = os.getenv("GITHUB_REPOSITORY", "zikoounit-spec/mawidi-clinics")
    owner, name = repo.split("/", 1)
    return f"https://{owner}.github.io/{name}"


def run_dry_check() -> None:
    assert normalize_phone("06 12 34 56 78", "MA") == "212612345678"
    assert normalize_phone("05 22 34 56 78", "MA") is None
    assert normalize_phone("0551234567", "SA") == "966551234567"
    assert normalize_phone("+971 50 123 4567", "AE") == "971501234567"
    assert get_daily_quotas(date(2026, 1, 1), date(2026, 1, 15)) == {"MA": 10, "GULF": 0}
    assert get_daily_quotas(date(2026, 1, 1), date(2026, 2, 5)) == {"MA": 10, "GULF": 5}
    assert get_daily_quotas(date(2026, 1, 1), date(2026, 3, 15)) == {"MA": 5, "GULF": 10}

    sample = {
        "name": "عيادة الابتسامة",
        "city": "طنجة",
        "country": "MA",
        "specialty": "طب الأسنان التجميلي",
        "phone": "212612345678",
        "treatments": [
            {"name": "تبييض بالليزر", "name_alt": "Blanchiment", "price": "1500 درهم"}
        ],
    }
    html_out = render_clinic_page(sample, "MA")
    assert validate_rendered_html(html_out, "212612345678")
    slug = make_ascii_slug("clinique-ibtisama", "212612345678")
    assert re.match(r"^[a-z0-9-]+$", slug)
    print("DRY RUN PASSED")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.dry_run:
        run_dry_check()
        return

    gemini_key = os.environ["GEMINI_API_KEY"]
    tg_token = os.environ["TELEGRAM_BOT_TOKEN"]
    tg_chat_id = os.environ["TELEGRAM_CHAT_ID"]

    client = genai.Client(api_key=gemini_key)
    start_date = get_or_init_start_date()
    quotas = get_daily_quotas(start_date)
    clinics_log: list[dict[str, Any]] = load_json(LOG_PATH, [])
    seen_phones = {c["phone"] for c in clinics_log}
    seen_slugs = {c["slug"] for c in clinics_log}
    base_url = get_pages_base_url()

    targets: list[tuple[str, str, str, int]] = []
    if quotas["MA"] > 0:
        for city_en, city_ar in MOROCCO_CITIES:
            targets.append((city_en, city_ar, "MA", quotas["MA"]))
    if quotas["GULF"] > 0:
        for city_en, city_ar, c_code in GULF_CITIES:
            targets.append((city_en, city_ar, c_code, quotas["GULF"]))

    added_ma = 0
    added_gulf = 0

    for city_en, city_ar, country_code, _ in targets:
        if country_code == "MA" and added_ma >= quotas["MA"]:
            continue
        if country_code != "MA" and added_gulf >= quotas["GULF"]:
            continue

        remaining = (
            quotas["MA"] - added_ma
            if country_code == "MA"
            else quotas["GULF"] - added_gulf
        )
        raw = fetch_overpass_clinics(city_en) + fetch_ddg_clinics(city_ar, city_en, country_code)
        qualified = qualify_with_gemini(client, raw, city_ar, country_code, min(remaining, 4))

        for item in qualified:
            phone = normalize_phone(item.get("phone", ""), country_code)
            if not phone or phone in seen_phones:
                continue

            slug = make_ascii_slug(item.get("slug_hint", ""), phone)
            if slug in seen_slugs:
                continue

            clinic = {
                "name": item.get("name", "عيادة خاصة").strip(),
                "city": city_ar,
                "country": country_code,
                "specialty": item.get("specialty", "طب الأسنان والتجميل").strip(),
                "phone": phone,
                "slug": slug,
                "treatments": item.get("treatments") or [
                    {"name": "استشارة وفحص", "name_alt": "Consultation", "price": "200"}
                ],
                "date_added": datetime.utcnow().strftime("%Y-%m-%d"),
            }

            rendered = render_clinic_page(clinic, country_code)
            if not validate_rendered_html(rendered, phone):
                continue

            out_dir = DOCS_CLINICS_DIR / slug
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "index.html").write_text(rendered, encoding="utf-8")

            demo_url = f"{base_url}/clinics/{slug}/"
            clinic["demo_url"] = demo_url

            send_telegram_clinic(tg_token, tg_chat_id, clinic, demo_url)

            seen_phones.add(phone)
            seen_slugs.add(slug)
            clinics_log.append(clinic)

            if country_code == "MA":
                added_ma += 1
            else:
                added_gulf += 1

            if (country_code == "MA" and added_ma >= quotas["MA"]) or (
                country_code != "MA" and added_gulf >= quotas["GULF"]
            ):
                break

    save_json(LOG_PATH, clinics_log)
    print(f"Completed: added_ma={added_ma}, added_gulf={added_gulf}")


if __name__ == "__main__":
    main()
