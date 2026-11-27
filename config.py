from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
_default_env = os.getenv("ENV_FILE", str(BASE_DIR / ".env"))
load_dotenv(_default_env, override=True)


def _parse_admin_tokens(raw: str) -> tuple[set[int], set[str]]:
    ids: set[int] = set()
    usernames: set[str] = set()
    for part in (raw or "").split(","):
        clean = part.strip()
        if not clean:
            continue
        if clean.isdigit():
            ids.add(int(clean))
        else:
            uname = clean.lstrip("@").strip().lower()
            if uname:
                usernames.add(uname)
    return ids, usernames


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
    admin_usernames: set[str] = field(default_factory=set)

    def is_admin_user(self, user_id: Optional[int], username: Optional[str] = None) -> bool:
        if user_id is not None and int(user_id) in self.admin_tg_ids:
            return True
        if username:
            clean_u = username.lstrip("@").strip().lower()
            if clean_u and clean_u in self.admin_usernames:
                if user_id is not None:
                    self.admin_tg_ids.add(int(user_id))
                return True
        return False


def load_settings(env_file: Optional[str] = None) -> Settings:
    if env_file:
        load_dotenv(env_file, override=True)
    raw_admins = os.getenv("ADMIN_TG_IDS", "")
    extra_unames = os.getenv("ADMIN_USERNAMES", "")
    if extra_unames:
        raw_admins = f"{raw_admins},{extra_unames}"
    ids, unames = _parse_admin_tokens(raw_admins)
    return Settings(
        bot_token=os.getenv("BOT_TOKEN", "").strip(),
        bot_username=os.getenv("BOT_USERNAME", "").strip().lstrip("@"),
        admin_tg_ids=ids,
        admin_usernames=unames,
        host=os.getenv("HOST", "0.0.0.0").strip(),
        port=int(os.getenv("PORT", "8000")),
        db_path=str(Path(os.getenv("DB_PATH", str(BASE_DIR / "focus_syndicate.db"))).expanduser()),
        initial_balance=int(os.getenv("INITIAL_BALANCE", "1000000")),
    )
