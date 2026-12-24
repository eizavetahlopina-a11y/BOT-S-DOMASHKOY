from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional


class BotStorage:
    def __init__(self, data_dir: str | Path = "data") -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.data_dir / "state.json"
        self.pdf_path = self.data_dir / "latest_schedule.pdf"
        self.state: dict[str, Any] = self._load()

    def _default_state(self) -> dict[str, Any]:
        return {
            "subscribers": [],
            "pdf_hash": None,
            "weeks": {},
            "last_check_iso": None,
            "update_offset": None,
            "last_briefing_date": None,
        }

    def _load(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return self._default_state()
        try:
            with self.state_path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            base = self._default_state()
            base.update(data)
            return base
        except Exception:
            return self._default_state()

    def save(self) -> None:
        tmp_path = self.state_path.with_suffix(".json.tmp")
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self.state_path)

    def add_subscriber(self, chat_id: int) -> bool:
        subs = self.state.setdefault("subscribers", [])
        if chat_id not in subs:
            subs.append(chat_id)
            self.save()
            return True
        return False

    def remove_subscriber(self, chat_id: int) -> bool:
        subs = self.state.setdefault("subscribers", [])
        if chat_id in subs:
            subs.remove(chat_id)
            self.save()
            return True
        return False

    def get_subscribers(self) -> list[int]:
        return list(self.state.get("subscribers", []))

    def save_pdf_bytes(self, pdf_bytes: bytes) -> None:
        tmp_path = self.pdf_path.with_suffix(".pdf.tmp")
        tmp_path.write_bytes(pdf_bytes)
        os.replace(tmp_path, self.pdf_path)

    def load_cached_pdf_bytes(self) -> Optional[bytes]:
        if self.pdf_path.exists():
            return self.pdf_path.read_bytes()
        return None
