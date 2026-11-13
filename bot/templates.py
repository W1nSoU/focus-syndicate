from __future__ import annotations

import gzip
import json
import zlib
from typing import Any

# Ultra-compact single-file HTML Widget for Telegram Bot API 10.4 (< 4KB gzipped, no <input>/<select>).
# Reads window.TelegramWidget.chatData, reacts to chatDataChanged, sends <=64-byte actions via TelegramWidget.request().
PLAYER_WIDGET_HTML = """<!doctype html><html><head><meta charset=utf-8><style>
*{box-sizing:border-box;margin:0;padding:0;font-family:system-ui,-apple-system,sans-serif}
body{background:#182533;color:#edf2f7;padding:10px;font-size:13px}
.top{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;color:#93a8be;font-size:12px}
.b{font-weight:700;color:#fff}
.card{background:#111b26;border:1px solid #26394d;border-radius:10px;padding:10px;margin-bottom:8px}
.g2{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-bottom:7px}
.g4{display:grid;grid-template-columns:repeat(4,1fr);gap:5px;margin-bottom:7px}
button{border:1px solid #2d4358;background:#213244;color:#e2ecf5;padding:8px 4px;border-radius:7px;font-weight:700;font-size:12px;cursor:pointer}
.sl{background:#0b4f44;border-color:#10b981;color:#6ee7b7}
.ss{background:#5c1922;border-color:#f23645;color:#fca5a5}
.sa{background:#2962ff;border-color:#60a5fa;color:#fff}
.go{width:100%;padding:10px;border:0;color:#fff;background:#089981;font-size:13px}
.red{background:#f23645}
.pnl{font-size:19px;font-weight:800;margin:4px 0}
.pos{color:#22c55e}.neg{color:#f23645}.mut{color:#8fa3b8;font-size:11px}
.lock{text-align:center;padding:22px 8px;border:1px dashed #f59e0b;border-radius:10px;background:#131e2a}
.row{display:flex;justify-content:space-between;padding:5px 7px;background:#162230;border-radius:6px;margin-top:4px;font-size:12px}
.msg{font-size:11px;color:#fbbf24;min-height:14px;margin-top:5px;text-align:center}
</style></head><body>
<div id=app></div><div id=msg class=msg></div>
<script>
var S={sd:'L',mg:'250000',lv:5,pick:null},D={},T=window.TelegramWidget;
function fmt(n){return Number(n||0).toLocaleString('en-US')}
function req(cmd){
  var m=document.getElementById('msg');m.textContent='...';
  try{
    var r=T&&T.request?T.request(cmd):null;
    if(r&&r.then)r.then(function(x){m.textContent=x||'';});
  }catch(e){m.textContent='Помилка';}
}
function pickRole(id,rl){req('role:'+id+':'+rl);S.pick=null;render();}
function render(){
  var a=document.getElementById('app'),p=D.p||'L';
  var h='<div class=top><span>'+((D.sn)?('🏢 '+D.sn+' ('+fmt(D.st)+')'):'👤 Без синдикату')+'</span><span>💵 <b class=b>'+fmt(D.w)+' FD</b></span></div>';
  if(p==='X'){
    a.innerHTML=h+'<div class=lock><div style=font-size:24px>⏳</div><div class=b style="margin:6px 0">Скоро почнуться торги</div><div class=mut>Усі дії в боті тимчасово заблоковані до команди ведучого.</div></div>';
    return;
  }
  if(p==='T'){
    var sp=D.sp||'Спікер',pr=Number(D.pr||1).toFixed(3),ps=D.pos;
    h+='<div class=top><span>🎤 <b class=b>'+sp+'</b></span><span>Ціна: <b class=b>'+pr+'</b></span></div>';
    if(D.me){
      h+='<div class=card><div class=b>Ваш Синдикат на сцені!</div><div class=mut>Торгувати на свій виступ заборонено. Отримуєте 2% роялті.</div></div>';
    }else if(ps){
      var pnl=ps[5],cl=pnl>=0?'pos':'neg',sgn=pnl>=0?'+':'';
      h+='<div class=card><div class=top><span>'+ps[0]+' x'+ps[2]+' · Вхід '+Number(ps[3]).toFixed(3)+'</span><span>Лікв '+Number(ps[4]).toFixed(3)+'</span></div>'
       +'<div class=mut>Маржа: '+fmt(ps[1])+' FD</div>'
       +'<div class="pnl '+cl+'">'+sgn+fmt(pnl)+' FD</div>'
       +'<button class="go red" onclick="req(\'close\')">Закрити угоду</button></div>';
    }else if(D.paused){
      h+='<div class=lock><div class=b>⏸ Графік на паузі</div><div class=mut>Очікуйте рішення ведучого</div></div>';
    }else{
      h+='<div class=card><div class=g2>'
       +'<button class="'+(S.sd==='L'?'sl':'')+'" onclick="S.sd=\'L\';render()">🟢 LONG</button>'
       +'<button class="'+(S.sd==='S'?'ss':'')+'" onclick="S.sd=\'S\';render()">🔴 SHORT</button></div>'
       +'<div class=mut>Маржа (ізольована):</div><div class=g4>'
       +['100000','250000','500000','ALL_IN'].map(function(v){var lb=v==='ALL_IN'?'ALL-IN':(v/1000)+'k';return '<button class="'+(S.mg===v?'sa':'')+'" onclick="S.mg=\''+v+'\';render()">'+lb+'</button>';}).join('')
       +'</div><div class=mut>Плече:</div><div class=g4>'
       +[1,3,5,10].map(function(l){return '<button class="'+(S.lv===l?'sa':'')+'" onclick="S.lv='+l+';render()">x'+l+'</button>';}).join('')
       +'</div><button class="go '+(S.sd==='S'?'red':'')+'" onclick="req(\'open:'+S.sd+':'+S.mg+':'+S.lv+'\')">Відкрити '+(S.sd==='L'?'LONG':'SHORT')+' · x'+S.lv+'</button></div>';
    }
    a.innerHTML=h;return;
  }
  if(p==='S'){
    h+='<div class=card><div class=b>⚡ Раунд 2: Синергія</div><div style="margin:6px 0">Ресурс столу: <b class=b>'+(D.res||'-')+'</b></div><div class=mut>Код для альянсу: <b class=b>'+(D.sc||'-')+'</b></div></div>'
     +'<div class=g2><button class=sa onclick="req(\'myqr\')">📷 Мій QR</button><button onclick="req(\'ally_ask\')">🤝 Ввести код</button></div>';
    a.innerHTML=h;return;
  }
  if(p==='D'){
    var dl=D.d||['A','B',0,''];
    h+='<div class=card><div class=b>🤝 Дуель: '+dl[0]+' vs '+dl[1]+'</div>';
    if(dl[2]){
      h+='<div class=mut style="margin:6px 0">Твій вибір: <b class=b>'+(dl[3]||'не зроблено')+'</b></div>'
       +'<div class=g2><button class=sl onclick="req(\'duel:SPLIT\')">🤝 ПОДІЛИТИ</button><button class=ss onclick="req(\'duel:STEAL\')">🥷 ЗАБРАТИ ВСЕ</button></div>';
    }else{
      h+='<div class=mut style="margin:6px 0">Polymarket (ставка 100k FD):</div><div class=g2>'
       +'<button onclick="req(\'pbet:BOTH_SPLIT:100000\')">50/50</button><button onclick="req(\'pbet:A_STEALS:100000\')">Кине '+dl[0]+'</button>'
       +'<button onclick="req(\'pbet:B_STEALS:100000\')">Кине '+dl[1]+'</button><button onclick="req(\'pbet:BOTH_STEAL:100000\')">Обидва кинуть</button></div>';
    }
    a.innerHTML=h+'</div>';return;
  }
  // LOBBY or FINALE -> Syndicate Hub
  if(!D.sn){
    h+='<div class=card><div class=b style="margin-bottom:6px">Створіть або оберіть Синдикат</div>'
     +'<div class=g2><button class=sa onclick="req(\'syn_new\')">➕ Створити</button><button onclick="req(\'syn_join\')">📷 Ввести код</button></div></div>';
  }else{
    h+='<div class=card><div class=top><span>Код столу: <b class=b>'+D.sc+'</b></span><span>Роль: <b class=b>'+D.rk+'</b></span></div>';
    (D.m||[]).forEach(function(u){
      h+='<div class=row><span>'+u[1]+' ('+u[2]+')</span>'+(D.ld?'<button style="padding:2px 6px;font-size:10px" onclick="S.pick='+u[0]+';render()">Роль</button>':'')+'</div>';
    });
    if(S.pick&&D.ld){
      h+='<div class=g4 style="margin-top:6px">'
       +['CEO','DIPLOMAT','ANALYST','MEMBER'].map(function(r){return '<button style="font-size:10px" onclick="pickRole('+S.pick+',\''+r+'\')">'+r+'</button>';}).join('')
       +'</div>';
    }
    h+='</div><div class=g2><button class=sa onclick="req(\'myqr\')">📷 QR лідера</button><button onclick="req(\'refresh\')">🔄 Оновити</button></div>';
  }
  a.innerHTML=h;
}
function load(){try{D=JSON.parse((T&&T.chatData)||'{}');}catch(e){D={};}render();}
if(T&&T.onEvent){T.onEvent('chatDataChanged',load);}
load();
if(T&&T.ready){T.ready();}
</script></body></html>"""


