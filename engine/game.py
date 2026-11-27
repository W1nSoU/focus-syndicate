from __future__ import annotations

import json
import random
import secrets
import time
from typing import TYPE_CHECKING, Any, Literal, Optional

from db.sqlite import DEFAULT_CASE_TEXT, Database, fetchall_dicts, fetchone_dict
from engine.market import deduct_from_syndicate, distribute_to_syndicate

if TYPE_CHECKING:
    from engine.market import MarketEngine

SYNERGY_RESOURCES = [
    "📦 Склад",
    "📣 Трафік",
    "💻 IT-платформа",
    "📞 Відділ Продажів",
    "🔋 Безперебійники",
    "🏭 Виробництво",
    "💰 Фінанси",
    "🚚 Логістика",
]

SYNERGY_BONUS = 1_000_000
SYNERGY_PENALTY = 200_000
DUEL_DEPOSIT = 1_000_000
DUEL_SYSTEM_BONUS = 1_000_000
HEADHUNT_FEE = 1_500_000
HEADHUNT_DONOR_SHARE = 0.30

VALID_ROLES = ("CEO", "DIPLOMAT", "DIPLOMAT_ASSISTANT", "ANALYST", "ACCOUNTANT", "MEMBER")
UNIQUE_ROLES = ("CEO", "DIPLOMAT", "DIPLOMAT_ASSISTANT", "ANALYST", "ACCOUNTANT")
DUEL_PREDICTIONS = ("BOTH_SPLIT", "A_STEALS", "B_STEALS", "BOTH_STEAL")
TEST_SPEAKER_TG_ID = 900_000_001
TEST_SYNDICATE_CODE = "0000"

STAGE_INFO: dict[int, tuple[str, str]] = {
    0: (
        "Етап 0: Welcome & Реєстрація",
        "Збір гостей за QR-кодом, отримання стартового капіталу, формування Синдикатів (команд) та розподіл ролей (СЕО, Дипломат, Помічник дипломата, Аналітик, Бухгалтер).",
    ),
    1: (
        "Етап 1: Shark Tank (Лонг чи Шорт)",
        "Презентація бізнес-кейсів Дипломатами команд (таймер 2 хв). Застава перед виступом, живий графік та 2% роялті команді спікера з кожної позиції.",
    ),
    2: (
        "Етап 2: Бізнес-Тіндер (Синергія)",
        "Ринкова криза! Кожна команда отримує випадковий ресурс. Сканування QR-коду та взаємне підтвердження обох СЕО дає +1,000,000 FD. Без пари — штраф 200,000 FD.",
    ),
    3: (
        "Етап 3: Гра в Довіру (Split or Steal)",
        "Супер-контракт на 3,000,000 FD (по 1 млн застави з кожної команди + 1 млн бонус). СЕО таємно обирають «Поділити» або «Забрати все», зала торгує на графіку.",
    ),
    4: (
        "Етап 4: Headhunting & Ва-банк",
        "Купівля гравців між столами (30% отримує команда-донор, 70% згорає). Фінальний бліц СЕО по 1 хв з торгами та визначенням найкращого спітчу.",
    ),
    5: (
        "Фінал: Підсумки & Лідерборд",
        "Фінальний підрахунок капіталів усіх Синдикатів, оголошення переможця вечора та номінації «Найкращі за думкою глядачів».",
    ),
}

ROLE_LABELS_UA: dict[str, str] = {
    "CEO": "👑 СЕО",
    "DIPLOMAT": "🕊 Дипломат",
    "DIPLOMAT_ASSISTANT": "🤝 Помічник дипломата",
    "ANALYST": "📊 Аналітик",
    "ACCOUNTANT": "🧮 Бухгалтер",
    "MEMBER": "👤 Учасник",
}

ROLE_ORDER_SQL = (
    "CASE role "
    "WHEN 'CEO' THEN 0 "
    "WHEN 'DIPLOMAT' THEN 1 "
    "WHEN 'DIPLOMAT_ASSISTANT' THEN 2 "
    "WHEN 'ANALYST' THEN 3 "
    "WHEN 'ACCOUNTANT' THEN 4 "
    "ELSE 5 END"
)


