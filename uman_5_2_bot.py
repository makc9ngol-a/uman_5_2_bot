"""
Telegram-бот для моніторингу графіків відключень світла (АТ "Черкасиобленерго", черга 5.2)
у форматі каналу dp_dtek_6_1:
- генерує PNG-таблицю на 2 дні (сьогодні та завтра) з підтримкою півгодинних інтервалів;
- формує підпис з суцільними інтервалами 🟢 / ⭕ та підрахунком годин;
- надсилає/оновлює оперативне зведення в цитаті (blockquote).

Встановлення залежностей:
    pip install requests beautifulsoup4 pillow
"""

import io
import json
import os
import re
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageFont

# ===================== НАЛАШТУВАННЯ =====================
BOT_TOKEN = os.getenv("BOT_TOKEN", "ВАШ_ТОКЕН_БОТА")
TARGET_CHAT = os.getenv("TARGET_CHAT", "@ваш_канал")  # або "-100xxxxxxxxxx"
CHANNEL_LINK = os.getenv("CHANNEL_LINK", "https://t.me/ваш_канал")
CHANNEL_LABEL = os.getenv("CHANNEL_LABEL", "Графіки Черкасиобленерго")
SOURCE_URL = "https://t.me/s/pat_cherkasyoblenergo"
QUEUE = "5.2"
STATE_FILE = "state.json"
TZ = ZoneInfo("Europe/Kyiv")
CHECK_INTERVAL_SECONDS = 180  # перевірка кожні 3 хвилини
# ========================================================

MONTHS_GEN = {
    "січня": 1, "лютого": 2, "березня": 3, "квітня": 4,
    "травня": 5, "червня": 6, "липня": 7, "серпня": 8,
    "вересня": 9, "жовтня": 10, "листопада": 11, "грудня": 12,
}
MONTHS_GEN_REV = {v: k for k, v in MONTHS_GEN.items()}
WEEKDAYS_UA = [
    "Понеділок", "Вівторок", "Середа", "Четвер",
    "П'ятниця", "Субота", "Неділя",
]


# ---------------------- ШРИФТИ ----------------------
def load_font(size: int, bold: bool = False):
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/calibrib.ttf" if bold else "C:/Windows/Fonts/calibri.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


# ------------------- РОБОТА З ЧАСОМ -------------------
def to_minutes(hhmm: str, is_end: bool = False) -> int:
    h, m = map(int, hhmm.split(":"))
    if h == 24 and m == 0:
        return 1440
    if is_end and h == 0 and m == 0:
        return 1440
    return h * 60 + m


def fmt_minutes(mins: int) -> str:
    if mins == 1440:
        return "00:00"
    return f"{mins // 60:02d}:{mins % 60:02d}"


def fmt_hours(mins: int) -> str:
    hrs = mins / 60
    if abs(hrs - round(hrs)) < 1e-6:
        return f"{int(round(hrs))}"
    return f"{hrs:.1f}".rstrip("0").rstrip(".")


def normalize_outages(intervals: list[list[str]]) -> list[tuple[int, int]]:
    """Перетворює текстові інтервали на відсортовані й об'єднані діапазони у хвилинах."""
    ranges = []
    for s, e in intervals:
        sm = to_minutes(s, is_end=False)
        em = to_minutes(e, is_end=True)
        if em > sm:
            ranges.append((sm, em))
    ranges.sort()
    merged = []
    for sm, em in ranges:
        if merged and sm <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], em))
        else:
            merged.append((sm, em))
    return merged


def build_day_segments(outages: list[tuple[int, int]]) -> list[tuple[int, int, bool]]:
    """Повертає суцільний список (start_min, end_min, has_power) на 00:00 - 24:00."""
    segments = []
    cursor = 0
    for sm, em in outages:
        if sm > cursor:
            segments.append((cursor, sm, True))
        segments.append((sm, em, False))
        cursor = em
    if cursor < 1440:
        segments.append((cursor, 1440, True))
    return segments


def is_minute_outage(minute_start: int, minute_end: int, outages: list[tuple[int, int]]) -> bool:
    for sm, em in outages:
        if sm <= minute_start and em >= minute_end:
            return True
    return False


# ------------------ ПАРСИНГ КАНАЛУ ------------------
def parse_date_from_text(text: str, today: date) -> date | None:
    m = re.search(
        r"(?:на\s+)?\b(\d{1,2})\s+(" + "|".join(MONTHS_GEN.keys()) + r")\b",
        text.lower(),
    )
    if not m:
        return None
    day = int(m.group(1))
    month = MONTHS_GEN[m.group(2)]
    year = today.year
    # Обробка переходу з грудня на січень
    if today.month == 12 and month == 1:
        year += 1
    elif today.month == 1 and month == 12:
        year -= 1
    try:
        return date(year, month, day)
    except ValueError:
        return None


