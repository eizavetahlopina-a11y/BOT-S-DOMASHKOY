from __future__ import annotations

import logging
import re
import time
import urllib.parse
from pathlib import Path
from typing import Optional

import requests

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}

DEFAULT_WEBLINK_CACHE = (
    Path(__file__).resolve().parent.parent / "data" / "weblink_base.txt"
)
MAX_CACHED_BASES = 6


class CloudMailDownloadError(RuntimeError):
    """Raised when the PDF file cannot be downloaded from Mail.ru Cloud."""


class CloudMailRateLimitError(CloudMailDownloadError):
    """Raised when Mail.ru Cloud responds with HTTP 429 / 'Ошибка 429' page."""


def _extract_weblink_from_url(public_url: str) -> Optional[str]:
    marker = "/public/"
    if marker not in public_url:
        return None
    raw_path = public_url.split(marker, 1)[1].split("?", 1)[0].strip("/")
    return urllib.parse.unquote(raw_path)


def _load_cached_base_urls(cache_path: Path) -> list[str]:
    """Read several previously observed weblink_get bases (newest first)."""
    try:
        lines = [
            line.strip()
            for line in cache_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except OSError:
        return []
    # Отбрасываем старые записи, в которых вместе с базой сохранился путь файла.
    return [
        line for line in lines
        if "/g/no" in line and not re.search(r"/40\.03\.01", line)
    ]


def _save_cached_base_url(cache_path: Path, base_url: str) -> None:
    """Keep up to MAX_CACHED_BASES fresh direct bases for 429 fallback."""
    base_url = base_url.strip()
    if not base_url:
        return
    try:
        existing = _load_cached_base_urls(cache_path)
        updated = [base_url] + [b for b in existing if b != base_url]
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            "\n".join(updated[:MAX_CACHED_BASES]), encoding="utf-8"
        )
    except OSError as exc:
        logger.warning("Не удалось сохранить кэш прямой ссылки: %s", exc)


def _extract_weblink_get_base(html: str) -> Optional[str]:
    """Return the pure file-server base from 'weblink_get' config."""
    match = re.search(
        r'"weblink_get"\s*:\s*\{[^}]*"url"\s*:\s*"([^"]+)"',
        html,
    )
    if not match:
        return None
    return match.group(1).replace("\\/", "/").rstrip("/")


def _extract_download_url(html: str, public_url: str) -> str:
    base_url = _extract_weblink_get_base(html)
    if not base_url:
        raise CloudMailDownloadError(
            "Не удалось найти ссылку weblink_get на странице Облака Mail.ru."
        )

    weblink_match = re.search(r'"weblink"\s*:\s*"([^"]+)"', html)
    if weblink_match:
        weblink = weblink_match.group(1).replace("\\/", "/").lstrip("/")
    else:
        weblink = _extract_weblink_from_url(public_url) or ""

    if not weblink:
        raise CloudMailDownloadError(
            "Не удалось определить weblink файла на странице Облака Mail.ru."
        )

    encoded_weblink = urllib.parse.quote(weblink, safe="/")
    return f"{base_url}/{encoded_weblink}"


def _download_from_base(
    session: requests.Session,
    base_url: str,
    weblink: str,
    timeout: int,
) -> Optional[bytes]:
    """Скачать PDF напрямую по сохранённому base_url (обходит 429 на странице)."""
    encoded_weblink = urllib.parse.quote(weblink, safe="/")
    dl_url = f"{base_url.rstrip('/')}/{encoded_weblink}"
    try:
        resp = session.get(dl_url, timeout=timeout)
        resp.raise_for_status()
        if resp.content.startswith(b"%PDF"):
            return resp.content
        logger.warning(
            "Прямая ссылка вернула не PDF (размер %d байт).", len(resp.content)
        )
    except requests.RequestException as exc:
        logger.warning("Скачивание по прямой ссылке не удалось: %s", exc)
    return None


def download_schedule_pdf(
    url: str,
    timeout: int = 30,
    retries: int = 3,
    cache_path: Optional[Path] = None,
) -> bytes:
    """Download the schedule PDF from a Mail.ru Cloud public link (or direct PDF URL)."""
    cache_path = cache_path or DEFAULT_WEBLINK_CACHE
    last_error: Optional[Exception] = None

    for attempt in range(1, retries + 1):
        try:
            with requests.Session() as session:
                session.headers.update(DEFAULT_HEADERS)

                if "cloud.mail.ru/public/" in url:
                    weblink = _extract_weblink_from_url(url) or ""
                    cached_bases = _load_cached_base_urls(cache_path)

                    page_resp = session.get(url, timeout=timeout)
                    page_resp.raise_for_status()

                    if "Ошибка 429" in page_resp.text or page_resp.status_code == 429:
                        # Страница Облака ограничила запросы, но прямой файловый
                        # сервер обычно остаётся доступным — пробуем кэш баз.
                        for base in cached_bases:
                            content = _download_from_base(
                                session, base, weblink, timeout
                            )
                            if content:
                                logger.info(
                                    "PDF скачан по кэшированной прямой ссылке "
                                    "при ограничении 429 (%d байт).",
                                    len(content),
                                )
                                return content
                        raise CloudMailRateLimitError(
                            "Облако Mail.ru ограничило запросы (429 Too Many Requests)."
                        )

                    if page_resp.content.startswith(b"%PDF"):
                        return page_resp.content

                    dl_url = _extract_download_url(page_resp.text, url)
                    # Кэшируем чистый base из weblink_get (без пути файла),
                    # чтобы он оставался рабочим при будущих ответах 429.
                    fresh_base = _extract_weblink_get_base(page_resp.text)
                    if fresh_base:
                        _save_cached_base_url(cache_path, fresh_base)

                    pdf_resp = session.get(dl_url, timeout=timeout)
                    pdf_resp.raise_for_status()
                    content = pdf_resp.content
                else:
                    resp = session.get(url, timeout=timeout)
                    resp.raise_for_status()
                    content = resp.content

                if not content.startswith(b"%PDF"):
                    raise CloudMailDownloadError(
                        f"Скачанный файл не является PDF (размер {len(content)} байт)."
                    )

                logger.info("PDF успешно скачан (%d байт).", len(content))
                return content

        except Exception as exc:
            last_error = exc
            logger.warning(
                "Попытка %d/%d скачивания PDF не удалась: %s",
                attempt,
                retries,
                exc,
            )
            if attempt < retries:
                # При ограничении частоты запросов Mail.ru нужно выждать
                # заметно дольше, чем при обычной сетевой ошибке.
                time.sleep(
                    15 * attempt
                    if isinstance(exc, CloudMailRateLimitError)
                    else 2 * attempt
                )

    if isinstance(last_error, CloudMailRateLimitError):
        raise CloudMailRateLimitError(
            f"Облако Mail.ru ограничило запросы после {retries} попыток. "
            "Подождите несколько минут и попробуйте снова."
        ) from last_error

    raise CloudMailDownloadError(
        f"Не удалось скачать PDF после {retries} попыток: {last_error}"
    ) from last_error