class GameEngine:
    """Orchestrates Focus Syndicate players, syndicates, stages 0-5, and game mechanics."""

    def __init__(self, db: Database, initial_balance: int = 1_000_000) -> None:
        self.db = db
        self.initial_balance = initial_balance

    async def get_state(self) -> dict[str, Any]:
        async with self.db.connect() as db:
            gs = await fetchone_dict(db, "SELECT * FROM game_state WHERE id = 1")
            if not gs:
                return {
                    "is_active": 0,
                    "stage": 0,
                    "phase": "OFFLINE",
                    "active_pitch_id": None,
                    "active_duel_id": None,
                    "crisis_text": "",
                    "crisis_confirmed": 0,
                    "case_text": DEFAULT_CASE_TEXT,
                    "pitch_deposit": 500_000,
                    "initial_balance": self.initial_balance,
                    "synergy_resources_json": "",
                    "synergy_penalties_applied": 0,
                    "board_mode": "OFFLINE",
                    "board_theme": "DARK",
                }
            return gs

    async def toggle_board_theme(self) -> str:
        now = time.time()
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT board_theme FROM game_state WHERE id = 1")
            cur_theme = str((gs or {}).get("board_theme") or "DARK").upper()
            nxt = "LIGHT" if cur_theme == "DARK" else "DARK"
            await db.execute("UPDATE game_state SET board_theme = ?, updated_at = ? WHERE id = 1", (nxt, now))
            return nxt

    async def _effective_initial_balance(self, db: Any) -> int:
        gs = await fetchone_dict(db, "SELECT initial_balance FROM game_state WHERE id = 1")
        if gs and gs.get("initial_balance"):
            return int(gs["initial_balance"])
        return self.initial_balance

    # --- Settings: Start / Stop / Initial Balance / Case / Deposit ---
    async def start_game(self) -> dict[str, Any]:
        now = time.time()
        async with self.db.tx() as db:
            await db.execute(
                """
                UPDATE game_state
                SET is_active = 1, stage = 0, phase = 'LOBBY', board_mode = 'QR', updated_at = ?
                WHERE id = 1
                """,
                (now,),
            )
            return await fetchone_dict(db, "SELECT * FROM game_state WHERE id = 1")  # type: ignore[return-value]

    async def stop_game(self) -> dict[str, Any]:
        await self.db.reset_all(initial_balance=self.initial_balance)
        return await self.get_state()

    async def set_initial_balance(self, amount: int) -> dict[str, Any]:
        if amount <= 0:
            raise ValueError("Стартова сума має бути > 0")
        now = time.time()
        self.initial_balance = int(amount)
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT stage FROM game_state WHERE id = 1")
            await db.execute(
                "UPDATE game_state SET initial_balance = ?, updated_at = ? WHERE id = 1",
                (int(amount), now),
            )
            if gs and int(gs.get("stage", 0)) == 0:
                await db.execute("UPDATE players SET wallet = ?", (int(amount),))
            return await fetchone_dict(db, "SELECT * FROM game_state WHERE id = 1")  # type: ignore[return-value]

    async def set_case_text(self, text: str) -> dict[str, Any]:
        clean = (text or "").strip()
        if len(clean) < 3:
            raise ValueError("Текст кейсу занадто короткий")
        now = time.time()
        async with self.db.tx() as db:
            await db.execute(
                "UPDATE game_state SET case_text = ?, updated_at = ? WHERE id = 1",
                (clean, now),
            )
            return await fetchone_dict(db, "SELECT * FROM game_state WHERE id = 1")  # type: ignore[return-value]

    async def set_pitch_deposit(self, amount: int) -> dict[str, Any]:
        if amount < 0:
            raise ValueError("Сума застави не може бути від'ємною")
        now = time.time()
        async with self.db.tx() as db:
            await db.execute(
                "UPDATE game_state SET pitch_deposit = ?, updated_at = ? WHERE id = 1",
                (int(amount), now),
            )
            return await fetchone_dict(db, "SELECT * FROM game_state WHERE id = 1")  # type: ignore[return-value]

    async def set_phase(self, phase: str, board_mode: Optional[str] = None) -> dict[str, Any]:
        now = time.time()
        async with self.db.tx() as db:
            if board_mode is not None:
                await db.execute(
                    "UPDATE game_state SET phase = ?, board_mode = ?, updated_at = ? WHERE id = 1",
                    (phase, board_mode, now),
                )
            else:
                await db.execute(
                    "UPDATE game_state SET phase = ?, updated_at = ? WHERE id = 1",
                    (phase, now),
                )
            return await fetchone_dict(db, "SELECT * FROM game_state WHERE id = 1")  # type: ignore[return-value]

    async def set_stage(self, stage: int) -> dict[str, Any]:
        """Switches between Stages 0-5 with automatic side-effects (resource assignment, synergy penalties)."""
        if stage not in STAGE_INFO:
            raise ValueError("Невірний номер етапу")
        now = time.time()
        penalized: list[str] = []
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT * FROM game_state WHERE id = 1")

            # Leaving Stage 2 (to Stage 3 or higher) -> apply -200k penalty once to teams without synergy
            if stage >= 3 and gs and not int(gs.get("synergy_penalties_applied") or 0) and int(gs.get("stage", 0)) == 2:
                penalized = await self._apply_synergy_penalties_in_tx(db)
                await db.execute("UPDATE game_state SET synergy_penalties_applied = 1 WHERE id = 1")

            phase_map = {
                0: ("LOBBY", "QR"),
                1: ("STAGE_1", "LEADERBOARD"),
                2: ("SYNERGY", "SYNERGY"),
                3: ("STAGE_3", "DUEL"),
                4: ("STAGE_4", "LEADERBOARD"),
                5: ("FINALE", "LEADERBOARD"),
            }
            phase, board_mode = phase_map[stage]

            if stage == 2:
                resources = self._parse_resources((gs or {}).get("synergy_resources_json", ""))
                syns = await fetchall_dicts(db, "SELECT id, resource_name FROM syndicates ORDER BY id ASC")
                shuffled = list(resources)
                random.shuffle(shuffled)
                for idx, s in enumerate(syns):
                    if not s.get("resource_name"):
                        res = shuffled[idx % len(shuffled)]
                        await db.execute("UPDATE syndicates SET resource_name = ? WHERE id = ?", (res, s["id"]))
                if not ((gs or {}).get("crisis_text") or "").strip():
                    await db.execute(
                        "UPDATE game_state SET crisis_text = ?, crisis_confirmed = 1 WHERE id = 1",
                        ("⚡ Блекаут + колапс логістики! Виживуть тільки альянси.",),
                    )

            await db.execute(
                """
                UPDATE game_state
                SET is_active = 1, stage = ?, phase = ?, board_mode = ?, updated_at = ?
                WHERE id = 1
                """,
                (stage, phase, board_mode, now),
            )
            state = await fetchone_dict(db, "SELECT * FROM game_state WHERE id = 1")
            if state:
                state["penalized"] = penalized
            return state  # type: ignore[return-value]

    async def _apply_synergy_penalties_in_tx(self, db: Any) -> list[str]:
        penalized: list[str] = []
        syns = await fetchall_dicts(db, "SELECT id, name FROM syndicates ORDER BY id ASC")
        alliances = await fetchall_dicts(db, "SELECT syndicate_a, syndicate_b FROM synergy_alliances")
        connected: set[int] = set()
        for al in alliances:
            connected.add(int(al["syndicate_a"]))
            connected.add(int(al["syndicate_b"]))
        for s in syns:
            if int(s["id"]) not in connected:
                await deduct_from_syndicate(db, int(s["id"]), SYNERGY_PENALTY, "synergy_inactivity_penalty", strict=False)
                penalized.append(s["name"])
        return penalized

    # --- Players & Syndicates ---
    async def ensure_player(self, tg_id: int, full_name: str, username: str = "") -> tuple[dict[str, Any], bool]:
        now = time.time()
        clean_name = (full_name or username or f"Гравець {tg_id}").strip()[:48]
        async with self.db.tx() as db:
            existing = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (tg_id,))
            if existing:
                updates = []
                params: list[Any] = []
                if existing["username"] != (username or ""):
                    updates.append("username = ?")
                    params.append(username or "")
                    existing["username"] = username or ""
                if clean_name and existing["full_name"] != clean_name and not existing.get("is_test"):
                    updates.append("full_name = ?")
                    params.append(clean_name)
                    existing["full_name"] = clean_name
                if updates:
                    params.append(tg_id)
                    await db.execute(f"UPDATE players SET {', '.join(updates)} WHERE tg_id = ?", tuple(params))
                return existing, False

            init_bal = await self._effective_initial_balance(db)
            await db.execute(
                """
                INSERT INTO players (tg_id, username, full_name, wallet, role, created_at)
                VALUES (?, ?, ?, ?, 'MEMBER', ?)
                """,
                (tg_id, username or "", clean_name, init_bal, now),
            )
            await db.execute(
                "INSERT INTO ledger (tg_id, syndicate_id, amount, reason, ref_id, created_at) VALUES (?, NULL, ?, 'initial_capital', '', ?)",
                (tg_id, init_bal, now),
            )
            player = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (tg_id,))
            return player, True  # type: ignore[return-value]

    async def get_player(self, tg_id: int) -> Optional[dict[str, Any]]:
        async with self.db.connect() as db:
            return await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (tg_id,))

    async def get_all_players(
        self,
        include_test: bool = True,
        exclude_tg_ids: Optional[set[int]] = None,
    ) -> list[dict[str, Any]]:
        async with self.db.connect() as db:
            where = "" if include_test else "WHERE p.is_test = 0"
            rows = await fetchall_dicts(
                db,
                f"""
                SELECT p.*, s.name AS syndicate_name
                FROM players p
                LEFT JOIN syndicates s ON s.id = p.syndicate_id
                {where}
                ORDER BY p.wallet DESC, p.created_at ASC
                """,
            )
            if exclude_tg_ids:
                rows = [r for r in rows if int(r["tg_id"]) not in exclude_tg_ids]
            return rows

    async def get_players_paginated(
        self,
        page: int = 0,
        per_page: int = 10,
        exclude_tg_ids: Optional[set[int]] = None,
    ) -> tuple[list[dict[str, Any]], int, int]:
        players = await self.get_all_players(exclude_tg_ids=exclude_tg_ids)
        total = len(players)
        total_pages = max(1, (total + per_page - 1) // per_page)
        safe_page = max(0, min(page, total_pages - 1))
        start = safe_page * per_page
        return players[start : start + per_page], safe_page, total_pages

    async def set_player_widget_msg(
        self, tg_id: int, chat_id: int, message_id: int, kind: str
    ) -> None:
        async with self.db.tx() as db:
            await db.execute(
                "UPDATE players SET widget_chat_id = ?, widget_message_id = ?, widget_kind = ? WHERE tg_id = ?",
                (chat_id, message_id, kind, tg_id),
            )

    async def set_player_trade_msg(self, tg_id: int, message_id: Optional[int]) -> None:
        async with self.db.tx() as db:
            await db.execute("UPDATE players SET trade_message_id = ? WHERE tg_id = ?", (message_id, tg_id))

    async def set_legacy_mode(self, tg_id: int, enabled: bool) -> None:
        async with self.db.tx() as db:
            await db.execute("UPDATE players SET legacy_mode = ? WHERE tg_id = ?", (1 if enabled else 0, tg_id))

    async def _unique_code_4(self, db: Any) -> str:
        for _ in range(50):
            code = f"{secrets.randbelow(9000) + 1000}"
            if not await fetchone_dict(db, "SELECT 1 FROM syndicates WHERE code_4 = ?", (code,)):
                return code
        raise RuntimeError("Не вдалося згенерувати унікальний код столу")

    async def create_syndicate(self, creator_tg_id: int, name: str, enforce_lobby: bool = True) -> dict[str, Any]:
        clean = " ".join((name or "").split()).strip()[:36]
        if len(clean) < 2:
            raise ValueError("Назва синдикату має містити щонайменше 2 символи")

        now = time.time()
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT phase, stage FROM game_state WHERE id = 1")
            if enforce_lobby and gs and (gs["phase"] == "PRE_MARKET_LOCK" or int(gs.get("stage") or 0) > 0):
                raise ValueError("Створення команд відкрите лише на Етапі 0")

            player = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (creator_tg_id,))
            if not player:
                raise ValueError("Спочатку запустіть бота через /start")
            if player["syndicate_id"] is not None:
                raise ValueError("Ви вже перебуваєте в Синдикаті")

            dup = await fetchone_dict(db, "SELECT id FROM syndicates WHERE lower(name) = lower(?)", (clean,))
            if dup:
                raise ValueError("Синдикат з такою назвою вже існує")

            code_4 = await self._unique_code_4(db)
            syn_token = secrets.token_hex(4)
            cur = await db.execute(
                """
                INSERT INTO syndicates (name, code_4, leader_tg_id, synergy_token, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (clean, code_4, creator_tg_id, syn_token, now),
            )
            syn_id = cur.lastrowid
            await db.execute(
                "UPDATE players SET syndicate_id = ?, role = 'CEO' WHERE tg_id = ?",
                (syn_id, creator_tg_id),
            )
            return await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (syn_id,))  # type: ignore[return-value]

    async def join_syndicate_by_code(self, tg_id: int, code_4: str, enforce_lobby: bool = True) -> dict[str, Any]:
        code = (code_4 or "").strip()
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT phase FROM game_state WHERE id = 1")
            if enforce_lobby and gs and gs["phase"] == "PRE_MARKET_LOCK":
                raise ValueError("Зміни команд заблоковані перед стартом торгів")

            player = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (tg_id,))
            if not player:
                raise ValueError("Гравця не знайдено")
            syn = await fetchone_dict(db, "SELECT * FROM syndicates WHERE code_4 = ?", (code,))
            if not syn:
                raise ValueError("Синдикат з таким кодом не знайдено")
            if player["syndicate_id"] == syn["id"]:
                return syn
            if player["syndicate_id"] is not None:
                raise ValueError("Ви вже в іншому Синдикаті")

            await db.execute(
                "UPDATE players SET syndicate_id = ?, role = 'MEMBER' WHERE tg_id = ?",
                (syn["id"], tg_id),
            )
            return syn

    async def assign_role(self, actor_tg_id: int, target_tg_id: int, role: str, admin_override: bool = False) -> dict[str, Any]:
        if role not in VALID_ROLES:
            raise ValueError("Невідома роль")
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT phase FROM game_state WHERE id = 1")
            if not admin_override and gs and gs["phase"] == "PRE_MARKET_LOCK":
                raise ValueError("Дії заблоковано перед стартом торгів")

            actor = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (actor_tg_id,))
            target = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (target_tg_id,))
            if not target or not target["syndicate_id"]:
                raise ValueError("Учасник не в Синдикаті")

            syn = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (target["syndicate_id"],))
            if not syn:
                raise ValueError("Синдикат не знайдено")

            if not admin_override:
                if not actor or actor["syndicate_id"] != syn["id"]:
                    raise ValueError("Можна призначати ролі лише у своєму Синдикаті")
                if actor_tg_id != syn["leader_tg_id"] and actor["role"] != "CEO":
                    raise ValueError("Лише СЕО може призначати ролі")

            if role in UNIQUE_ROLES:
                await db.execute(
                    "UPDATE players SET role = 'MEMBER' WHERE syndicate_id = ? AND role = ? AND tg_id != ?",
                    (syn["id"], role, target_tg_id),
                )
            await db.execute("UPDATE players SET role = ? WHERE tg_id = ?", (role, target_tg_id))
            if role == "CEO":
                await db.execute("UPDATE syndicates SET leader_tg_id = ? WHERE id = ?", (target_tg_id, syn["id"]))
            return await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (target_tg_id,))  # type: ignore[return-value]

    async def get_syndicate_details(self, syndicate_id: int) -> Optional[dict[str, Any]]:
        async with self.db.connect() as db:
            syn = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (syndicate_id,))
            if not syn:
                return None
            members = await fetchall_dicts(
                db,
                f"SELECT tg_id, full_name, username, wallet, role, is_test FROM players WHERE syndicate_id = ? ORDER BY {ROLE_ORDER_SQL}, wallet DESC",
                (syndicate_id,),
            )
            syn["members"] = members
            syn["total_capital"] = sum(int(m["wallet"]) for m in members)
            return syn

    async def adjust_syndicate_balance(
        self,
        syndicate_id: int,
        delta: int,
        reason: str = "",
    ) -> dict[str, Any]:
        """Adds (delta > 0) or deducts (delta < 0) FD across a syndicate's members proportionally/equally."""
        if delta == 0:
            raise ValueError("Сума зміни балансу не може дорівнювати 0")
        async with self.db.tx() as db:
            syn = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (syndicate_id,))
            if not syn:
                raise ValueError("Команду не знайдено")
            members = await fetchall_dicts(
                db,
                "SELECT tg_id, wallet, role FROM players WHERE syndicate_id = ?",
                (syndicate_id,),
            )
            if not members:
                raise ValueError("У команді немає учасників для зміни балансу")

            old_capital = sum(int(m["wallet"]) for m in members)
            if delta < 0:
                eff_reason = reason or "admin_deduct"
                deducted, _ = await deduct_from_syndicate(
                    db, syndicate_id, abs(int(delta)), eff_reason, strict=False
                )
                applied_delta = -int(deducted)
            else:
                eff_reason = reason or "admin_credit"
                await distribute_to_syndicate(
                    db, syndicate_id, int(delta), eff_reason
                )
                applied_delta = int(delta)

            after_members = await fetchall_dicts(
                db,
                "SELECT wallet FROM players WHERE syndicate_id = ?",
                (syndicate_id,),
            )
            new_capital = sum(int(m["wallet"]) for m in after_members)
            return {
                "syndicate_id": int(syndicate_id),
                "name": syn["name"],
                "member_count": len(members),
                "old_capital": old_capital,
                "new_capital": new_capital,
                "applied_delta": new_capital - old_capital if delta > 0 else applied_delta,
            }

    async def equalize_all_syndicates(
        self,
        mode: Literal["MIN", "MAX", "CUSTOM"] = "MIN",
        target_capital: Optional[int] = None,
    ) -> dict[str, Any]:
        """Equalizes total_capital across all non-empty syndicates to MIN, MAX, or CUSTOM amount."""
        async with self.db.tx() as db:
            syns = await fetchall_dicts(
                db,
                """
                SELECT s.id, s.name,
                       COUNT(p.tg_id) AS member_count,
                       COALESCE(SUM(p.wallet), 0) AS total_capital
                FROM syndicates s
                LEFT JOIN players p ON p.syndicate_id = s.id
                GROUP BY s.id
                HAVING COUNT(p.tg_id) > 0
                ORDER BY s.id ASC
                """,
            )
            if not syns:
                raise ValueError("Немає команд з учасниками для вирівнювання")

            capitals = [int(s["total_capital"]) for s in syns]
            if mode == "MIN":
                target = min(capitals)
            elif mode == "MAX":
                target = max(capitals)
            elif mode == "CUSTOM":
                if target_capital is None or int(target_capital) < 0:
                    raise ValueError("Цільовий капітал має бути >= 0")
                target = int(target_capital)
            else:
                raise ValueError("Невідомий режим вирівнювання")

            adjusted: list[dict[str, Any]] = []
            for s in syns:
                sid = int(s["id"])
                cur_cap = int(s["total_capital"])
                diff = target - cur_cap
                if diff < 0:
                    await deduct_from_syndicate(
                        db, sid, abs(diff), "admin_equalize", strict=False
                    )
                elif diff > 0:
                    await distribute_to_syndicate(
                        db, sid, diff, "admin_equalize"
                    )
                after_row = await fetchone_dict(
                    db,
                    "SELECT COALESCE(SUM(wallet), 0) AS cap FROM players WHERE syndicate_id = ?",
                    (sid,),
                )
                new_cap = int((after_row or {}).get("cap") or 0)
                adjusted.append(
                    {
                        "syndicate_id": sid,
                        "name": s["name"],
                        "member_count": int(s["member_count"]),
                        "old_capital": cur_cap,
                        "new_capital": new_cap,
                        "delta": new_cap - cur_cap,
                    }
                )

            return {
                "mode": mode,
                "target_capital": target,
                "adjusted": adjusted,
                "adjusted_count": sum(1 for a in adjusted if a["delta"] != 0),
            }

    async def get_syndicate_ledger_summary(self, syndicate_id: int, limit: int = 12) -> Optional[dict[str, Any]]:
        """Фінансовий звіт команди для Бухгалтера та СЕО: баланс, підсумки за категоріями та останні транзакції."""
        syn = await self.get_syndicate_details(syndicate_id)
        if not syn:
            return None
        member_ids = [int(m["tg_id"]) for m in syn["members"]]
        async with self.db.connect() as db:
            if member_ids:
                ph = ",".join("?" for _ in member_ids)
                rows = await fetchall_dicts(
                    db,
                    f"""
                    SELECT l.*, p.full_name AS player_name
                    FROM ledger l
                    LEFT JOIN players p ON p.tg_id = l.tg_id
                    WHERE l.syndicate_id = ? OR (l.syndicate_id IS NULL AND l.tg_id IN ({ph}))
                    ORDER BY l.created_at DESC, l.id DESC
                    """,
                    (syndicate_id, *member_ids),
                )
            else:
                rows = await fetchall_dicts(
                    db,
                    """
                    SELECT l.*, p.full_name AS player_name
                    FROM ledger l
                    LEFT JOIN players p ON p.tg_id = l.tg_id
                    WHERE l.syndicate_id = ?
                    ORDER BY l.created_at DESC, l.id DESC
                    """,
                    (syndicate_id,),
                )

        categories: dict[str, int] = {
            "initial": 0,
            "trading": 0,
            "royalty": 0,
            "pitch_bonus": 0,
            "synergy": 0,
            "duel": 0,
            "headhunt": 0,
            "other": 0,
        }
        for r in rows:
            amt = int(r["amount"])
            reason = str(r.get("reason") or "")
            if reason == "initial_capital":
                categories["initial"] += amt
            elif reason in ("open_long", "open_short", "close_position", "pitch_settle", "pitch_short_deposit_pool"):
                categories["trading"] += amt
            elif "royalty" in reason:
                categories["royalty"] += amt
            elif reason in ("pitch_deposit", "pitch_long_win_bonus"):
                categories["pitch_bonus"] += amt
            elif "synergy" in reason:
                categories["synergy"] += amt
            elif "duel" in reason:
                categories["duel"] += amt
            elif "headhunt" in reason:
                categories["headhunt"] += amt
            else:
                categories["other"] += amt

        return {
            "syndicate": syn,
            "categories": categories,
            "recent": rows[:limit],
            "total_transactions": len(rows),
        }

    async def list_syndicates_with_totals(self) -> list[dict[str, Any]]:
        async with self.db.connect() as db:
            syns = await fetchall_dicts(
                db,
                """
                SELECT s.*,
                       COUNT(p.tg_id) AS member_count,
                       COALESCE(SUM(p.wallet), 0) AS total_capital
                FROM syndicates s
                LEFT JOIN players p ON p.syndicate_id = s.id
                GROUP BY s.id
                ORDER BY total_capital DESC, s.id ASC
                """,
            )
            for s in syns:
                s["members"] = await fetchall_dicts(
                    db,
                    f"SELECT tg_id, full_name, username, wallet, role, is_test FROM players WHERE syndicate_id = ? ORDER BY {ROLE_ORDER_SQL}, wallet DESC",
                    (s["id"],),
                )
            return syns

    # --- Speaker Eligibility & Stage 4 Rankings ---
    async def get_eligible_speakers(self, stage: int) -> list[dict[str, Any]]:
        """
        Stage 1: returns remaining DIPLOMATs (or DIPLOMAT_ASSISTANT / CEO fallback) whose team hasn't completed a Stage 1 pitch.
        Stage 4: returns remaining CEOs whose team hasn't completed a Stage 4 pitch.
        Direct fallback (other): all CEOs/Diplomats or leaders.
        """
        async with self.db.connect() as db:
            done_rows = await fetchall_dicts(
                db,
                "SELECT DISTINCT syndicate_id FROM pitch_sessions WHERE stage = ? AND is_duel = 0 AND status LIKE 'CLOSED%'",
                (stage,),
            )
            done_ids = {int(r["syndicate_id"]) for r in done_rows}
            syns = await fetchall_dicts(db, "SELECT * FROM syndicates ORDER BY id ASC")
            result: list[dict[str, Any]] = []
            for s in syns:
                sid = int(s["id"])
                if sid in done_ids:
                    continue
                if stage == 1:
                    sp = await fetchone_dict(
                        db,
                        "SELECT * FROM players WHERE syndicate_id = ? ORDER BY CASE role WHEN 'DIPLOMAT' THEN 0 WHEN 'DIPLOMAT_ASSISTANT' THEN 1 WHEN 'CEO' THEN 2 ELSE 3 END, created_at ASC LIMIT 1",
                        (sid,),
                    )
                else:
                    sp = await fetchone_dict(
                        db,
                        "SELECT * FROM players WHERE syndicate_id = ? ORDER BY CASE role WHEN 'CEO' THEN 0 WHEN 'DIPLOMAT' THEN 1 WHEN 'DIPLOMAT_ASSISTANT' THEN 2 ELSE 3 END, created_at ASC LIMIT 1",
                        (sid,),
                    )
                if sp:
                    sp["syndicate_name"] = s["name"]
                    result.append(sp)
            return result

    async def get_stage4_speech_rankings(self) -> list[dict[str, Any]]:
        async with self.db.connect() as db:
            rows = await fetchall_dicts(
                db,
                """
                SELECT ps.*, s.name AS syndicate_name, p.full_name AS speaker_name, p.username AS speaker_username
                FROM pitch_sessions ps
                JOIN syndicates s ON s.id = ps.syndicate_id
                JOIN players p ON p.tg_id = ps.speaker_tg_id
                WHERE ps.stage = 4 AND ps.is_duel = 0
                ORDER BY ps.current_price DESC, ps.created_at ASC
                """,
            )
            return rows

    async def get_audience_choice_winner(self) -> Optional[dict[str, Any]]:
        rankings = await self.get_stage4_speech_rankings()
        return rankings[0] if rankings else None

    # --- Stage 2: Synergy Resources, Crisis & Mutual CEO Confirmation ---
    def _parse_resources(self, raw_json: str) -> list[str]:
        if raw_json:
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, list) and [str(x).strip() for x in parsed if str(x).strip()]:
                    return [str(x).strip() for x in parsed if str(x).strip()]
            except Exception:
                pass
        return list(SYNERGY_RESOURCES)

    async def get_synergy_resources(self) -> list[str]:
        gs = await self.get_state()
        return self._parse_resources(gs.get("synergy_resources_json", ""))

    async def set_synergy_resources(self, resources: list[str]) -> list[str]:
        cleaned = [r.strip() for r in resources if r.strip()]
        if not cleaned:
            raise ValueError("Список ресурсів не може бути порожнім")
        now = time.time()
        async with self.db.tx() as db:
            await db.execute(
                "UPDATE game_state SET synergy_resources_json = ?, updated_at = ? WHERE id = 1",
                (json.dumps(cleaned, ensure_ascii=False), now),
            )
        return cleaned

    async def set_crisis(self, crisis_text: str, confirmed: bool = True) -> dict[str, Any]:
        clean = (crisis_text or "").strip()
        if not clean:
            raise ValueError("Текст кризи не може бути порожнім")
        now = time.time()
        async with self.db.tx() as db:
            await db.execute(
                "UPDATE game_state SET crisis_text = ?, crisis_confirmed = ?, updated_at = ? WHERE id = 1",
                (clean, 1 if confirmed else 0, now),
            )
            return await fetchone_dict(db, "SELECT * FROM game_state WHERE id = 1")  # type: ignore[return-value]

    async def start_synergy_round(self, crisis_text: str = "⚡ Блекаут + колапс логістики! Виживуть тільки альянси.") -> list[dict[str, Any]]:
        now = time.time()
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT synergy_resources_json FROM game_state WHERE id = 1")
            resources = self._parse_resources((gs or {}).get("synergy_resources_json", ""))
            shuffled = list(resources)
            random.shuffle(shuffled)
            syns = await fetchall_dicts(db, "SELECT id FROM syndicates ORDER BY id ASC")
            for idx, s in enumerate(syns):
                res = shuffled[idx % len(shuffled)]
                await db.execute("UPDATE syndicates SET resource_name = ? WHERE id = ?", (res, s["id"]))
            await db.execute(
                "UPDATE game_state SET is_active = 1, stage = 2, phase = 'SYNERGY', crisis_text = ?, crisis_confirmed = 1, board_mode = 'SYNERGY', updated_at = ? WHERE id = 1",
                (crisis_text, now),
            )
            return await fetchall_dicts(db, "SELECT * FROM syndicates ORDER BY id ASC")

    async def request_synergy(self, actor_tg_id: int, partner_token_or_code: str) -> dict[str, Any]:
        """Creates a mutual confirmation request when QR is scanned. If actor is CEO, marks their side confirmed."""
        token = (partner_token_or_code or "").strip()
        now = time.time()
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT phase, stage FROM game_state WHERE id = 1")
            if not gs or (gs["phase"] != "SYNERGY" and int(gs.get("stage") or 0) != 2):
                raise ValueError("Раунд «Синергія» зараз не активний")

            actor = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (actor_tg_id,))
            if not actor or not actor["syndicate_id"]:
                raise ValueError("Ви не входите до жодного Синдикату")
            my_syn = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (actor["syndicate_id"],))
            if not my_syn:
                raise ValueError("Синдикат не знайдено")
            if actor["role"] not in ("CEO", "DIPLOMAT", "DIPLOMAT_ASSISTANT") and int(my_syn["leader_tg_id"]) != int(actor_tg_id):
                raise ValueError("Сканувати QR-код Синергії можуть лише СЕО, Дипломат або Помічник дипломата")
            partner = await fetchone_dict(
                db,
                "SELECT * FROM syndicates WHERE synergy_token = ? OR code_4 = ?",
                (token, token),
            )
            if not partner:
                raise ValueError("Партнерський Синдикат не знайдено")
            if partner["id"] == my_syn["id"]:
                raise ValueError("Не можна створити альянс із власним столом")

            # Enforce max 1 synergy alliance per syndicate
            my_allied = await fetchone_dict(
                db,
                "SELECT id FROM synergy_alliances WHERE syndicate_a = ? OR syndicate_b = ?",
                (my_syn["id"], my_syn["id"]),
            )
            if my_allied:
                raise ValueError("Ваш Синдикат уже уклав Синергію (максимум 1 партнер)")
            partner_allied = await fetchone_dict(
                db,
                "SELECT id FROM synergy_alliances WHERE syndicate_a = ? OR syndicate_b = ?",
                (partner["id"], partner["id"]),
            )
            if partner_allied:
                raise ValueError(f"Синдикат «{partner['name']}» уже має пару в Синергії")

            a_id, b_id = min(int(my_syn["id"]), int(partner["id"])), max(int(my_syn["id"]), int(partner["id"]))
            sa = my_syn if int(my_syn["id"]) == a_id else partner
            sb = partner if int(partner["id"]) == b_id else my_syn

            existing_req = await fetchone_dict(
                db, "SELECT * FROM synergy_requests WHERE syndicate_a = ? AND syndicate_b = ?", (a_id, b_id)
            )
            is_actor_ceo = actor["role"] == "CEO" or int(my_syn["leader_tg_id"]) == int(actor_tg_id)

            if not existing_req:
                conf_a = 1 if (is_actor_ceo and int(my_syn["id"]) == a_id) else 0
                conf_b = 1 if (is_actor_ceo and int(my_syn["id"]) == b_id) else 0
                cur = await db.execute(
                    """
                    INSERT INTO synergy_requests (syndicate_a, syndicate_b, confirmed_a, confirmed_b, status, created_at)
                    VALUES (?, ?, ?, ?, 'PENDING', ?)
                    """,
                    (a_id, b_id, conf_a, conf_b, now),
                )
                req = await fetchone_dict(db, "SELECT * FROM synergy_requests WHERE id = ?", (cur.lastrowid,))
            else:
                if existing_req["status"] == "CONFIRMED":
                    raise ValueError("Синергію з цією командою вже підтверджено!")
                req = existing_req
                if is_actor_ceo:
                    if int(my_syn["id"]) == a_id and not req["confirmed_a"]:
                        await db.execute("UPDATE synergy_requests SET confirmed_a = 1 WHERE id = ?", (req["id"],))
                    elif int(my_syn["id"]) == b_id and not req["confirmed_b"]:
                        await db.execute("UPDATE synergy_requests SET confirmed_b = 1 WHERE id = ?", (req["id"],))
                    req = await fetchone_dict(db, "SELECT * FROM synergy_requests WHERE id = ?", (req["id"],))

            # Auto-finalize if both confirmed
            completed = False
            if req and req["confirmed_a"] and req["confirmed_b"]:
                await self._finalize_synergy_in_tx(db, req, sa, sb, now)
                completed = True

            ceo_a = await fetchone_dict(db, "SELECT tg_id, full_name FROM players WHERE syndicate_id = ? AND role = 'CEO' LIMIT 1", (a_id,))
            ceo_b = await fetchone_dict(db, "SELECT tg_id, full_name FROM players WHERE syndicate_id = ? AND role = 'CEO' LIMIT 1", (b_id,))

            return {
                "req_id": req["id"],  # type: ignore[index]
                "completed": completed,
                "syndicate_a": sa,
                "syndicate_b": sb,
                "ceo_a_tg_id": int((ceo_a or {}).get("tg_id") or sa["leader_tg_id"]),
                "ceo_b_tg_id": int((ceo_b or {}).get("tg_id") or sb["leader_tg_id"]),
                "confirmed_a": bool(req["confirmed_a"]),  # type: ignore[index]
                "confirmed_b": bool(req["confirmed_b"]),  # type: ignore[index]
                "bonus": SYNERGY_BONUS,
            }

    async def confirm_synergy_by_ceo(self, ceo_tg_id: int, req_id: int) -> dict[str, Any]:
        now = time.time()
        async with self.db.tx() as db:
            req = await fetchone_dict(db, "SELECT * FROM synergy_requests WHERE id = ?", (req_id,))
            if not req:
                raise ValueError("Запит на синергію не знайдено")
            if req["status"] == "CONFIRMED":
                sa = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (req["syndicate_a"],))
                sb = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (req["syndicate_b"],))
                return {"req_id": req_id, "completed": True, "syndicate_a": sa, "syndicate_b": sb, "bonus": SYNERGY_BONUS}

            actor = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (ceo_tg_id,))
            sa = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (req["syndicate_a"],))
            sb = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (req["syndicate_b"],))
            if not actor or not sa or not sb:
                raise ValueError("Учасника або команду не знайдено")

            if int(actor.get("syndicate_id") or 0) == int(sa["id"]):
                if actor["role"] != "CEO" and int(sa["leader_tg_id"]) != int(ceo_tg_id):
                    raise ValueError("Підтвердити синергію має СЕО команди")
                await db.execute("UPDATE synergy_requests SET confirmed_a = 1 WHERE id = ?", (req_id,))
            elif int(actor.get("syndicate_id") or 0) == int(sb["id"]):
                if actor["role"] != "CEO" and int(sb["leader_tg_id"]) != int(ceo_tg_id):
                    raise ValueError("Підтвердити синергію має СЕО команди")
                await db.execute("UPDATE synergy_requests SET confirmed_b = 1 WHERE id = ?", (req_id,))
            else:
                raise ValueError("Ви не належите до жодної з команд цього запиту")

            # Check neither side joined another alliance meanwhile
            for sid, sname in ((sa["id"], sa["name"]), (sb["id"], sb["name"])):
                dup = await fetchone_dict(
                    db, "SELECT id FROM synergy_alliances WHERE syndicate_a = ? OR syndicate_b = ?", (sid, sid)
                )
                if dup:
                    raise ValueError(f"Команда «{sname}» вже має пару в Синергії")

            req = await fetchone_dict(db, "SELECT * FROM synergy_requests WHERE id = ?", (req_id,))
            completed = bool(req and req["confirmed_a"] and req["confirmed_b"])
            if completed:
                await self._finalize_synergy_in_tx(db, req, sa, sb, now)

            return {
                "req_id": req_id,
                "completed": completed,
                "syndicate_a": sa,
                "syndicate_b": sb,
                "confirmed_a": bool(req["confirmed_a"]),  # type: ignore[index]
                "confirmed_b": bool(req["confirmed_b"]),  # type: ignore[index]
                "bonus": SYNERGY_BONUS,
            }

    async def _finalize_synergy_in_tx(self, db: Any, req: dict[str, Any], sa: dict[str, Any], sb: dict[str, Any], now: float) -> None:
        a_id, b_id = int(sa["id"]), int(sb["id"])
        await db.execute("UPDATE synergy_requests SET status = 'CONFIRMED' WHERE id = ?", (req["id"],))
        await db.execute(
            "INSERT OR IGNORE INTO synergy_alliances (syndicate_a, syndicate_b, bonus_each, created_at) VALUES (?, ?, ?, ?)",
            (a_id, b_id, SYNERGY_BONUS, now),
        )
        await distribute_to_syndicate(db, a_id, SYNERGY_BONUS, "synergy_bonus", ref_id=f"{a_id}:{b_id}")
        await distribute_to_syndicate(db, b_id, SYNERGY_BONUS, "synergy_bonus", ref_id=f"{a_id}:{b_id}")

    async def connect_synergy(self, actor_tg_id: int, partner_token_or_code: str) -> dict[str, Any]:
        """Instant single-step synergy connection (preserved for unit tests & direct admin use)."""
        token = (partner_token_or_code or "").strip()
        now = time.time()
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT phase FROM game_state WHERE id = 1")
            if not gs or gs["phase"] != "SYNERGY":
                raise ValueError("Раунд «Синергія» зараз не активний")

            actor = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (actor_tg_id,))
            if not actor or not actor["syndicate_id"]:
                raise ValueError("Ви не входите до жодного Синдикату")
            my_syn = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (actor["syndicate_id"],))
            if not my_syn:
                raise ValueError("Синдикат не знайдено")
            if actor["role"] not in ("CEO", "DIPLOMAT", "DIPLOMAT_ASSISTANT") and int(my_syn["leader_tg_id"]) != int(actor_tg_id):
                raise ValueError("Сканувати QR-код Синергії можуть лише СЕО, Дипломат або Помічник дипломата")
            partner = await fetchone_dict(
                db,
                "SELECT * FROM syndicates WHERE synergy_token = ? OR code_4 = ?",
                (token, token),
            )
            if not partner:
                raise ValueError("Партнерський Синдикат не знайдено")
            if partner["id"] == my_syn["id"]:
                raise ValueError("Не можна створити альянс із власним столом")

            a_id, b_id = min(my_syn["id"], partner["id"]), max(my_syn["id"], partner["id"])
            dup = await fetchone_dict(
                db, "SELECT id FROM synergy_alliances WHERE syndicate_a = ? AND syndicate_b = ?", (a_id, b_id)
            )
            if dup:
                raise ValueError("Альянс із цим Синдикатом вже укладено")

            await db.execute(
                "INSERT INTO synergy_alliances (syndicate_a, syndicate_b, bonus_each, created_at) VALUES (?, ?, ?, ?)",
                (a_id, b_id, SYNERGY_BONUS, now),
            )
            await distribute_to_syndicate(db, my_syn["id"], SYNERGY_BONUS, "synergy_bonus", ref_id=f"{a_id}:{b_id}")
            await distribute_to_syndicate(db, partner["id"], SYNERGY_BONUS, "synergy_bonus", ref_id=f"{a_id}:{b_id}")
            return {"my_syndicate": my_syn["name"], "partner_syndicate": partner["name"], "bonus": SYNERGY_BONUS}

    async def list_synergy_alliances(self) -> list[dict[str, Any]]:
        async with self.db.connect() as db:
            return await fetchall_dicts(
                db,
                """
                SELECT sa_tbl.*,
                       sa.name AS name_a, sa.resource_name AS resource_a,
                       sb.name AS name_b, sb.resource_name AS resource_b
                FROM synergy_alliances sa_tbl
                JOIN syndicates sa ON sa.id = sa_tbl.syndicate_a
                JOIN syndicates sb ON sb.id = sa_tbl.syndicate_b
                ORDER BY sa_tbl.created_at ASC
                """,
            )

    async def get_syndicate_synergy_partner(self, syndicate_id: int) -> Optional[dict[str, Any]]:
        async with self.db.connect() as db:
            row = await fetchone_dict(
                db,
                """
                SELECT al.syndicate_a, al.syndicate_b,
                       sa.name AS name_a, sa.resource_name AS resource_a,
                       sb.name AS name_b, sb.resource_name AS resource_b
                FROM synergy_alliances al
                JOIN syndicates sa ON sa.id = al.syndicate_a
                JOIN syndicates sb ON sb.id = al.syndicate_b
                WHERE al.syndicate_a = ? OR al.syndicate_b = ?
                LIMIT 1
                """,
                (syndicate_id, syndicate_id),
            )
            if not row:
                return None
            if int(row["syndicate_a"]) == syndicate_id:
                return {"partner_id": row["syndicate_b"], "partner_name": row["name_b"], "partner_resource": row["resource_b"]}
            return {"partner_id": row["syndicate_a"], "partner_name": row["name_a"], "partner_resource": row["resource_a"]}

    async def close_synergy_round(self) -> list[str]:
        now = time.time()
        async with self.db.tx() as db:
            penalized = await self._apply_synergy_penalties_in_tx(db)
            await db.execute(
                "UPDATE game_state SET phase = 'PRE_MARKET_LOCK', synergy_penalties_applied = 1, updated_at = ? WHERE id = 1",
                (now,),
            )
            return penalized

    # --- Stage 3: Split or Steal + Live Chart ---
    async def get_eligible_duel_syndicates(self) -> list[dict[str, Any]]:
        """Returns syndicates that have NOT yet completed a RESOLVED duel in Stage 3."""
        syns = await self.list_syndicates_with_totals()
        async with self.db.connect() as db:
            rows = await fetchall_dicts(
                db, "SELECT syndicate_a, syndicate_b FROM duel_sessions WHERE status = 'RESOLVED'"
            )
        played_ids: set[int] = set()
        for r in rows:
            played_ids.add(int(r["syndicate_a"]))
            played_ids.add(int(r["syndicate_b"]))
        return [s for s in syns if int(s["id"]) not in played_ids]

    async def prepare_duel(
        self, syndicate_a: int, syndicate_b: int, market: Optional[MarketEngine] = None
    ) -> dict[str, Any]:
        """Deducts 1M deposit from each team, creates PREPARED duel, and resets chart if market provided."""
        if syndicate_a == syndicate_b:
            raise ValueError("Потрібно обрати дві різні команди")
        now = time.time()
        async with self.db.tx() as db:
            sa = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (syndicate_a,))
            sb = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (syndicate_b,))
            if not sa or not sb:
                raise ValueError("Команди не знайдено")
            dep_a, _ = await deduct_from_syndicate(db, syndicate_a, DUEL_DEPOSIT, "duel_deposit", strict=False)
            dep_b, _ = await deduct_from_syndicate(db, syndicate_b, DUEL_DEPOSIT, "duel_deposit", strict=False)
            actual_pot = dep_a + dep_b + DUEL_SYSTEM_BONUS
            cur = await db.execute(
                """
                INSERT INTO duel_sessions (syndicate_a, syndicate_b, deposit_each, system_bonus, status, created_at)
                VALUES (?, ?, ?, ?, 'PREPARED', ?)
                """,
                (syndicate_a, syndicate_b, dep_a, dep_b + DUEL_SYSTEM_BONUS, now),
            )
            duel_id = int(cur.lastrowid)
            await db.execute(
                "UPDATE game_state SET is_active = 1, stage = 3, phase = 'DUEL', active_duel_id = ?, board_mode = 'DUEL', updated_at = ? WHERE id = 1",
                (duel_id, now),
            )
            duel = await fetchone_dict(db, "SELECT * FROM duel_sessions WHERE id = ?", (duel_id,))
            duel["pot"] = actual_pot  # type: ignore[index]
            duel["name_a"] = sa["name"]  # type: ignore[index]
            duel["name_b"] = sb["name"]  # type: ignore[index]
            ceo_a = await fetchone_dict(db, "SELECT tg_id, full_name, username FROM players WHERE syndicate_id = ? AND role = 'CEO' LIMIT 1", (syndicate_a,))
            ceo_b = await fetchone_dict(db, "SELECT tg_id, full_name, username FROM players WHERE syndicate_id = ? AND role = 'CEO' LIMIT 1", (syndicate_b,))
            duel["ceo_a_tg_id"] = int((ceo_a or {}).get("tg_id") or sa["leader_tg_id"])  # type: ignore[index]
            duel["ceo_b_tg_id"] = int((ceo_b or {}).get("tg_id") or sb["leader_tg_id"])  # type: ignore[index]

        if market is not None:
            pitch = await market.prepare_pitch(
                syndicate_id=syndicate_a,
                speaker_tg_id=int(duel["ceo_a_tg_id"]),  # type: ignore[index]
                case_title="Split or Steal: Чи поділять гроші порівну?",
                stage=3,
                deposit_amount=0,
                duration_sec=180,
                is_duel=True,
                ticker_override=f"{sa['name']} vs {sb['name']}",
            )
            duel["pitch_id"] = pitch["id"]  # type: ignore[index]
        return duel  # type: ignore[return-value]

    async def _attach_duel_ceos(self, db: Any, duel: dict[str, Any]) -> dict[str, Any]:
        """Завжди підтягує актуальних СЕО обох команд (з роллю CEO, fallback на leader_tg_id)."""
        ceo_a = await fetchone_dict(
            db,
            "SELECT tg_id, full_name, username FROM players WHERE syndicate_id = ? AND role = 'CEO' LIMIT 1",
            (duel["syndicate_a"],),
        )
        ceo_b = await fetchone_dict(
            db,
            "SELECT tg_id, full_name, username FROM players WHERE syndicate_id = ? AND role = 'CEO' LIMIT 1",
            (duel["syndicate_b"],),
        )
        leader_a = duel.get("leader_a")
        leader_b = duel.get("leader_b")
        if leader_a is None:
            sa = await fetchone_dict(db, "SELECT leader_tg_id FROM syndicates WHERE id = ?", (duel["syndicate_a"],))
            leader_a = sa["leader_tg_id"] if sa else 0
        if leader_b is None:
            sb = await fetchone_dict(db, "SELECT leader_tg_id FROM syndicates WHERE id = ?", (duel["syndicate_b"],))
            leader_b = sb["leader_tg_id"] if sb else 0
        duel["ceo_a_tg_id"] = int((ceo_a or {}).get("tg_id") or leader_a)
        duel["ceo_b_tg_id"] = int((ceo_b or {}).get("tg_id") or leader_b)
        duel["leader_a"] = duel["ceo_a_tg_id"]
        duel["leader_b"] = duel["ceo_b_tg_id"]
        duel["pot"] = int(duel["deposit_each"]) + int(duel["system_bonus"])
        return duel

    async def get_duel_details(self, duel_id: int) -> Optional[dict[str, Any]]:
        async with self.db.connect() as db:
            duel = await fetchone_dict(
                db,
                """
                SELECT d.*, sa.name AS name_a, sb.name AS name_b, sa.leader_tg_id AS leader_a, sb.leader_tg_id AS leader_b
                FROM duel_sessions d
                JOIN syndicates sa ON sa.id = d.syndicate_a
                JOIN syndicates sb ON sb.id = d.syndicate_b
                WHERE d.id = ?
                """,
                (duel_id,),
            )
            if not duel:
                return None
            return await self._attach_duel_ceos(db, duel)

    async def get_active_duel_details(self) -> Optional[dict[str, Any]]:
        async with self.db.connect() as db:
            gs = await fetchone_dict(db, "SELECT active_duel_id FROM game_state WHERE id = 1")
            if not gs or not gs.get("active_duel_id"):
                return None
            duel = await fetchone_dict(
                db,
                """
                SELECT d.*, sa.name AS name_a, sb.name AS name_b, sa.leader_tg_id AS leader_a, sb.leader_tg_id AS leader_b
                FROM duel_sessions d
                JOIN syndicates sa ON sa.id = d.syndicate_a
                JOIN syndicates sb ON sb.id = d.syndicate_b
                WHERE d.id = ? AND d.status IN ('PREPARED', 'BETTING')
                """,
                (gs["active_duel_id"],),
            )
            if not duel:
                return None
            return await self._attach_duel_ceos(db, duel)

    async def get_active_duel_for_ceo(self, tg_id: int) -> Optional[dict[str, Any]]:
        """Повертає активну дуель у статусі BETTING, якщо tg_id є СЕО однієї з команд і ще не зробив вибір."""
        duel = await self.get_active_duel_details()
        if not duel or duel.get("status") != "BETTING":
            return None
        if int(duel["ceo_a_tg_id"]) == int(tg_id) and not duel.get("choice_a"):
            return duel
        if int(duel["ceo_b_tg_id"]) == int(tg_id) and not duel.get("choice_b"):
            return duel
        return None

    async def confirm_start_duel(self, duel_id: int, market: Optional[MarketEngine] = None) -> dict[str, Any]:
        now = time.time()
        async with self.db.tx() as db:
            duel = await fetchone_dict(
                db,
                """
                SELECT d.*, sa.name AS name_a, sb.name AS name_b, sa.leader_tg_id AS leader_a, sb.leader_tg_id AS leader_b
                FROM duel_sessions d
                JOIN syndicates sa ON sa.id = d.syndicate_a
                JOIN syndicates sb ON sb.id = d.syndicate_b
                WHERE d.id = ?
                """,
                (duel_id,),
            )
            if not duel:
                raise ValueError("Дуель не знайдено")
            await db.execute("UPDATE duel_sessions SET status = 'BETTING' WHERE id = ?", (duel_id,))
            await db.execute(
                "UPDATE game_state SET active_duel_id = ?, updated_at = ? WHERE id = 1",
                (duel_id, now),
            )
            duel["status"] = "BETTING"
            await self._attach_duel_ceos(db, duel)

        if market is not None:
            await market.confirm_pitch()
        return duel

    async def start_duel(self, syndicate_a: int, syndicate_b: int) -> dict[str, Any]:
        """Single-step duel launch (preserved for backward compatibility with unit tests)."""
        duel = await self.prepare_duel(syndicate_a, syndicate_b, market=None)
        return await self.confirm_start_duel(int(duel["id"]), market=None)

    async def submit_duel_choice(
        self,
        tg_id: int,
        choice: Literal["SPLIT", "STEAL"],
        market: Optional[MarketEngine] = None,
    ) -> dict[str, Any]:
        if choice not in ("SPLIT", "STEAL"):
            raise ValueError("Оберіть SPLIT або STEAL")
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT phase, active_duel_id FROM game_state WHERE id = 1")
            if not gs or gs["phase"] not in ("DUEL", "TRADING") or not gs["active_duel_id"]:
                raise ValueError("Дуель зараз не активна")
            duel = await fetchone_dict(db, "SELECT * FROM duel_sessions WHERE id = ?", (gs["active_duel_id"],))
            if not duel or duel["status"] != "BETTING":
                raise ValueError("Вибір уже закрито")
            player = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (tg_id,))
            if not player:
                raise ValueError("Гравця не знайдено")

            syn_id = player["syndicate_id"]
            if syn_id == duel["syndicate_a"]:
                sa = await fetchone_dict(db, "SELECT leader_tg_id FROM syndicates WHERE id = ?", (syn_id,))
                if player["role"] != "CEO" and sa and sa["leader_tg_id"] != tg_id:
                    raise ValueError("Рішення у дуелі приймає СЕО/лідер вашого Синдикату")
                await db.execute("UPDATE duel_sessions SET choice_a = ? WHERE id = ?", (choice, duel["id"]))
            elif syn_id == duel["syndicate_b"]:
                sb = await fetchone_dict(db, "SELECT leader_tg_id FROM syndicates WHERE id = ?", (syn_id,))
                if player["role"] != "CEO" and sb and sb["leader_tg_id"] != tg_id:
                    raise ValueError("Рішення у дуелі приймає СЕО/лідер вашого Синдикату")
                await db.execute("UPDATE duel_sessions SET choice_b = ? WHERE id = ?", (choice, duel["id"]))
            else:
                raise ValueError("Ви не є учасником дуелі на сцені")

            updated = await fetchone_dict(db, "SELECT * FROM duel_sessions WHERE id = ?", (duel["id"],))
            return updated  # type: ignore[return-value]

    async def place_duel_bet(self, tg_id: int, prediction: str, amount: int) -> dict[str, Any]:
        if prediction not in DUEL_PREDICTIONS:
            raise ValueError("Невірний прогноз")
        if amount <= 0:
            raise ValueError("Сума ставки має бути > 0")
        now = time.time()
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT phase, active_duel_id FROM game_state WHERE id = 1")
            if not gs or gs["phase"] not in ("DUEL", "TRADING") or not gs["active_duel_id"]:
                raise ValueError("Дуель зараз не активна")
            duel = await fetchone_dict(db, "SELECT * FROM duel_sessions WHERE id = ?", (gs["active_duel_id"],))
            if not duel or duel["status"] != "BETTING":
                raise ValueError("Прийом ставок уже закрито")
            player = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (tg_id,))
            if not player or int(player["wallet"]) < amount:
                raise ValueError("Недостатньо коштів на балансі")
            if player["syndicate_id"] in (duel["syndicate_a"], duel["syndicate_b"]):
                raise ValueError("Учасники дуелі на сцені не ставлять у Polymarket")

            await db.execute("UPDATE players SET wallet = wallet - ? WHERE tg_id = ?", (amount, tg_id))
            await db.execute(
                "INSERT INTO ledger (tg_id, syndicate_id, amount, reason, ref_id, created_at) VALUES (?, ?, ?, 'duel_polymarket_bet', ?, ?)",
                (tg_id, player["syndicate_id"], -amount, str(duel["id"]), now),
            )
            cur = await db.execute(
                "INSERT INTO duel_bets (duel_id, tg_id, prediction, amount, created_at) VALUES (?, ?, ?, ?, ?)",
                (duel["id"], tg_id, prediction, amount, now),
            )
            return await fetchone_dict(db, "SELECT * FROM duel_bets WHERE id = ?", (cur.lastrowid,))  # type: ignore[return-value]

    async def resolve_duel(self, market: Optional[MarketEngine] = None) -> dict[str, Any]:
        now = time.time()
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT active_duel_id, active_pitch_id FROM game_state WHERE id = 1")
            if not gs or not gs["active_duel_id"]:
                raise ValueError("Немає активної дуелі")
            duel = await fetchone_dict(
                db,
                """
                SELECT d.*, sa.name AS name_a, sb.name AS name_b
                FROM duel_sessions d
                JOIN syndicates sa ON sa.id = d.syndicate_a
                JOIN syndicates sb ON sb.id = d.syndicate_b
                WHERE d.id = ?
                """,
                (gs["active_duel_id"],),
            )
            if not duel or duel["status"] == "RESOLVED":
                raise ValueError("Дуель вже завершено")

            ca = duel["choice_a"] or "SPLIT"
            cb = duel["choice_b"] or "SPLIT"
            pot = int(duel["deposit_each"]) + int(duel["system_bonus"])

            if ca == "SPLIT" and cb == "SPLIT":
                outcome = "BOTH_SPLIT"
                half = pot // 2
                await distribute_to_syndicate(db, duel["syndicate_a"], half, "duel_split_50_50", str(duel["id"]))
                await distribute_to_syndicate(db, duel["syndicate_b"], pot - half, "duel_split_50_50", str(duel["id"]))
            elif ca == "STEAL" and cb == "SPLIT":
                outcome = "A_STEALS"
                await distribute_to_syndicate(db, duel["syndicate_a"], pot, "duel_steal_win", str(duel["id"]))
            elif ca == "SPLIT" and cb == "STEAL":
                outcome = "B_STEALS"
                await distribute_to_syndicate(db, duel["syndicate_b"], pot, "duel_steal_win", str(duel["id"]))
            else:
                outcome = "BOTH_STEAL"

            # Polymarket bets fallback (if any)
            bets = await fetchall_dicts(db, "SELECT * FROM duel_bets WHERE duel_id = ?", (duel["id"],))
            total_pool = sum(int(b["amount"]) for b in bets)
            winners = [b for b in bets if b["prediction"] == outcome]
            win_pool = sum(int(b["amount"]) for b in winners)
            if total_pool > 0 and win_pool > 0:
                rem = total_pool
                for idx, b in enumerate(winners):
                    payout = rem if idx == len(winners) - 1 else int(total_pool * (int(b["amount"]) / win_pool))
                    await db.execute("UPDATE duel_bets SET payout = ? WHERE id = ?", (payout, b["id"]))
                    p = await fetchone_dict(db, "SELECT syndicate_id FROM players WHERE tg_id = ?", (b["tg_id"],))
                    await db.execute("UPDATE players SET wallet = wallet + ? WHERE tg_id = ?", (payout, b["tg_id"]))
                    await db.execute(
                        "INSERT INTO ledger (tg_id, syndicate_id, amount, reason, ref_id, created_at) VALUES (?, ?, ?, 'duel_polymarket_win', ?, ?)",
                        (b["tg_id"], p["syndicate_id"] if p else None, payout, str(duel["id"]), now),
                    )
                    rem -= payout

            await db.execute(
                "UPDATE duel_sessions SET choice_a = ?, choice_b = ?, status = 'RESOLVED', outcome = ?, resolved_at = ? WHERE id = ?",
                (ca, cb, outcome, now, duel["id"]),
            )
            await db.execute(
                "UPDATE game_state SET phase = 'STAGE_3', updated_at = ? WHERE id = 1",
                (now,),
            )

        # If a live duel market chart is open, trigger final spike and forcibly close all crowd positions
        pitch_summary = None
        if market is not None:
            active_pitch = await market.get_active_pitch()
            if active_pitch and active_pitch.get("is_duel") and active_pitch["status"] in ("RUNNING", "PAUSED"):
                direction = "UP" if outcome == "BOTH_SPLIT" else "DOWN"
                try:
                    await market.trigger_margin_call(direction, pct=0.25)
                except Exception:
                    pass
                final_status = "CLOSED_LONG" if outcome == "BOTH_SPLIT" else "CLOSED_SHORT"
                pitch_summary = await market.stop_pitch_trading(int(active_pitch["id"]), force_final_status=final_status)

        return {
            "duel_id": duel["id"],
            "name_a": duel["name_a"],
            "name_b": duel["name_b"],
            "syndicate_a": duel["syndicate_a"],
            "syndicate_b": duel["syndicate_b"],
            "choice_a": ca,
            "choice_b": cb,
            "outcome": outcome,
            "pot": pot,
            "polymarket_pool": total_pool,
            "pitch_summary": pitch_summary,
        }

    # --- Stage 4: Headhunting (100% deducted from buyer, 30% to donor, 70% burned) ---
    async def is_syndicate_eligible_for_headhunt(self, syndicate_id: int) -> bool:
        """Only teams outside the Top-3 by total_capital (or non-#1 if <=3 teams exist) may request headhunting."""
        syns = await self.list_syndicates_with_totals()
        if not syns:
            return False
        cutoff = 3 if len(syns) > 3 else 1
        top_ids = {int(s["id"]) for s in syns[:cutoff]}
        return syndicate_id not in top_ids

    async def buy_player(
        self,
        from_syndicate_id: int,
        target_tg_id: int,
        to_syndicate_id: int,
        fee: int = HEADHUNT_FEE,
    ) -> dict[str, Any]:
        if from_syndicate_id == to_syndicate_id:
            raise ValueError("Команда-донор і цільова команда збігаються")
        if fee <= 0:
            raise ValueError("Сума викупу має бути > 0")
        now = time.time()
        async with self.db.tx() as db:
            buyer = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (to_syndicate_id,))
            donor = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (from_syndicate_id,))
            player = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (target_tg_id,))
            if not buyer or not donor or not player:
                raise ValueError("Команду або гравця не знайдено")
            if player["syndicate_id"] != from_syndicate_id:
                raise ValueError("Гравець не належить до обраної команди-донора")
            if player.get("role") == "CEO" or int(donor["leader_tg_id"]) == int(target_tg_id):
                raise ValueError("Не можна викупити СЕО іншої команди!")

            # Deduct 100% from buyer team
            await deduct_from_syndicate(
                db, to_syndicate_id, fee, "headhunt_buyout", ref_id=str(target_tg_id), strict=True
            )

            # Transfer player (with their personal wallet intact)
            await db.execute(
                "UPDATE players SET syndicate_id = ?, role = 'MEMBER' WHERE tg_id = ?",
                (to_syndicate_id, target_tg_id),
            )
            # Reassign donor leader if poached player was donor's CEO
            if donor["leader_tg_id"] == target_tg_id:
                replacement = await fetchone_dict(
                    db,
                    "SELECT tg_id FROM players WHERE syndicate_id = ? ORDER BY CASE role WHEN 'DIPLOMAT' THEN 0 WHEN 'ANALYST' THEN 1 ELSE 2 END, wallet DESC LIMIT 1",
                    (from_syndicate_id,),
                )
                if replacement:
                    await db.execute(
                        "UPDATE syndicates SET leader_tg_id = ? WHERE id = ?",
                        (replacement["tg_id"], from_syndicate_id),
                    )
                    await db.execute("UPDATE players SET role = 'CEO' WHERE tg_id = ?", (replacement["tg_id"],))

            # Donor team receives 30% compensation; remaining 70% is burned
            donor_payout = int(round(fee * HEADHUNT_DONOR_SHARE))
            if donor_payout > 0:
                await distribute_to_syndicate(
                    db,
                    from_syndicate_id,
                    donor_payout,
                    "headhunt_donor_30pct",
                    ref_id=str(target_tg_id),
                )

            await db.execute(
                "INSERT INTO ledger (tg_id, syndicate_id, amount, reason, ref_id, created_at) VALUES (?, ?, 0, 'headhunt_transfer', ?, ?)",
                (target_tg_id, to_syndicate_id, f"{from_syndicate_id}->{to_syndicate_id}", now),
            )
            return {
                "player_name": player["full_name"],
                "player_wallet": player["wallet"],
                "from_syndicate": donor["name"],
                "to_syndicate": buyer["name"],
                "fee": fee,
                "donor_payout": donor_payout,
            }

    # --- Test Fixtures (Admin Settings -> Тест) ---
    async def add_test_player(self) -> dict[str, Any]:
        now = time.time()
        async with self.db.tx() as db:
            row = await fetchone_dict(db, "SELECT MAX(tg_id) AS mx FROM players WHERE tg_id >= 900000000")
            next_id = max(900_000_002, (int(row["mx"]) + 1) if row and row["mx"] else 900_000_002)
            idx = next_id - 900_000_000
            init_bal = await self._effective_initial_balance(db)
            uname = f"test_player_{idx}"
            fname = f"Тестовий Гравець #{idx}"
            await db.execute(
                """
                INSERT INTO players (tg_id, username, full_name, wallet, role, is_test, created_at)
                VALUES (?, ?, ?, ?, 'MEMBER', 1, ?)
                """,
                (next_id, uname, fname, init_bal, now),
            )
            return await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (next_id,))  # type: ignore[return-value]

    async def remove_test_players(self) -> int:
        async with self.db.tx() as db:
            cur = await db.execute("DELETE FROM players WHERE (is_test = 1 OR (tg_id >= 900000000 AND tg_id <= 900999999)) AND syndicate_id IS NULL")
            return cur.rowcount

    async def add_test_syndicate(self) -> dict[str, Any]:
        """Creates a complete test syndicate with CEO + Diplomat so Stage 1..4 work out of the box."""
        now = time.time()
        async with self.db.tx() as db:
            row = await fetchone_dict(db, "SELECT MAX(tg_id) AS mx FROM players WHERE tg_id >= 900000000")
            base_id = max(900_000_010, (int(row["mx"]) + 1) if row and row["mx"] else 900_000_010)
            ceo_id = base_id
            dip_id = base_id + 1
            init_bal = await self._effective_initial_balance(db)

            cnt_row = await fetchone_dict(db, "SELECT COUNT(*) AS cnt FROM syndicates WHERE is_test = 1")
            num = int((cnt_row or {}).get("cnt") or 0) + 1
            name = f"Тест Синдикат #{num}"
            code_4 = await self._unique_code_4(db)
            token = f"test_{secrets.token_hex(3)}"

            await db.execute(
                "INSERT INTO players (tg_id, username, full_name, wallet, role, is_test, created_at) VALUES (?, ?, ?, ?, 'CEO', 1, ?)",
                (ceo_id, f"test_ceo_{num}", f"Тест СЕО #{num}", init_bal, now),
            )
            await db.execute(
                "INSERT INTO players (tg_id, username, full_name, wallet, role, is_test, created_at) VALUES (?, ?, ?, ?, 'DIPLOMAT', 1, ?)",
                (dip_id, f"test_dip_{num}", f"Тест Дипломат #{num}", init_bal, now),
            )
            cur = await db.execute(
                "INSERT INTO syndicates (name, code_4, leader_tg_id, synergy_token, is_test, created_at) VALUES (?, ?, ?, ?, 1, ?)",
                (name, code_4, ceo_id, token, now),
            )
            syn_id = int(cur.lastrowid)
            await db.execute("UPDATE players SET syndicate_id = ? WHERE tg_id IN (?, ?)", (syn_id, ceo_id, dip_id))
            return await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (syn_id,))  # type: ignore[return-value]

    async def remove_test_syndicates(self) -> int:
        async with self.db.tx() as db:
            test_syns = await fetchall_dicts(db, "SELECT id FROM syndicates WHERE is_test = 1 OR code_4 = ?", (TEST_SYNDICATE_CODE,))
            if not test_syns:
                return 0
            syn_ids = [int(s["id"]) for s in test_syns]
            placeholders = ",".join("?" for _ in syn_ids)
            await db.execute(f"DELETE FROM synergy_requests WHERE syndicate_a IN ({placeholders}) OR syndicate_b IN ({placeholders})", tuple(syn_ids + syn_ids))
            await db.execute(f"DELETE FROM synergy_alliances WHERE syndicate_a IN ({placeholders}) OR syndicate_b IN ({placeholders})", tuple(syn_ids + syn_ids))
            await db.execute(f"DELETE FROM duel_sessions WHERE syndicate_a IN ({placeholders}) OR syndicate_b IN ({placeholders})", tuple(syn_ids + syn_ids))
            pitches = await fetchall_dicts(db, f"SELECT id FROM pitch_sessions WHERE syndicate_id IN ({placeholders})", tuple(syn_ids))
            if pitches:
                p_ids = [int(p["id"]) for p in pitches]
                p_ph = ",".join("?" for _ in p_ids)
                await db.execute(f"DELETE FROM positions WHERE pitch_id IN ({p_ph})", tuple(p_ids))
                await db.execute(f"DELETE FROM candles WHERE pitch_id IN ({p_ph})", tuple(p_ids))
                await db.execute(f"DELETE FROM pitch_sessions WHERE id IN ({p_ph})", tuple(p_ids))
            await db.execute(f"DELETE FROM players WHERE syndicate_id IN ({placeholders}) AND (is_test = 1 OR (tg_id >= 900000000 AND tg_id <= 900999999))", tuple(syn_ids))
            await db.execute(f"UPDATE players SET syndicate_id = NULL, role = 'MEMBER' WHERE syndicate_id IN ({placeholders})", tuple(syn_ids))
            cur = await db.execute(f"DELETE FROM syndicates WHERE id IN ({placeholders})", tuple(syn_ids))
            return cur.rowcount

    async def ensure_test_fixture(self) -> dict[str, Any]:
        """Idempotently creates synthetic syndicate 'Тест' (code 0000) and speaker 'Спікер Тест'."""
        now = time.time()
        async with self.db.tx() as db:
            syn = await fetchone_dict(db, "SELECT * FROM syndicates WHERE code_4 = ? OR lower(name) = 'тест'", (TEST_SYNDICATE_CODE,))
            speaker = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (TEST_SPEAKER_TG_ID,))
            init_bal = await self._effective_initial_balance(db)
            if not speaker:
                await db.execute(
                    """
                    INSERT INTO players (tg_id, username, full_name, wallet, role, is_test, created_at)
                    VALUES (?, 'test_speaker', 'Спікер Тест', ?, 'CEO', 1, ?)
                    """,
                    (TEST_SPEAKER_TG_ID, init_bal, now),
                )
            if not syn:
                token = f"test_{secrets.token_hex(3)}"
                cur = await db.execute(
                    """
                    INSERT INTO syndicates (name, code_4, leader_tg_id, resource_name, synergy_token, is_test, created_at)
                    VALUES ('Тест', ?, ?, ?, ?, 1, ?)
                    """,
                    (TEST_SYNDICATE_CODE, TEST_SPEAKER_TG_ID, SYNERGY_RESOURCES[0], token, now),
                )
                syn_id = cur.lastrowid
                await db.execute(
                    "UPDATE players SET syndicate_id = ?, role = 'CEO' WHERE tg_id = ?",
                    (syn_id, TEST_SPEAKER_TG_ID),
                )
                syn = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (syn_id,))
            else:
                await db.execute(
                    "UPDATE players SET syndicate_id = ?, role = 'CEO' WHERE tg_id = ? AND syndicate_id IS NULL",
                    (syn["id"], TEST_SPEAKER_TG_ID),
                )
            return syn  # type: ignore[return-value]
