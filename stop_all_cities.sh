#!/usr/bin/env bash
pkill -f "python main.py" 2>/dev/null || true
pkill -f "cloudflared tunnel.*127.0.0.1:800" 2>/dev/null || true
echo "⏹ Усі 3 боти та тунелі cloudflared зупинено."
