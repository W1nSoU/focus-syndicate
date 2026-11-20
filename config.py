from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _parse_admin_ids(raw: str) -> set[int]:
    ids: set[int] = set()
    for part in (raw or "").split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids


def is_test_tg_id(tg_id: object) -> bool:
    """Returns True ONLY for dummy test fixture accounts (range 900_000_000 .. 900_999_999).
    Real Telegram accounts often have IDs > 1,000,000,000 and must NOT be filtered out."""
    try:
        val = int(tg_id)
        return 900_000_000 <= val <= 900_999_999
    except Exception:
        return False


@dataclass(frozen=True)
class Settings:
    bot_token: str
    bot_username: str
    admin_tg_ids: set[int]
    host: str
    port: int
    db_path: str
    initial_balance: int


def load_settings() -> Settings:
    return Settings(
        bot_token=os.getenv("BOT_TOKEN", "").strip(),
        bot_username=os.getenv("BOT_USERNAME", "").strip().lstrip("@"),
        admin_tg_ids=_parse_admin_ids(os.getenv("ADMIN_TG_IDS", "")),
        host=os.getenv("HOST", "0.0.0.0").strip(),
        port=int(os.getenv("PORT", "8000")),
        db_path=str(Path(os.getenv("DB_PATH", str(BASE_DIR / "focus_syndicate.db"))).expanduser()),
        initial_balance=int(os.getenv("INITIAL_BALANCE", "1000000")),
    )
