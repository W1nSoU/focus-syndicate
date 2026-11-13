from __future__ import annotations

import secrets
import time
from typing import Any, Literal, Optional

from db.sqlite import Database, fetchall_dicts, fetchone_dict
from engine.market import deduct_from_syndicate, distribute_to_syndicate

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

VALID_ROLES = ("CEO", "DIPLOMAT", "ANALYST", "MEMBER")
DUEL_PREDICTIONS = ("BOTH_SPLIT", "A_STEALS", "B_STEALS", "BOTH_STEAL")
TEST_SPEAKER_TG_ID = 900_000_001
TEST_SYNDICATE_CODE = "0000"


class GameEngine:
    """Orchestrates Focus Syndicate players, syndicates, phases, and Rounds 2-4."""

    def __init__(self, db: Database, initial_balance: int = 1_000_000) -> None:
        self.db = db
        self.initial_balance = initial_balance

    async def get_state(self) -> dict[str, Any]:
        async with self.db.connect() as db:
            gs = await fetchone_dict(db, "SELECT * FROM game_state WHERE id = 1")
            return gs or {"phase": "LOBBY", "active_pitch_id": None, "active_duel_id": None, "crisis_text": "", "board_mode": "QR"}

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

    async def ensure_player(self, tg_id: int, full_name: str, username: str = "") -> tuple[dict[str, Any], bool]:
        now = time.time()
        clean_name = (full_name or username or f"Гравець {tg_id}").strip()[:48]
        async with self.db.tx() as db:
            existing = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (tg_id,))
            if existing:
                if existing["username"] != (username or ""):
                    await db.execute("UPDATE players SET username = ? WHERE tg_id = ?", (username or "", tg_id))
                    existing["username"] = username or ""
                return existing, False

            await db.execute(
                """
                INSERT INTO players (tg_id, username, full_name, wallet, role, created_at)
                VALUES (?, ?, ?, ?, 'MEMBER', ?)
                """,
                (tg_id, username or "", clean_name, self.initial_balance, now),
            )
            await db.execute(
                "INSERT INTO ledger (tg_id, syndicate_id, amount, reason, ref_id, created_at) VALUES (?, NULL, ?, 'initial_capital', '', ?)",
                (tg_id, self.initial_balance, now),
            )
            player = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (tg_id,))
            return player, True  # type: ignore[return-value]

    async def get_player(self, tg_id: int) -> Optional[dict[str, Any]]:
        async with self.db.connect() as db:
            return await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (tg_id,))

    async def get_all_players(self) -> list[dict[str, Any]]:
        async with self.db.connect() as db:
            return await fetchall_dicts(
                db,
                """
                SELECT p.*, s.name AS syndicate_name
                FROM players p
                LEFT JOIN syndicates s ON s.id = p.syndicate_id
                ORDER BY p.wallet DESC, p.created_at ASC
                """,
            )

    async def set_player_widget_msg(
        self, tg_id: int, chat_id: int, message_id: int, kind: str
    ) -> None:
        async with self.db.tx() as db:
            await db.execute(
                "UPDATE players SET widget_chat_id = ?, widget_message_id = ?, widget_kind = ? WHERE tg_id = ?",
                (chat_id, message_id, kind, tg_id),
            )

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
            gs = await fetchone_dict(db, "SELECT phase FROM game_state WHERE id = 1")
            if enforce_lobby and gs and gs["phase"] == "PRE_MARKET_LOCK":
                raise ValueError("Реєстрація команд заблокована перед початком торгів")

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
                    raise ValueError("Лише лідер/СЕО може призначати ролі")

            # Enforce single CEO/Diplomat/Analyst per table cleanly
            if role in ("CEO", "DIPLOMAT", "ANALYST"):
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
                "SELECT tg_id, full_name, username, wallet, role FROM players WHERE syndicate_id = ? ORDER BY CASE role WHEN 'CEO' THEN 0 WHEN 'DIPLOMAT' THEN 1 WHEN 'ANALYST' THEN 2 ELSE 3 END, wallet DESC",
                (syndicate_id,),
            )
            syn["members"] = members
            syn["total_capital"] = sum(int(m["wallet"]) for m in members)
            return syn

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
                    "SELECT tg_id, full_name, wallet, role FROM players WHERE syndicate_id = ? ORDER BY CASE role WHEN 'CEO' THEN 0 WHEN 'DIPLOMAT' THEN 1 WHEN 'ANALYST' THEN 2 ELSE 3 END, wallet DESC",
                    (s["id"],),
                )
            return syns

    # --- Round 2: Synergy ---
    async def start_synergy_round(self, crisis_text: str = "⚡ Блекаут + колапс логістики! Виживуть тільки альянси.") -> list[dict[str, Any]]:
        now = time.time()
        async with self.db.tx() as db:
            syns = await fetchall_dicts(db, "SELECT id FROM syndicates ORDER BY id ASC")
            for idx, s in enumerate(syns):
                res = SYNERGY_RESOURCES[idx % len(SYNERGY_RESOURCES)]
                await db.execute("UPDATE syndicates SET resource_name = ? WHERE id = ?", (res, s["id"]))
            await db.execute(
                "UPDATE game_state SET phase = 'SYNERGY', crisis_text = ?, board_mode = 'SYNERGY', updated_at = ? WHERE id = 1",
                (crisis_text, now),
            )
            return await fetchall_dicts(db, "SELECT * FROM syndicates ORDER BY id ASC")

    async def connect_synergy(self, actor_tg_id: int, partner_token_or_code: str) -> dict[str, Any]:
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
            partner = await fetchone_dict(
                db,
                "SELECT * FROM syndicates WHERE synergy_token = ? OR code_4 = ?",
                (token, token),
            )
            if not my_syn or not partner:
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

    async def close_synergy_round(self) -> list[str]:
        now = time.time()
        penalized: list[str] = []
        async with self.db.tx() as db:
            syns = await fetchall_dicts(db, "SELECT id, name FROM syndicates ORDER BY id ASC")
            alliances = await fetchall_dicts(db, "SELECT syndicate_a, syndicate_b FROM synergy_alliances")
            connected = set()
            for al in alliances:
                connected.add(al["syndicate_a"])
                connected.add(al["syndicate_b"])
            for s in syns:
                if s["id"] not in connected:
                    await deduct_from_syndicate(db, s["id"], SYNERGY_PENALTY, "synergy_inactivity_penalty", strict=False)
                    penalized.append(s["name"])
            await db.execute("UPDATE game_state SET phase = 'PRE_MARKET_LOCK', updated_at = ? WHERE id = 1", (now,))
            return penalized

    # --- Round 3: Split or Steal + Polymarket ---
    async def start_duel(self, syndicate_a: int, syndicate_b: int) -> dict[str, Any]:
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
            cur = await db.execute(
                """
                INSERT INTO duel_sessions (syndicate_a, syndicate_b, deposit_each, system_bonus, status, created_at)
                VALUES (?, ?, ?, ?, 'BETTING', ?)
                """,
                (syndicate_a, syndicate_b, min(dep_a, dep_b), dep_a + dep_b + DUEL_SYSTEM_BONUS - min(dep_a, dep_b) * 2 if False else DUEL_SYSTEM_BONUS, now),
            )
            duel_id = cur.lastrowid
            # Store exact pot explicitly in ledger/system_bonus calculation cleanly: actual pot = dep_a + dep_b + DUEL_SYSTEM_BONUS
            actual_pot = dep_a + dep_b + DUEL_SYSTEM_BONUS
            await db.execute(
                "UPDATE duel_sessions SET deposit_each = ?, system_bonus = ? WHERE id = ?",
                (dep_a, dep_b + DUEL_SYSTEM_BONUS, duel_id),
            )
            await db.execute(
                "UPDATE game_state SET phase = 'DUEL', active_duel_id = ?, board_mode = 'DUEL', updated_at = ? WHERE id = 1",
                (duel_id, now),
            )
            duel = await fetchone_dict(db, "SELECT * FROM duel_sessions WHERE id = ?", (duel_id,))
            duel["pot"] = actual_pot  # type: ignore[index]
            duel["name_a"] = sa["name"]  # type: ignore[index]
            duel["name_b"] = sb["name"]  # type: ignore[index]
            return duel  # type: ignore[return-value]

    async def submit_duel_choice(self, tg_id: int, choice: Literal["SPLIT", "STEAL"]) -> dict[str, Any]:
        if choice not in ("SPLIT", "STEAL"):
            raise ValueError("Оберіть SPLIT або STEAL")
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT phase, active_duel_id FROM game_state WHERE id = 1")
            if not gs or gs["phase"] != "DUEL" or not gs["active_duel_id"]:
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

            return await fetchone_dict(db, "SELECT * FROM duel_sessions WHERE id = ?", (duel["id"],))  # type: ignore[return-value]

    async def place_duel_bet(self, tg_id: int, prediction: str, amount: int) -> dict[str, Any]:
        if prediction not in DUEL_PREDICTIONS:
            raise ValueError("Невірний прогноз")
        if amount <= 0:
            raise ValueError("Сума ставки має бути > 0")
        now = time.time()
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT phase, active_duel_id FROM game_state WHERE id = 1")
            if not gs or gs["phase"] != "DUEL" or not gs["active_duel_id"]:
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

    async def resolve_duel(self) -> dict[str, Any]:
        now = time.time()
        async with self.db.tx() as db:
            gs = await fetchone_dict(db, "SELECT active_duel_id FROM game_state WHERE id = 1")
            if not gs or not gs["active_duel_id"]:
                raise ValueError("Немає активної дуелі")
            duel = await fetchone_dict(db, "SELECT * FROM duel_sessions WHERE id = ?", (gs["active_duel_id"],))
            if not duel or duel["status"] != "BETTING":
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
                # Both burn!

            # Parimutuel Polymarket resolution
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
                "UPDATE game_state SET phase = 'PRE_MARKET_LOCK', updated_at = ? WHERE id = 1",
                (now,),
            )
            return {
                "duel_id": duel["id"],
                "choice_a": ca,
                "choice_b": cb,
                "outcome": outcome,
                "pot": pot,
                "polymarket_pool": total_pool,
            }

    # --- Round 4: Headhunting ("Купівля людини") ---
    async def buy_player(
        self,
        from_syndicate_id: int,
        target_tg_id: int,
        to_syndicate_id: int,
        fee: int = HEADHUNT_FEE,
    ) -> dict[str, Any]:
        if from_syndicate_id == to_syndicate_id:
            raise ValueError("Команда-донор і цільова команда збігаються")
        now = time.time()
        async with self.db.tx() as db:
            buyer = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (to_syndicate_id,))
            donor = await fetchone_dict(db, "SELECT * FROM syndicates WHERE id = ?", (from_syndicate_id,))
            player = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (target_tg_id,))
            if not buyer or not donor or not player:
                raise ValueError("Команду або гравця не знайдено")
            if player["syndicate_id"] != from_syndicate_id:
                raise ValueError("Гравець не належить до обраної команди-донора")

            if fee > 0:
                await deduct_from_syndicate(
                    db, to_syndicate_id, fee, "headhunt_buyout", ref_id=str(target_tg_id), strict=True
                )

            # Transfer player with their current wallet
            await db.execute(
                "UPDATE players SET syndicate_id = ?, role = 'MEMBER' WHERE tg_id = ?",
                (to_syndicate_id, target_tg_id),
            )
            # Reassign donor leader if the poached player was donor's leader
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
            }

    async def ensure_test_fixture(self) -> dict[str, Any]:
        """Idempotently creates synthetic syndicate 'Тест' (code 0000) and speaker 'Спікер Тест'."""
        now = time.time()
        async with self.db.tx() as db:
            syn = await fetchone_dict(db, "SELECT * FROM syndicates WHERE code_4 = ? OR lower(name) = 'тест'", (TEST_SYNDICATE_CODE,))
            speaker = await fetchone_dict(db, "SELECT * FROM players WHERE tg_id = ?", (TEST_SPEAKER_TG_ID,))
            if not speaker:
                await db.execute(
                    """
                    INSERT INTO players (tg_id, username, full_name, wallet, role, created_at)
                    VALUES (?, 'test_speaker', 'Спікер Тест', ?, 'CEO', ?)
                    """,
                    (TEST_SPEAKER_TG_ID, self.initial_balance, now),
                )
            if not syn:
                token = f"test_{secrets.token_hex(3)}"
                cur = await db.execute(
                    """
                    INSERT INTO syndicates (name, code_4, leader_tg_id, resource_name, synergy_token, created_at)
                    VALUES ('Тест', ?, ?, ?, ?, ?)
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
