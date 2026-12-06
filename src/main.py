import argparse
import hashlib
import html
import json
import os
import random
import re
import shutil
import time
import urllib.parse
from datetime import datetime, timedelta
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
LOG_PATH = ROOT / "data" / "clinics_log.json"
TEMPLATE_PATH = ROOT / "template" / "index.html"
DOCS_CLINICS_DIR = ROOT / "docs" / "clinics"
PENDING_TG_PATH = Path("/tmp/pending_telegram.json")

GEMINI_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
]

DAILY_QUOTA_MA = 10
DAILY_QUOTA_GULF = 5
DEMO_RETENTION_DAYS = 30

MOROCCO_CITIES = [
    ("Casablanca", "الدار البيضاء"), ("Rabat", "الرباط"), ("Tangier", "طنجة"),
    ("Marrakech", "مراكش"), ("Fes", "فاس"), ("Agadir", "أكادير"),
    ("Tetouan", "تطوان"), ("Meknes", "مكناس"), ("Kenitra", "القنيطرة"),
    ("Oujda", "وجدة"), ("Mohammedia", "المحمدية"), ("El Jadida", "الجديدة"),
    ("Nador", "الناظور"), ("Beni Mellal", "بني ملال"),
]

GULF_CITIES = [
    ("Riyadh", "الرياض", "SA"), ("Jeddah", "جدة", "SA"), ("Dammam", "الدمام", "SA"),
    ("Khobar", "الخبر", "SA"), ("Dubai", "دبي", "AE"), ("Abu Dhabi", "أبوظبي", "AE"),
    ("Sharjah", "الشارقة", "AE"), ("Doha", "الدوحة", "QA"), ("Kuwait City", "الكويت", "KW"),
    ("Manama", "المنامة", "BH"), ("Muscat", "مسقط", "OM"),
]

PHONE_REGEX = {
    "MA": re.compile(r"^212[67]\d{8}$"),
    "SA": re.compile(r"^9665\d{8}$"),
    "AE": re.compile(r"^9715\d{8}$"),
    "QA": re.compile(r"^974[3567]\d{7}$"),
    "KW": re.compile(r"^965[569]\d{7}$"),
    "BH": re.compile(r"^973[36]\d{7}$"),
    "OM": re.compile(r"^968[79]\d{7}$"),
}

MA_QUERY_TEMPLATES = [
    "عيادة أسنان {city_ar} واتساب 06 OR 07",
    "تقويم وزراعة الأسنان {city_ar} 06 OR 07",
    "مركز تجميل وليزر {city_ar} واتساب 06 OR 07",
    "centre dentaire {city_en} whatsapp 06 OR 07",
    "orthodontiste implant dentaire {city_en} 06 OR 07",
    "clinique esthetique laser dermatologue {city_en} 06 OR 07",
]

GULF_QUERY_TEMPLATES = [
    "عيادة أسنان {city_ar} واتساب",
    "عيادة تقويم وزراعة أسنان {city_ar} واتساب",
    "عيادة جلدية وليزر وتجميل {city_ar} واتساب",
    "dental clinic {city_en} whatsapp booking",
    "aesthetic dermatology laser clinic {city_en} whatsapp",
]


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def cleanup_expired_demos(clinics_log: list[dict[str, Any]]) -> None:
    cutoff = datetime.utcnow().date() - timedelta(days=DEMO_RETENTION_DAYS)
    for c in clinics_log:
        if c.get("paid"):
            continue
        date_str = c.get("date_added", "")
        slug = c.get("slug", "")
        if not date_str or not slug:
            continue
        try:
            added = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            continue
        if added < cutoff:
            target = DOCS_CLINICS_DIR / slug
            if target.exists() and target.is_dir():
                shutil.rmtree(target)
                print(f"Cleaned expired demo: {slug}")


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
    elif country_code in ("QA", "KW", "BH", "OM"):
        code = {"QA": "974", "KW": "965", "BH": "973", "OM": "968"}[country_code]
        if len(digits) == 8:
            digits = code + digits
    pattern = PHONE_REGEX.get(country_code)
    return digits if (pattern and pattern.match(digits)) else None


