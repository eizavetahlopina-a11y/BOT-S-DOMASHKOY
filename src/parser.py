from __future__ import annotations

import hashlib
import io
import json
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from typing import Optional

import pdfplumber
import pymupdf

WEEKDAYS = [
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
]

WEEKDAY_TO_INDEX = {name.lower(): idx for idx, name in enumerate(WEEKDAYS)}


@dataclass
class Lesson:
    time_slot: str
    pair_num: str
    discipline: str
    lesson_type: str
    room: str
    teacher: str

    @property
    def is_empty(self) -> bool:
        return not any(
            [self.discipline, self.lesson_type, self.room, self.teacher]
        )

    @property
    def is_self_study(self) -> bool:
        return "самостоятельной подготовки" in self.discipline.lower()


@dataclass
class DaySchedule:
    weekday_name: str
    weekday_index: int
    date_str: str
    parsed_date: Optional[date]
    lessons: list[Lesson]


@dataclass
class WeekSchedule:
    page_index: int
    week_id: str
    start_date: Optional[date]
    end_date: Optional[date]
    header_range_text: str
    approval_date: Optional[str]
    days: list[DaySchedule]
    content_hash: str
    image_hash: str

    def to_snapshot(self) -> dict:
        return {
            "week_id": self.week_id,
            "header_range_text": self.header_range_text,
            "approval_date": self.approval_date,
            "content_hash": self.content_hash,
            "image_hash": self.image_hash,
            "days": [
                {
                    "weekday_name": d.weekday_name,
                    "weekday_index": d.weekday_index,
                    "date_str": d.date_str,
                    "lessons": [asdict(lesson) for lesson in d.lessons],
                }
                for d in self.days
            ],
        }


def _clean(value: Optional[str]) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value).strip()


def _parse_date(date_str: str) -> Optional[date]:
    m = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", date_str)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(0), "%d.%m.%Y").date()
    except ValueError:
        return None


def _format_time_slot(raw_time: str) -> str:
    cleaned = _clean(raw_time).replace(" ", "")
    m = re.match(r"^(\d{1,2})(\d{2})-(\d{1,2})(\d{2})$", cleaned)
    if not m:
        return raw_time
    h1, m1, h2, m2 = m.groups()
    return f"{int(h1):02d}:{m1}–{int(h2):02d}:{m2}"


def _extract_override_time(discipline: str) -> tuple[Optional[str], str]:
    m = re.match(r"^(\d{1,2})[-:](\d{2})\s+(.+)$", discipline)
    if not m:
        return None, discipline
    hour, minute, rest = m.groups()
    return f"{int(hour):02d}:{minute}", rest.strip()


def _format_lesson_line(lesson: Lesson) -> str:
    if lesson.is_self_study:
        return f"  • 📚 {lesson.discipline.capitalize()}"

    slot_str = _format_time_slot(lesson.time_slot)
    override_time, clean_disc = _extract_override_time(lesson.discipline)

    if override_time:
        time_display = f"с {override_time} (по сетке {lesson.pair_num} пара: {slot_str})"
    else:
        time_display = f"{lesson.pair_num} пара ({slot_str})"

    meta_parts = []
    # Keep lesson_type and room cleanly even if swapped in source PDF
    for val in (lesson.lesson_type, lesson.room):
        if val:
            meta_parts.append(val)
    meta_str = f" [{', '.join(meta_parts)}]" if meta_parts else ""
    teacher_str = f" — {lesson.teacher}" if lesson.teacher else ""

    return f"  • ⏰ {time_display}\n    📖 {clean_disc}{meta_str}{teacher_str}"


