#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

mkdir -p .logs .pids

echo "⏹ Зупиняю попередні процеси Focus Syndicate та cloudflared..."
pkill -f "python main.py" 2>/dev/null || true
pkill -f "cloudflared tunnel.*127.0.0.1:800" 2>/dev/null || true
sleep 1.2

start_city() {
    local city_key="$1"
    local city_title="$2"
    local port="$3"
    local env_file="$4"

    echo "🚀 Запускаю [$city_title] на порту $port ($env_file)..."
    nohup caffeinate -dimsu ./venv/bin/python main.py --env-file "$env_file" > ".logs/bot_${city_key}.log" 2>&1 < /dev/null &
    echo $! > ".pids/bot_${city_key}.pid"

    nohup /opt/homebrew/bin/cloudflared tunnel --no-autoupdate --metrics 127.0.0.1:0 --url "http://127.0.0.1:${port}" > ".logs/tunnel_${city_key}.log" 2>&1 < /dev/null &
    echo $! > ".pids/tunnel_${city_key}.pid"
}

start_city "lviv"   "ЛЬВІВ (@focus_syndicate_bot)"        "8000" ".env.lviv"
start_city "kyiv"   "КИЇВ (@focus_syndicate_kyiv_bot)"    "8001" ".env.kyiv"
start_city "warsaw" "ВАРШАВА (@focus_syndicate_warsaw_bot)" "8002" ".env.warsaw"

echo "⏳ Очікую генерацію публічних посилань Cloudflare (близько 6 секунд)..."
for _ in {1..16}; do
    c1=$(grep -Eo 'https://[a-zA-Z0-9-]+\.trycloudflare\.com' .logs/tunnel_lviv.log 2>/dev/null | head -n 1 || true)
    c2=$(grep -Eo 'https://[a-zA-Z0-9-]+\.trycloudflare\.com' .logs/tunnel_kyiv.log 2>/dev/null | head -n 1 || true)
    c3=$(grep -Eo 'https://[a-zA-Z0-9-]+\.trycloudflare\.com' .logs/tunnel_warsaw.log 2>/dev/null | head -n 1 || true)
    if [[ -n "$c1" && -n "$c2" && -n "$c3" ]]; then
        break
    fi
    sleep 0.6
done

URL_LVIV=$(grep -Eo 'https://[a-zA-Z0-9-]+\.trycloudflare\.com' .logs/tunnel_lviv.log 2>/dev/null | head -n 1 || echo "http://localhost:8000")
URL_KYIV=$(grep -Eo 'https://[a-zA-Z0-9-]+\.trycloudflare\.com' .logs/tunnel_kyiv.log 2>/dev/null | head -n 1 || echo "http://localhost:8001")
URL_WARSAW=$(grep -Eo 'https://[a-zA-Z0-9-]+\.trycloudflare\.com' .logs/tunnel_warsaw.log 2>/dev/null | head -n 1 || echo "http://localhost:8002")

cat <<EOF | tee CITIES_LINKS.txt

======================================================================
🔥 FOCUS SYNDICATE — УСІ 3 МІСТА ЗАПУЩЕНО!
======================================================================

1️⃣ ЛЬВІВ — Бот: @focus_syndicate_bot (Локальний порт: 8000)
   • Локальне табло (на твоєму Mac): http://localhost:8000/board
   • Локальний пульт:                http://localhost:8000/admin
   • Публічне табло (Cloudflare):    ${URL_LVIV}/board
   • Публічний пульт (Cloudflare):   ${URL_LVIV}/admin

2️⃣ КИЇВ — Бот: @focus_syndicate_kyiv_bot (Адмін: @elblago)
   • Табло для проектора в залі:     ${URL_KYIV}/board
   • Веб-пульт режисера:             ${URL_KYIV}/admin
   (Локально на твоєму Mac: http://localhost:8001/admin)

3️⃣ ВАРШАВА — Бот: @focus_syndicate_warsaw_bot (Адмін: 1331636228)
   • Табло для проектора в залі:     ${URL_WARSAW}/board
   • Веб-пульт режисера:             ${URL_WARSAW}/admin
   (Локально на твоєму Mac: http://localhost:8002/admin)

======================================================================
Ці посилання також збережено у файл: CITIES_LINKS.txt
Щоб зупинити всі 3 міста: ./stop_all_cities.sh
======================================================================
EOF