def make_ascii_slug(name: str, phone: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    short_hash = hashlib.md5(phone.encode("utf-8")).hexdigest()[:6]
    return f"{base[:36]}-{short_hash}" if base else f"clinic-{short_hash}"


def fetch_overpass_clinics(city_en: str, limit: int = 25) -> list[dict[str, str]]:
    query = (
        f'[out:json][timeout:20];'
        f'area["name:en"="{city_en}"]->.searchArea;'
        f'(node["amenity"~"dentist|clinic"](area.searchArea);'
        f'way["amenity"~"dentist|clinic"](area.searchArea););'
        f'out center {limit};'
    )
    results: list[dict[str, str]] = []
    try:
        resp = requests.post("https://overpass-api.de/api/interpreter", data={"data": query}, timeout=25)
        if resp.status_code != 200:
            return results
        for el in resp.json().get("elements", []):
            tags = el.get("tags", {})
            name = tags.get("name") or tags.get("name:ar") or tags.get("name:fr")
            phone = tags.get("phone") or tags.get("contact:phone") or tags.get("contact:whatsapp")
            website = tags.get("website") or tags.get("contact:website") or ""
            if name and phone and not website:
                results.append({"name": name, "phone": phone, "website": website, "source": "osm"})
    except Exception:
        pass
    random.shuffle(results)
    return results


def fetch_ddg_clinics(city_ar: str, city_en: str, country_code: str) -> list[dict[str, str]]:
    pool = MA_QUERY_TEMPLATES if country_code == "MA" else GULF_QUERY_TEMPLATES
    chosen = random.sample(pool, k=min(3, len(pool)))
    results: list[dict[str, str]] = []
    try:
        with DDGS() as ddgs:
            for tpl in chosen:
                q = tpl.format(city_ar=city_ar, city_en=city_en)
                for item in ddgs.text(q, max_results=8):
                    results.append({
                        "title": item.get("title", ""),
                        "snippet": item.get("body", ""),
                        "url": item.get("href", ""),
                        "source": "ddg",
                    })
    except Exception:
        pass
    random.shuffle(results)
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
        "MA": "درهم", "SA": "ريال", "AE": "درهم إماراتي",
        "QA": "ريال قطري", "KW": "د.ك", "BH": "د.ب", "OM": "ر.ع",
    }.get(country_code, "درهم")
    prompt = (
        f"أنت محلل بيانات طبية صارم. أمامك نتائج خام لعيادات في {city_ar} ({country_code}).\n"
        f"استخرج فقط العيادات الحقيقية المؤهلة (بحد أقصى {needed}) التي تحقق: "
        f"(1) عيادة أسنان أو تجميل طبي/ليزر برقم هاتف محمول واضح (تجاهل الأرضي). "
        f"(2) بدون موقع حجز إلكتروني متطور. "
        f"(3) خصص 4 خدمات وأسعاراً تقديرية بالعملة ({currency}) حسب تخصص كل عيادة.\n"
        f'أرجع مصفوفة JSON فقط: [{{"name":"","phone":"","specialty":"","slug_hint":"ascii-name",'
        f'"treatments":[{{"id":"1","name":"","name_alt":"","price":""}}]}}]\n'
        f"البيانات:\n{json.dumps(raw_candidates[:24], ensure_ascii=False)}"
    )
    for model_name in GEMINI_MODELS:
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.25),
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
    return len(rendered) >= 500


def build_outreach_pitch(clinic_name: str, city: str, demo_url: str, country_code: str) -> str:
    if country_code == "MA":
        return (
            "السلام عليكم دكتور،\n"
            f"لاحظت عند البحث عن {clinic_name} في {city} أن المريض يحتاج ينتظر الرد يدوياً في الرسائل لمعرفة الأوقات المتاحة، وهذا يضيّع غالباً مرضى يتواصلون مساءً أو وقت ضغط العيادة.\n\n"
            "جهزت لك مثالاً جاهزاً باسم عيادتك يختار فيه المريض الخدمة والساعة المتاحة فقط (مع إغلاق الساعات المحجوزة تلقائياً)، لتصل بياناته مرتبة مباشرة إلى واتساب الاستقبال وتُحفظ في سجل العيادة:\n"
            f"{demo_url}\n\n"
            "جرّبه من هاتفك في 10 ثوانٍ؛ إذا رأيت أنه يريح الاستقبال ويمنع ضياع المرضى أخبرني لنربطه برقمكم، وإذا لم يكن ضمن أولوياتكم حالياً يمكنك تجاهل الرسالة بكل رحابة صدر."
        )
    return (
        "السلام عليكم دكتور،\n"
        f"لاحظت عند مراجعة حضور {clinic_name} في {city} أن حجز المواعيد يتم بالرد اليدوي على الرسائل، وهو ما يسبب أحياناً ضياع مراجعين يتواصلون خارج أوقات الدوام أو وقت انشغال الاستقبال.\n\n"
        "أعددت لك نموذجاً تجريبياً باسم عيادتك يتيح للمراجع اختيار الخدمة والوقت المتاح فقط (دون تضارب مواعيد)، لتصل تفاصيله مرتبة مباشرة إلى واتساب الاستقبال وسجل العيادة:\n"
        f"{demo_url}\n\n"
        "يمكنك تجربته على جوالك خلال 10 ثوانٍ؛ إن رأيته مفيداً لعيادتك يسعدني تفعيله لكم، وإن لم يكن ضمن أولوياتكم حالياً فأعتذر على الإزعاج."
    )