def get_widget_gzip_size() -> int:
    return len(gzip.compress(PLAYER_WIDGET_HTML.encode("utf-8"), compresslevel=9))


def get_widget_zlib_size() -> int:
    return len(zlib.compress(PLAYER_WIDGET_HTML.encode("utf-8"), level=9))


def build_player_chat_data(
    phase: str,
    player: dict[str, Any],
    syndicate: Optional[dict[str, Any]] = None,
    pitch: Optional[dict[str, Any]] = None,
    open_pos: Optional[dict[str, Any]] = None,
    live_pnl: int = 0,
    duel: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Builds <= 1024-byte compact JSON payload for TelegramWidget.chatData."""
    phase_map = {
        "LOBBY": "L",
        "PRE_MARKET_LOCK": "X",
        "TRADING": "T",
        "SYNERGY": "S",
        "DUEL": "D",
        "FINALE": "F",
    }
    p_code = phase_map.get(phase, "L")
    data: dict[str, Any] = {
        "p": p_code,
        "w": int(player["wallet"]),
        "rk": player.get("role", "MEMBER"),
    }
    if syndicate:
        is_leader = 1 if (syndicate["leader_tg_id"] == player["tg_id"] or player.get("role") == "CEO") else 0
        data["sn"] = syndicate["name"][:22]
        data["sc"] = syndicate["code_4"]
        data["st"] = int(syndicate.get("total_capital", 0))
        data["ld"] = is_leader
        if syndicate.get("resource_name"):
            data["res"] = syndicate["resource_name"][:20]
        if p_code in ("L", "F"):
            members = syndicate.get("members") or []
            data["m"] = [[m["tg_id"], m["full_name"][:14], m["role"][:4]] for m in members[:7]]

    if p_code == "T" and pitch:
        data["sp"] = f"{pitch['speaker_name'][:14]} · {pitch['syndicate_name'][:14]}"
        data["pr"] = round(float(pitch["current_price"]), 4)
        data["paused"] = 1 if pitch["status"] != "RUNNING" else 0
        data["me"] = 1 if player.get("syndicate_id") == pitch["syndicate_id"] else 0
        if open_pos:
            data["pos"] = [
                open_pos["side"],
                int(open_pos["margin"]),
                int(open_pos["leverage"]),
                round(float(open_pos["entry_price"]), 4),
                round(float(open_pos["liq_price"]), 4),
                int(live_pnl),
            ]

    if p_code == "D" and duel:
        is_duelist = player.get("syndicate_id") in (duel["syndicate_a"], duel["syndicate_b"]) and data.get("ld") == 1
        my_ch = ""
        if player.get("syndicate_id") == duel["syndicate_a"]:
            my_ch = duel.get("choice_a") or ""
        elif player.get("syndicate_id") == duel["syndicate_b"]:
            my_ch = duel.get("choice_b") or ""
        data["d"] = [
            duel.get("name_a", "A")[:14],
            duel.get("name_b", "B")[:14],
            1 if is_duelist else 0,
            my_ch,
        ]

    # Enforce strict <=1024 byte UTF-8 limit cleanly
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode("utf-8")) > 1024 and "m" in data:
        data["m"] = data["m"][:4]
    return data
