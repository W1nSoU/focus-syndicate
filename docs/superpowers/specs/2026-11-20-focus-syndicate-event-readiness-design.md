# Дизайн-специфікація: FOCUS SYNDICATE — Оновлення перед івентом 28 листопада

**Дата:** 2026-11-20  
**Репозиторій:** `/Users/daniildusinskij/All/Dev/Focus_Syndicate`

---

## 1. Нові ролі: Помічник дипломата та Бухгалтер
- `VALID_ROLES = ("CEO", "DIPLOMAT", "DIPLOMAT_ASSISTANT", "ANALYST", "ACCOUNTANT", "MEMBER")`
- `ROLE_LABELS_UA`:
  - `CEO`: `👑 СЕО`
  - `DIPLOMAT`: `🕊 Дипломат`
  - `DIPLOMAT_ASSISTANT`: `🤝 Помічник дипломата`
  - `ANALYST`: `📊 Аналітик`
  - `ACCOUNTANT`: `🧮 Бухгалтер`
  - `MEMBER`: `👤 Учасник`
- Усі спеціалізовані ролі (`CEO`, `DIPLOMAT`, `DIPLOMAT_ASSISTANT`, `ANALYST`, `ACCOUNTANT`) унікальні в межах команди (по 1 на Синдикат).
- **Помічник дипломата (`DIPLOMAT_ASSISTANT`):**
  - Може відкривати/показувати QR Синергії та сканувати QR / вводити код партнера на Етапі 2 (`request_synergy`, `connect_synergy`, `cb_synergy_view`, `cb_synergy_qr`).
  - Є запасним спікером команди на Етапі 1 (`DIPLOMAT -> DIPLOMAT_ASSISTANT -> CEO`).
- **Бухгалтер (`ACCOUNTANT`):**
  - У меню «Команда» для `ACCOUNTANT` і `CEO` доступна кнопка `🧮 Фінансовий звіт команди` (`pl:ledger`), яка показує `game.get_syndicate_ledger_summary(syndicate_id)` (поточний капітал, підсумки за категоріями транзакцій та останні 12 записів `ledger`).

## 2. Повна ізоляція Адміністратора від торгів
- При `/start` адміна (`tg_id in settings.admin_tg_ids`) НЕ викликається `game.ensure_player(...)`.
- `MarketEngine` приймає `admin_tg_ids: set[int]` і жорстко забороняє `open_position` / `close_position` для адмінів (`ValueError("Адміністратор не бере участі в торгах")`), а також виключає адмінів із `player_summaries` у `stop_pitch_trading`.
- `GameSyncHub` приймає `admin_tg_ids: set[int]` і пропускає адмінів у `broadcast_trading_started`, `broadcast_trading_closed`, `broadcast_all_menus`, `broadcast_all_widgets`, `push_open_positions_pnl` та веб-зрізах (`players_count`, `top_players`).
- `build_full_snapshot` у `web/app.py` також виключає `admin_tg_ids` із публічного `players_count` та `top_players`.

## 3. Гарантована доставка `Split or Steal`
- `GameEngine.confirm_start_duel` повертає актуальні `ceo_a_tg_id` та `ceo_b_tg_id` (поточний `role = 'CEO'` з fallback на `leader_tg_id`), а не застарілі `leader_a`/`leader_b`.
- `GameEngine.get_active_duel_for_ceo(tg_id)` та `get_active_duel_details()` повертають активну дуель для показу кнопки в меню гравця та відновлення монітора адміна.
- В `bot/admin_handlers.py` додано `_deliver_duel_buttons(bot, duel)` з 2 ретраями (`TelegramRetryAfter` / тимчасові збої), логуванням помилок та відображенням статусу доставки кожному СЕО прямо на екрані моніторингу дуелі + кнопка `🔁 Надіслати кнопки СЕО ще раз` (`adm:s3:duel_resend:{duel_id}`).
- У меню Етапу 3 додано кнопку `🎭 Відкрити активну дуель` (`adm:s3:duel_mon`), якщо є активна дуель (`PREPARED`/`BETTING`).
- Під час `broadcast_trading_started` для дуелі (`is_duel=True`) не відправляємо картку торгів обом СЕО-дуелянтам, щоб не перебивати їхні кнопки `Split or Steal`.
- У головному меню гравця (`pl:menu`) для обох СЕО активної дуелі, які ще не зробили вибір, зʼявляється кнопка `⚖️ Зробити вибір (Split or Steal)` (`pl:duel_open:{duel_id}`).
- Після розкриття дуелі (автоматичного або примусового) результат надсилається обом командам-учасницям і в зал.

## 4. Повне очищення гри перед стартом
- `Database.reset_all()` очищує всі таблиці + `DELETE FROM sqlite_sequence` (скидає автоінкремент ID на 1), переводить `is_active = 0`, `stage = 0`, `phase = 'OFFLINE'`, `board_mode = 'OFFLINE'`.
- В `bot/admin_handlers.py` додано `_perform_full_reset()` (очищає БД, таймери, `_ADMIN_DUEL_PICKS`, `_ADMIN_TEMP_CRISIS`, `ADMIN_DUEL_MONITORS`, `pending_input`, `sync._last_trade_render`, `sync._selected_stake`, `sync._selected_leverage`, `sync._retry_until`) та кнопку `🧹 Очистити гру` на головному екрані адміна і в «Налаштуваннях» з підтвердженням («🧹 Очистити і чекати старт» або «🚀 Очистити й відкрити Етап 0 (QR)»).
- В `web/app.py` додано endpoint `POST /api/admin/reset`.

## 5. Критичні фікси аудиту + перемикач плеча `x1 / x3 / x5`
- `main.py`: заміна мутації frozen dataclass `settings.bot_username = ...` на `dataclasses.replace(settings, bot_username=...)`.
- `engine/market.py`: 2% роялті команді спікера нараховується максимум 1 раз за пітч з кожного `tg_id` (закриває експлойт відкриття/закриття для фарму FD).
- `bot/sync.py`: семафор `asyncio.Semaphore(15)` + `0.04s` пауза та ретрай при `TelegramRetryAfter` у масових розсилках (надійно для 45+ учасників).
- `bot/sync.py` + `bot/handlers.py`: рядок перемикання плеча `[ x1 | x3 | ✅ x5 ]` (`pl:lev:1/3/5`, за замовчуванням `x5`) у картці торгів + явне відображення обраного плеча в тексті.
- `bot/admin_handlers.py`: у Headhunting на кроці вибору покупця команди поза Топ-3 позначені `✅`, а команди з Топ-3 — `🔒 Топ-3`.