def send_telegram_clinic(bot_token: str, chat_id: str, clinic: dict[str, Any]) -> None:
    demo_url = clinic["demo_url"]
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
        json={"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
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


def send_pending_notifications() -> None:
    if not PENDING_TG_PATH.exists():
        print("No pending notifications.")
        return
    tg_token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    tg_chat_id = os.environ["TELEGRAM_CHAT_ID"].strip()
    pending = load_json(PENDING_TG_PATH, [])
    for clinic in pending:
        send_telegram_clinic(tg_token, tg_chat_id, clinic)
        time.sleep(0.5)
    print(f"Sent {len(pending)} Telegram notifications.")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--notify-only", action="store_true")
    args = parser.parse_args()

    if args.notify_only:
        send_pending_notifications()
        return

    gemini_key = os.environ["GEMINI_API_KEY"].strip()
    client = genai.Client(api_key=gemini_key)
    clinics_log: list[dict[str, Any]] = load_json(LOG_PATH, [])
    cleanup_expired_demos(clinics_log)

    seen_phones = {c["phone"] for c in clinics_log}
    seen_slugs = {c["slug"] for c in clinics_log}
    base_url = get_pages_base_url()

    ma_cities = list(MOROCCO_CITIES)
    gulf_cities = list(GULF_CITIES)
    random.shuffle(ma_cities)
    random.shuffle(gulf_cities)

    targets: list[tuple[str, str, str]] = (
        [(e, a, "MA") for e, a in ma_cities]
        + [(e, a, c) for e, a, c in gulf_cities]
    )

    added_ma = 0
    added_gulf = 0
    newly_added: list[dict[str, Any]] = []

    for city_en, city_ar, country_code in targets:
        if country_code == "MA" and added_ma >= DAILY_QUOTA_MA:
            continue
        if country_code != "MA" and added_gulf >= DAILY_QUOTA_GULF:
            continue

        remaining = DAILY_QUOTA_MA - added_ma if country_code == "MA" else DAILY_QUOTA_GULF - added_gulf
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
                "paid": False,
                "treatments": item.get("treatments") or [
                    {"id": "1", "name": "استشارة وفحص", "name_alt": "Consultation", "price": "200"}
                ],
                "date_added": datetime.utcnow().strftime("%Y-%m-%d"),
            }

            rendered = render_clinic_page(clinic, country_code)
            if not validate_rendered_html(rendered, phone):
                continue

            out_dir = DOCS_CLINICS_DIR / slug
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "index.html").write_text(rendered, encoding="utf-8")

            clinic["demo_url"] = f"{base_url}/clinics/{slug}/"
            seen_phones.add(phone)
            seen_slugs.add(slug)
            clinics_log.append(clinic)
            newly_added.append(clinic)

            if country_code == "MA":
                added_ma += 1
            else:
                added_gulf += 1

            if (country_code == "MA" and added_ma >= DAILY_QUOTA_MA) or (
                country_code != "MA" and added_gulf >= DAILY_QUOTA_GULF
            ):
                break

    save_json(LOG_PATH, clinics_log)
    if newly_added:
        save_json(PENDING_TG_PATH, newly_added)
    print(f"Completed: added_ma={added_ma}, added_gulf={added_gulf}")


if __name__ == "__main__":
    main()