def fetch_schedules_by_date() -> dict[str, dict]:
    """Зчитує останні пости @pat_cherkasyoblenergo та повертає найсвіжіший графік для кожної дати."""
    r = requests.get(SOURCE_URL, timeout=15)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    today = datetime.now(TZ).date()
    pattern = re.compile(rf"(?m)^\s*{re.escape(QUEUE)}\s+([\d:,\s\-–—]+)")
    found = {}

    for wrap in soup.select(".tgme_widget_message_wrap"):
        text_el = wrap.select_one(".tgme_widget_message_text")
        post_el = wrap.select_one(".tgme_widget_message")
        if not text_el or not post_el:
            continue

        text = text_el.get_text("\n")
        if "ГПВ" not in text and "Години відсутності" not in text:
            continue

        d = parse_date_from_text(text, today)
        if not d:
            continue

        match = pattern.search(text)
        if match:
            raw = match.group(1).strip().rstrip(".")
            intervals = re.findall(r"(\d{2}:\d{2})\s*[-–—]\s*(\d{2}:\d{2})", raw)
            if not intervals:
                continue
        else:
            # Якщо це повний графік ГПВ (є щонайменше 2 інші підчерги), а 5.2 відсутня — світло цілий день
            other_queues = re.findall(r"(?m)^\s*[1-6]\.[12]\s+\d{2}:\d{2}", text)
            if len(other_queues) < 2:
                continue
            intervals = []

        # Перезаписуємо — оскільки проходимо зверху вниз, залишається найновіший пост для цієї дати
        found[d.isoformat()] = {
            "post_id": post_el.get("data-post", ""),
            "intervals": [[s, e] for s, e in intervals],
        }
    return found


# ---------------- ГЕНЕРАЦІЯ КАРТИНКИ ----------------
def draw_lightning(draw: ImageDraw.ImageDraw, cx: int, cy: int, size: int, color):
    s = size
    pts = [
        (cx + s * 0.10, cy - s * 0.45),
        (cx - s * 0.25, cy + s * 0.05),
        (cx + s * 0.02, cy + s * 0.05),
        (cx - s * 0.12, cy + s * 0.45),
        (cx + s * 0.25, cy - s * 0.05),
        (cx - s * 0.02, cy - s * 0.05),
    ]
    draw.polygon(pts, fill=color)


def draw_no_power_icon(draw: ImageDraw.ImageDraw, x0: int, y0: int, x1: int, y1: int):
    cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
    size = min(x1 - x0, y1 - y0) * 0.85
    draw_lightning(draw, cx, cy, size, "#1F2937")
    pad = int(size * 0.35)
    draw.line([(cx - pad, cy - pad), (cx + pad, cy + pad)], fill="#64748B", width=3)


def draw_half_power_icon(draw: ImageDraw.ImageDraw, x0: int, y0: int, x1: int, y1: int, first_half_off: bool):
    mid_x = (x0 + x1) // 2
    if first_half_off:
        draw.rectangle([x0 + 1, y0 + 1, mid_x, y1 - 1], fill="#E2E8F0")
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        draw_lightning(draw, cx, cy, min(x1 - x0, y1 - y0) * 0.72, "#F59E0B")
        draw.line([(x0 + 4, y0 + 10), (mid_x - 2, y1 - 10)], fill="#1F2937", width=2)
    else:
        draw.rectangle([mid_x, y0 + 1, x1 - 1, y1 - 1], fill="#E2E8F0")
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        draw_lightning(draw, cx, cy, min(x1 - x0, y1 - y0) * 0.72, "#F59E0B")
        draw.line([(mid_x + 2, y0 + 10), (x1 - 4, y1 - 10)], fill="#1F2937", width=2)


