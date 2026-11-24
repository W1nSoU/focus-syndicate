# Implementation Plan: Order Book, Market Maker & Strict Zero-Sum Economy

**Дата:** 2026-11-24  
**Специфікація:** `docs/superpowers/specs/2026-11-24-orderbook-zerosum-market-design.md`

---

## Крок 1: Ядро Біржового Стакана (`engine/orderbook.py`)
- Реалізувати `OrderBookEngine`:
  - Цілочисельна індексація тіків `tick_idx = round(price / 0.005)`, діапазон `[0.050 .. 20.000]`.
  - Старт з `START_PRICE = 1.000` (`best_bid = 0.995`, `best_ask = 1.005`, спред 2 тіки = `0.010`).
  - Прогресивна драбина ліквідності Маркет-Мейкера (`350k`, `650k`, `1.2M`, `2.0M` FD номіналу залежно від відстані від спреду).
  - `execute_market_order(action: Literal["BUY", "SELL"], notional_fd: float) -> OrderFill`: обчислює точну VWAP `exec_price`, оновлює `best_bid_tick`, `best_ask_tick`, `mid_price` і зберігає залишки частково викуплених рівнів.
  - `simulate_market_exit(side: Literal["LONG", "SHORT"], notional_fd: float) -> float`: повертає очікувану ціну закриття об поточний стакан без мутації стану.
  - `force_price_jump(factor: float)` для сумісності з аварійним `trigger_margin_call`.
  - `get_snapshot(open_positions: list[dict], levels: int = 8) -> dict`: будує масиви `asks` та `bids` із агрегацією `liq_volume` для кожної цінової полиці.

## Крок 2: Схема БД та Zero-Sum `MarketEngine` (`db/sqlite.py`, `engine/market.py`)
- У `db/sqlite.py`:
  - Міграція колонок `escrow_pool INTEGER NOT NULL DEFAULT 0`, `net_margin_in INTEGER NOT NULL DEFAULT 0` у `pitch_sessions`.
  - Міграція колонки `net_margin INTEGER NOT NULL DEFAULT 0` у `positions`.
- У `engine/market.py`:
  - Оновити константи: `ALLOWED_LEVERAGES = (1, 3, 5)`, `MIN_HOLD_SECONDS = 3.0`, `MAX_ORDER_MARGIN = 5_000_000`, `MAX_WALLET_CAP = 10_000_000_000`.
  - Кешування активних книг `self._books: dict[int, OrderBookEngine]` із прозорою реконструкцією `_get_or_rebuild_book(db, pitch)` при холодному старті.
  - `open_position`:
    - Списання `margin` (з обмеженням `MAX_ORDER_MARGIN`).
    - Утримання 2% роялті спікеру **з самої маржі** (`net_margin = margin - royalty`), поповнення `escrow_pool += net_margin`.
    - Виконання ринкового ордера в `OrderBookEngine` -> чесна `entry_price` після проковзування.
    - Перевірка та каскадне виконання ліквідацій протилежних позицій (ліквідовані позиції штовхають стакан далі, їхня `net_margin` залишається в `escrow_pool`).
  - `close_position`:
    - Перевірка `MIN_HOLD_SECONDS` (з параметром `enforce_hold: bool = True`).
    - Виконання зустрічного ордера в стакан -> чесна `exit_price`.
    - Обмеження виплати живим пулом `payout = min(desired_payout, escrow_pool)` та `wallet = min(MAX_WALLET_CAP, wallet + payout)`.
    - Запис фактичного `pnl = payout - margin`.
  - `stop_pitch_trading`:
    - Пропорційний Zero-Sum кліринг відкритих позицій за розрахунковою ціною масового виходу в стакан строго в межах залишку `R = escrow_pool` (механіка *Exit Liquidity* для одностороннього натовпу).
  - `tick_second`:
    - Прибрати випадкове блукання ціни стакана і випадкові ліквідації; малювати візуальне мікро-дихання свічки строго всередині поточного спреду `[best_bid .. best_ask]`.
  - Додати `estimate_position_pnl(pitch_id, pos) -> tuple[int, float]` та `get_active_orderbook_snapshot()`.

## Крок 3: Telegram-Бот, Віджет та Адмінка (`bot/sync.py`, `bot/handlers.py`, `bot/templates.py`, `bot/admin_handlers.py`)
- У `bot/templates.py`: замінити `[1,3,5,10]` на `[1,3,5]` у HTML-віджеті (зберегти розмір zlib `< 4 KB`).
- У `bot/sync.py`: використовувати `market.estimate_position_pnl` для чесного відображення поточного PnL з урахуванням стакана та вхідної комісії; додати відображення оціночної ціни закриття.
- У `bot/admin_handlers.py`: прибрати кнопки `MC ↑ / MC ↓` з живого таймера пітчу та винести `Margin Call` у підменю `⚠️ Аварійні інструменти` (`adm:tr_emerg`) в `adm:trading`.

## Крок 4: Живий Стакан на Проекторі (`web/app.py`, `web/static/board.html`, `web/static/screen.html`)
- У `web/app.py`: додати `"orderbook"` у `build_full_snapshot`.
- У `web/static/board.html` та `web/static/screen.html`:
  - Додати праву бічну панель `Order Book` (8 рівнів Ask, центральний блок ціни/спреду/пулу та шкали LONG vs SHORT, 8 рівнів Bid).
  - Реалізувати горизонтальні бари обсягу та підсвічування маркерів ліквідацій `💥 LIQ`.

## Крок 5: Автотести та Перевірка (`tests/test_orderbook_zerosum.py` + існуючі тести)
- Оновити існуючі тести, де фігурувало `leverage=10` або закриття на 0-й секунді без очікування холду.
- Створити `tests/test_orderbook_zerosum.py` для перевірки всіх 6 інваріантів специфікації.
- Прогнати повний `pytest` до 100% зеленого результату.