def _compute_content_hash(days: list[DaySchedule]) -> str:
    payload = [
        {
            "weekday": d.weekday_name,
            "date": d.date_str,
            "lessons": [asdict(l) for l in d.lessons if not l.is_empty],
        }
        for d in days
    ]
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def parse_schedule_pdf(pdf_bytes: bytes) -> list[WeekSchedule]:
    """Parse all weekly pages from the PDF bytes."""
    weeks: list[WeekSchedule] = []

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page_idx, plumber_page in enumerate(pdf.pages):
                fitz_page = doc[page_idx]
                page_text = fitz_page.get_text("text")

                range_match = re.search(
                    r"расписание\s+с\s+(\d{2}\.\d{2}\.\d{4})\s*г\.?\s*по\s+(\d{2}\.\d{2}\.\d{4})",
                    page_text,
                    re.I,
                )
                start_date: Optional[date] = None
                end_date: Optional[date] = None
                header_range_text = f"Страница {page_idx + 1}"
                base_week_id = f"page_{page_idx + 1}"

                if range_match:
                    s_str, e_str = range_match.groups()
                    start_date = _parse_date(s_str)
                    end_date = _parse_date(e_str)
                    header_range_text = f"{s_str} – {e_str}"
                    base_week_id = f"{s_str}-{e_str}"

                approval_match = re.search(
                    r"«\s*\d{1,2}\s*»\s+[а-яА-ЯёЁ]+\s+\d{4}",
                    page_text,
                )
                approval_date = (
                    _clean(approval_match.group(0)) if approval_match else None
                )

                tables = plumber_page.extract_tables() or []
                days: list[DaySchedule] = []
                current_day: Optional[DaySchedule] = None

                if tables:
                    table = tables[0]
                    for row in table:
                        cells = [_clean(c) for c in row]
                        if not any(cells):
                            continue

                        # Skip header row
                        if cells[0].lower() == "время":
                            continue

                        col1 = cells[1] if len(cells) > 1 else ""
                        day_match = re.match(
                            r"^(Понедельник|Вторник|Среда|Четверг|Пятница|Суббота|Воскресенье)(?:\s+(\d{2}\.\d{2}\.\d{4}))?$",
                            col1,
                            re.I,
                        )
                        if day_match:
                            wname = day_match.group(1).capitalize()
                            d_str = day_match.group(2) or ""
                            p_date = _parse_date(d_str) if d_str else None
                            current_day = DaySchedule(
                                weekday_name=wname,
                                weekday_index=WEEKDAY_TO_INDEX[wname.lower()],
                                date_str=d_str,
                                parsed_date=p_date,
                                lessons=[],
                            )
                            days.append(current_day)
                            continue

                        if current_day is None:
                            continue

                        time_slot = cells[0] if len(cells) > 0 else ""
                        pair_num = cells[2] if len(cells) > 2 else ""
                        discipline = cells[3] if len(cells) > 3 else ""
                        lesson_type = cells[4] if len(cells) > 4 else ""
                        room = cells[5] if len(cells) > 5 else ""
                        teacher = cells[6] if len(cells) > 6 else ""

                        lesson = Lesson(
                            time_slot=time_slot,
                            pair_num=pair_num,
                            discipline=discipline,
                            lesson_type=lesson_type,
                            room=room,
                            teacher=teacher,
                        )
                        if not lesson.is_empty:
                            current_day.lessons.append(lesson)

                # Шапка PDF иногда не обновляется при публикации новой недели
                # (например, «расписание 07.12–13.12», а в колонках 21–27.12).
                # Даты колонок надёжнее: сверяем их с порядком дней недели и
                # при рассогласовании доверяем фактическим датам.
                effective_start = start_date
                effective_end = end_date
                effective_range_text = header_range_text
                if days:
                    anchor = next(
                        (
                            d.parsed_date
                            for d in days
                            if d.weekday_index == 0 and d.parsed_date
                        ),
                        None,
                    )
                    if anchor is None:
                        anchor = next(
                            (d.parsed_date for d in days if d.parsed_date), None
                        )
                    if anchor is not None:
                        matches = sum(
                            1
                            for d in days
                            if d.parsed_date
                            == anchor + timedelta(days=d.weekday_index)
                        )
                        if matches >= 5:
                            effective_start = anchor
                            effective_end = anchor + timedelta(days=6)
                            effective_range_text = (
                                f"{effective_start.strftime('%d.%m.%Y')} – "
                                f"{effective_end.strftime('%d.%m.%Y')}"
                            )
                            base_week_id = (
                                f"{effective_start.strftime('%d.%m.%Y')}-"
                                f"{effective_end.strftime('%d.%m.%Y')}"
                            )

                # В PDF могут быть несколько редакций одной недели (одинаковый
                # диапазон дат, но разные даты утверждения). Включаем дату
                # утверждения в идентификатор, чтобы новая редакция не
                # перезаписывала старую при сохранении снимков в state.json.
                week_id = (
                    f"{base_week_id}|{approval_date}"
                    if approval_date
                    else f"{base_week_id}|page_{page_idx + 1}"
                )

                # Render page image hash for visual change fallback
                pix = fitz_page.get_pixmap(dpi=150)
                image_hash = hashlib.sha256(pix.tobytes("png")).hexdigest()
                content_hash = _compute_content_hash(days)

                weeks.append(
                    WeekSchedule(
                        page_index=page_idx,
                        week_id=week_id,
                        start_date=effective_start,
                        end_date=effective_end,
                        header_range_text=effective_range_text,
                        approval_date=approval_date,
                        days=days,
                        content_hash=content_hash,
                        image_hash=image_hash,
                    )
                )
    finally:
        doc.close()

    return weeks


def render_week_image(pdf_bytes: bytes, page_index: int = 0, dpi: int = 200) -> bytes:
    """Render a single weekly page of the PDF into crisp PNG bytes."""
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    try:
        safe_idx = max(0, min(page_index, len(doc) - 1))
        page = doc[safe_idx]
        pix = page.get_pixmap(dpi=dpi, alpha=False)
        return pix.tobytes("png")
    finally:
        doc.close()