def generate_schedule_image(day1: date, outages1: list[tuple[int, int]],
                            day2: date, outages2: list[tuple[int, int]],
                            updated_at: datetime) -> bytes:
    W, H = 1280, 560
    img = Image.new("RGB", (W, H), "#F8FAFC")
    draw = ImageDraw.Draw(img)

    font_title = load_font(34, bold=True)
    font_badge = load_font(26, bold=True)
    font_sub = load_font(18, bold=False)
    font_head = load_font(16, bold=True)
    font_row = load_font(22, bold=True)
    font_legend = load_font(17, bold=False)
    font_footer = load_font(18, bold=True)

    # Заголовок і жовта плашка
    draw.text((40, 28), "Графік відключень (Черкаси та обл.):", fill="#0F172A", font=font_title)
    draw.rounded_rectangle([W - 245, 22, W - 40, 74], radius=24, fill="#FDE047")
    draw.text((W - 212, 33), f"Черга {QUEUE}", fill="#0F172A", font=font_badge)

    updated_str = updated_at.strftime("%d.%m.%Y %H:%M")
    draw.text((40, 82), f"Дата та час останнього оновлення: {updated_str}", fill="#64748B", font=font_sub)

    # Параметри таблиці
    table_x = 40
    table_y = 125
    label_w = 190
    cell_w = 42
    header_h = 88
    row_h = 72
    table_w = label_w + cell_w * 24
    table_h = header_h + row_h * 2

    # Фон таблиці
    draw.rounded_rectangle(
        [table_x, table_y, table_x + table_w, table_y + table_h],
        radius=16, fill="#FFFFFF", outline="#CBD5E1", width=2,
    )

    # Заголовки колонок (вертикальні 00-01 ... 23-24)
    draw.rectangle([table_x + 1, table_y + 1, table_x + table_w - 1, table_y + header_h], fill="#F1F5F9")
    draw.text((table_x + 22, table_y + 22), "Часові\nпроміжки", fill="#0F172A", font=font_head)

    for h in range(24):
        cx = table_x + label_w + h * cell_w
        draw.line([(cx, table_y), (cx, table_y + table_h)], fill="#CBD5E1", width=1)
        lbl = f"{h:02d}-{h + 1:02d}"
        lbl_img = Image.new("RGBA", (80, 28), (0, 0, 0, 0))
        ld = ImageDraw.Draw(lbl_img)
        ld.text((4, 2), lbl, fill="#0F172A", font=font_head)
        rot = lbl_img.rotate(270, expand=True)
        img.paste(rot, (cx + (cell_w - rot.width) // 2, table_y + (header_h - rot.height) // 2 + 4), rot)

    # Лінії між рядками
    draw.line([(table_x, table_y + header_h), (table_x + table_w, table_y + header_h)], fill="#CBD5E1", width=2)
    draw.line([(table_x, table_y + header_h + row_h), (table_x + table_w, table_y + header_h + row_h)], fill="#CBD5E1", width=1)

    # Заповнення 2 рядків (сьогодні, завтра)
    rows = [(day1, outages1), (day2, outages2)]
    for idx, (d, outages) in enumerate(rows):
        ry0 = table_y + header_h + idx * row_h
        ry1 = ry0 + row_h
        day_label = f"{d.day} {MONTHS_GEN_REV[d.month]}"
        draw.text((table_x + 22, ry0 + 23), day_label, fill="#0F172A", font=font_row)

        for h in range(24):
            x0 = table_x + label_w + h * cell_w
            x1 = x0 + cell_w
            off1 = is_minute_outage(h * 60, h * 60 + 30, outages)
            off2 = is_minute_outage(h * 60 + 30, (h + 1) * 60, outages)

            if off1 and off2:
                draw.rectangle([x0 + 1, ry0 + 1, x1 - 1, ry1 - 1], fill="#E2E8F0")
                draw_no_power_icon(draw, x0, ry0, x1, ry1)
            elif off1 and not off2:
                draw_half_power_icon(draw, x0, ry0, x1, ry1, first_half_off=True)
            elif not off1 and off2:
                draw_half_power_icon(draw, x0, ry0, x1, ry1, first_half_off=False)

    # Легенда
    ly = table_y + table_h + 34
    # Світло є
    draw.rectangle([45, ly, 77, ly + 30], fill="#FFFFFF", outline="#CBD5E1", width=2)
    draw.text((90, ly + 5), "Світло є", fill="#334155", font=font_legend)
    # Світла немає
    draw.rectangle([230, ly, 262, ly + 30], fill="#E2E8F0", outline="#CBD5E1", width=2)
    draw_no_power_icon(draw, 230, ly, 262, ly + 30)
    draw.text((275, ly + 5), "Світла немає", fill="#334155", font=font_legend)
    # Перші 30 хв
    draw.rectangle([470, ly, 502, ly + 30], fill="#FFFFFF", outline="#CBD5E1", width=2)
    draw_half_power_icon(draw, 470, ly, 502, ly + 30, first_half_off=True)
    draw.text((515, ly + 5), "Світла не буде перші 30 хв.", fill="#334155", font=font_legend)
    # Другі 30 хв
    draw.rectangle([820, ly, 852, ly + 30], fill="#FFFFFF", outline="#CBD5E1", width=2)
    draw_half_power_icon(draw, 820, ly, 852, ly + 30, first_half_off=False)
    draw.text((865, ly + 5), "Світла не буде другі 30 хв.", fill="#334155", font=font_legend)

    # Футер
    footer = f"Актуальні графіки Черкасиобленерго: {CHANNEL_LINK.replace('https://', '')}"
    bbox = draw.textbbox((0, 0), footer, font=font_footer)
    fw = bbox[2] - bbox[0]
    draw.text(((W - fw) // 2, H - 52), footer, fill="#0F172A", font=font_footer)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ------------------ ФОРМАТУВАННЯ ТЕКСТУ ------------------
def format_caption(target_date: date, outages: list[tuple[int, int]]) -> str:
    weekday = WEEKDAYS_UA[target_date.weekday()]
    date_str = target_date.strftime("%d.%m.%Y")
    segments = build_day_segments(outages)

    off_mins = sum(e - s for s, e, has_power in segments if not has_power)
    on_mins = 1440 - off_mins

    lines = [f"⚠️ <b>{weekday}, {date_str}</b>"]
    if not outages:
        lines.append(f"🟢 Для черги {QUEUE} відключень не заплановано.")
    else:
        for s, e, has_power in segments:
            icon = "🟢" if has_power else "⭕"
            dur = fmt_hours(e - s)
            lines.append(f"{icon} {fmt_minutes(s)} - {fmt_minutes(e)} ({dur} год.)")

    lines.append(f"📊 <i>Світло є: {fmt_hours(on_mins)} год. | Немає: {fmt_hours(off_mins)} год.</i>")
    lines.append("―――――――――――――――")
    lines.append(f'👉 <a href="{CHANNEL_LINK}">{CHANNEL_LABEL}</a> 👈')
    return "\n".join(lines)


def format_status_message(now: datetime) -> str:
    return (
        f"<blockquote>⚡ <b>ОПЕРАТИВНЕ ЗВЕДЕННЯ (Група {QUEUE})</b>\n"
        f"✅ Згідно з актуальним графіком, сьогодні відключень електроенергії не заплановано.</blockquote>"
    )


# -------------------- TELEGRAM API --------------------
def send_photo(png_bytes: bytes, caption: str):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    r = requests.post(
        url,
        data={"chat_id": TARGET_CHAT, "caption": caption, "parse_mode": "HTML"},
        files={"photo": ("schedule.png", png_bytes, "image/png")},
        timeout=30,
    )
    r.raise_for_status()


def send_or_edit_status(state: dict, now: datetime):
    text = format_status_message(now)
    msg_id = state.get("status_message_id")
    if msg_id:
        if state.get("status_text") == text:
            return
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/editMessageText"
        r = requests.post(
            url,
            json={"chat_id": TARGET_CHAT, "message_id": msg_id, "text": text, "parse_mode": "HTML"},
            timeout=15,
        )
        if r.ok or "message is not modified" in r.text.lower():
            state["status_text"] = text
            return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    r = requests.post(
        url,
        json={"chat_id": TARGET_CHAT, "text": text, "parse_mode": "HTML"},
        timeout=15,
    )
    if r.ok:
        state["status_message_id"] = r.json()["result"]["message_id"]
        state["status_text"] = text


# ----------------------- СТАН -----------------------
def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"schedules": {}, "status_message_id": None}


def save_state(state: dict):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# ----------------------- ГОЛОВНИЙ ЦИКЛ -----------------------
def run_once(state: dict):
    now = datetime.now(TZ)
    today = now.date()
    tomorrow = today + timedelta(days=1)

    fetched = fetch_schedules_by_date()
    changed_dates = []

    for d_iso, entry in fetched.items():
        prev = state["schedules"].get(d_iso)
        if not prev or prev["intervals"] != entry["intervals"]:
            state["schedules"][d_iso] = entry
            changed_dates.append(d_iso)

    if changed_dates:
        out1 = normalize_outages(state["schedules"].get(today.isoformat(), {}).get("intervals", []))
        out2 = normalize_outages(state["schedules"].get(tomorrow.isoformat(), {}).get("intervals", []))

        png_bytes = generate_schedule_image(today, out1, tomorrow, out2, now)
        # Якщо оновився саме завтрашній графік (а сьогоднішній не змінювався) — показуємо в підписі завтра
        if tomorrow.isoformat() in changed_dates and today.isoformat() not in changed_dates:
            caption = format_caption(tomorrow, out2)
        else:
            caption = format_caption(today, out1)
        send_photo(png_bytes, caption)

    send_or_edit_status(state, now)
    save_state(state)


def main():
    state = load_state()
    if os.getenv("RUN_ONCE") == "1":
        run_once(state)
        return
    while True:
        try:
            run_once(state)
        except Exception as e:
            print(f"[{datetime.now(TZ)}] Помилка: {e}")
        time.sleep(CHECK_INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
