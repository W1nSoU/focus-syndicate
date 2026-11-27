# Syndicate Balance Deduction, Credit & Equalizer Design Spec

- **Date:** 2026-11-27
- **Project:** Focus Syndicate
- **Topic:** Admin syndicate balance deduction/credit and 1-click capital equalization for teams with unequal member counts

## 1. Problem Statement
In Focus Syndicate, every player receives `initial_balance` (default `1,000,000 FD`) upon joining, and a syndicate's total capital is `SUM(players.wallet)` of its members. At live events, tables may have unequal member counts (e.g., 5 vs 6 players), causing larger teams to start with a higher total capital (`6,000,000 FD` vs `5,000,000 FD`). The game administrator needs:
1. Ability to deduct (or add) arbitrary FD amounts from/to any specific syndicate via `/admin -> Гра -> Команди -> <Команда>`.
2. Ability to equalize all syndicates' total capitals in 1 click (`/admin -> Гра -> Команди -> ⚖️ Вирівняти капітали всіх команд`) to either the minimum team capital, maximum team capital, or a custom target amount.

## 2. Engine Architecture (`engine/game.py`)
- **`adjust_syndicate_balance(syndicate_id: int, delta: int, reason: str = "admin_adjust") -> dict[str, Any]`**
  - Validates that the syndicate exists and has at least 1 member (`member_count > 0`), and `delta != 0`.
  - When `delta < 0`: calls `deduct_from_syndicate(db, syndicate_id, abs(delta), reason="admin_deduct", strict=False)` inside `self.db.tx()` so funds are deducted proportionally across the team's members without dropping any wallet below `0`, and logs ledger rows.
  - When `delta > 0`: calls `distribute_to_syndicate(db, syndicate_id, delta, reason="admin_credit")` inside `self.db.tx()` so funds are distributed equally across members (remainder to CEO) and logged in `ledger`.
  - Returns `{syndicate_id, name, old_capital, new_capital, applied_delta, member_count}`.

- **`equalize_all_syndicates(mode: Literal["MIN", "MAX", "CUSTOM"] = "MIN", target_capital: Optional[int] = None) -> dict[str, Any]`**
  - Loads all syndicates with `member_count > 0`.
  - Computes target capital:
    - `MIN`: `min(s["total_capital"] for s in active_syndicates)`
    - `MAX`: `max(s["total_capital"] for s in active_syndicates)`
    - `CUSTOM`: `int(target_capital)` (must be `>= 0`).
  - Within an atomic transaction (`self.db.tx()`), adjusts every active syndicate whose `total_capital != target`:
    - If `current > target`: calls `deduct_from_syndicate(db, sid, current - target, "admin_equalize", strict=False)`.
    - If `current < target`: calls `distribute_to_syndicate(db, sid, target - current, "admin_equalize")`.
  - Returns `{target_capital, adjusted_count, syndicates}`.

## 3. Admin Bot UI (`bot/admin_handlers.py`)
- **Teams List (`adm:teams`):**
  - Adds button `⚖️ Вирівняти капітали всіх команд` (`adm:teams_eq`).
  - Submenu `adm:teams_eq` displays current min/max team capital and provides:
    - `📉 По найменшій команді (<min> FD)` (`adm:teams_eq_go:MIN`)
    - `📈 По найбільшій команді (<max> FD)` (`adm:teams_eq_go:MAX`)
    - `🎯 Ввести єдину суму в чат` (sets `pending_input[uid] = "adm:teams_eq_custom"`)
- **Team Details Card (`adm:team:<syn_id>`):**
  - Adds action row: `[➖ Зняти FD (adm:tm_bal:<syn_id>:sub), ➕ Додати FD (adm:tm_bal:<syn_id>:add)]`.
  - Clicking either opens a prompt with quick preset buttons (`100,000`, `250,000`, `500,000`, `1,000,000`, `2,000,000 FD`) via `adm:tm_bal_go:<syn_id>:<op>:<amount>` AND activates `pending_input[uid] = f"adm:tm_bal:{syn_id}:{op}"` so the admin can also type any custom integer directly into the chat.
- **Live Sync:**
  - Every balance adjustment triggers `await sync.broadcast_all_widgets()` and `await sync.broadcast_web_snapshot("balance_adjusted")`.