def find_week_for_date(
    weeks: list[WeekSchedule],
    target_date: date,
) -> Optional[WeekSchedule]:
    """Find the week matching target_date, or the closest upcoming/latest week."""
    if not weeks:
        return None

    for w in weeks:
        if w.start_date and w.end_date and w.start_date <= target_date <= w.end_date:
            return w

    upcoming = [w for w in weeks if w.start_date and w.start_date > target_date]
    if upcoming:
        return min(upcoming, key=lambda w: w.start_date)  # type: ignore[arg-type]

    dated = [w for w in weeks if w.start_date is not None]
    if dated:
        return max(dated, key=lambda w: w.start_date)  # type: ignore[arg-type]

    return weeks[0]


def find_day_in_week(
    week: WeekSchedule,
    target_date: date,
) -> Optional[DaySchedule]:
    """Match a day within a week by exact date first, then by weekday index."""
    for d in week.days:
        if d.parsed_date == target_date:
            return d
    target_wd = target_date.weekday()
    for d in week.days:
        if d.weekday_index == target_wd:
            return d
    return None


def format_day_lessons(day: DaySchedule) -> str:
    if not day.lessons:
        return "  • ☕ Пар нет"
    return "\n".join(_format_lesson_line(lesson) for lesson in day.lessons)


def format_daily_briefing(
    weeks: list[WeekSchedule],
    target_date: date,
    heading: str = "Сегодня",
    include_rest_of_week: bool = True,
) -> str:
    """Build the daily text schedule message for target_date and remaining week."""
    week = find_week_for_date(weeks, target_date)
    if week is None:
        return "⚠️ Не удалось найти расписание в PDF."

    date_fmt = target_date.strftime("%d.%m.%Y")
    weekday_name = WEEKDAYS[target_date.weekday()]
    lines: list[str] = [
        f"📅 {heading}: {weekday_name}, {date_fmt}",
        f"🗓 Неделя: {week.header_range_text}",
        "",
    ]

    in_week_range = (
        week.start_date is not None
        and week.end_date is not None
        and week.start_date <= target_date <= week.end_date
    )

    if in_week_range:
        day = find_day_in_week(week, target_date)
        if day:
            lines.append("📌 Пары на день:")
            lines.append(format_day_lessons(day))
        else:
            lines.append("📌 Пары на день:\n  • ☕ Данных на этот день нет")
    else:
        lines.append(
            f"ℹ️ На {date_fmt} ещё нет расписания. "
            f"Последняя доступная неделя: {week.header_range_text}."
        )

    if include_rest_of_week and week.days:
        if in_week_range:
            remaining_days = [
                d for d in week.days if d.weekday_index > target_date.weekday()
            ]
            section_title = "📋 Что дальше на этой неделе:"
        else:
            # Не показываем расписание прошедшей/будущей недели,
            # если целевая дата не попадает в неё — это вводит в заблуждение.
            remaining_days = []
            section_title = ""

        if remaining_days:
            lines.append("")
            lines.append(section_title)
            for d in remaining_days:
                d_label = f"{d.weekday_name} {d.date_str}".strip()
                if not d.lessons:
                    lines.append(f"• {d_label}: пар нет")
                elif all(l.is_self_study for l in d.lessons):
                    lines.append(f"• {d_label}: день самоподготовки")
                else:
                    summary_items = []
                    for l in d.lessons:
                        if l.is_self_study:
                            continue
                        ov_time, clean_disc = _extract_override_time(l.discipline)
                        t_label = ov_time or _format_time_slot(l.time_slot).split("–")[0]
                        room_part = f" ({l.room})" if l.room else ""
                        summary_items.append(f"{t_label} {clean_disc}{room_part}")
                    lines.append(f"• {d_label}: " + "; ".join(summary_items))

    return "\n".join(lines)


def format_full_week_text(week: WeekSchedule) -> str:
    lines = [f"🗓 Расписание на неделю: {week.header_range_text}", ""]
    for day in week.days:
        d_label = f"{day.weekday_name} {day.date_str}".strip()
        lines.append(f"📌 {d_label}")
        lines.append(format_day_lessons(day))
        lines.append("")
    return "\n".join(lines).strip()


def describe_week_changes(old_snapshot: dict, new_week: WeekSchedule) -> str:
    """Return a concise human-readable summary of changed days between snapshots."""
    old_days = {
        d["weekday_name"]: d.get("lessons", [])
        for d in old_snapshot.get("days", [])
    }
    changed_days: list[str] = []

    for day in new_week.days:
        new_lessons_raw = [asdict(l) for l in day.lessons]
        old_lessons_raw = old_days.get(day.weekday_name, [])
        if new_lessons_raw != old_lessons_raw:
            d_label = f"{day.weekday_name} {day.date_str}".strip()
            changed_days.append(f"• {d_label}")

    if not changed_days:
        return "Обновился документ расписания (проверьте картинку недели)."

    return "Изменения затронули дни:\n" + "\n".join(changed_days)
