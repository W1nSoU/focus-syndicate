from __future__ import annotations

import gzip
import json
import zlib
from typing import Any

# Native Bot API 10.4 HTML Widget (< 4KB zlib level=9, Profile 1 compliant, light-dark theme).
# Supports interactive taps via TelegramWidget.request() + chat input fallback for numbers & codes.
PLAYER_WIDGET_HTML = """<!doctype html><html><head><meta charset=utf-8><style>
:root{color-scheme:light dark;--bg:light-dark(#eef2f7,#121c28);--c:light-dark(#fff,#1a2736);--b:light-dark(#dde3ec,#283b50);--t:light-dark(#131722,#edf2f7);--m:light-dark(#64748b,#94a3b8);--u:light-dark(#f4f6fa,#223447)}
*{box-sizing:border-box;margin:0;padding:0;font-family:system-ui,sans-serif}
body{background:var(--bg);color:var(--t);padding:8px;font-size:13px}
.hero{border-radius:14px;padding:10px;background:var(--bg);border:1px solid var(--b)}
.top{display:flex;justify-content:space-between;align-items:center;gap:6px;margin-bottom:8px}
.pill{display:inline-flex;align-items:center;gap:5px;padding:4px 9px;border-radius:999px;font-size:11px;font-weight:700;background:var(--c)}
.dot{width:7px;height:7px;border-radius:50%;background:#089981;animation:pu 1.4s infinite}
.dot.r{background:#f23645}.dot.a{background:#f59e0b}
@keyframes pu{0%,100%{opacity:1}50%{opacity:.4}}
.bal{font-weight:800;font-variant-numeric:tabular-nums;font-size:12px;color:#089981}
canvas{display:block;width:100%;height:64px;margin-bottom:6px;border-radius:10px}
.card{background:var(--c);border:1px solid var(--b);border-radius:14px;padding:11px}
.hdr{display:flex;align-items:center;gap:9px;margin-bottom:8px}
.av{width:32px;height:32px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-weight:800;color:#fff;background:#f59e0b;flex-shrink:0}
.t1{font-weight:800;font-size:14px}.mut{color:var(--m);font-size:11px}
.pr{margin-left:auto;text-align:right;font-variant-numeric:tabular-nums}
.g2{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-bottom:7px}
.g3{display:grid;grid-template-columns:repeat(3,1fr);gap:5px;margin-bottom:7px}
.g4{display:grid;grid-template-columns:repeat(4,1fr);gap:5px;margin-bottom:7px}
.g5{display:grid;grid-template-columns:repeat(5,1fr);gap:4px;margin-bottom:7px}
button{border:1px solid var(--b);background:var(--u);color:var(--t);padding:8px 4px;border-radius:9px;font-weight:700;font-size:12px;cursor:pointer}
.sl,.go{background:#089981;border-color:#089981;color:#fff}.ss,.red{background:#f23645;border-color:#f23645;color:#fff}.sa{background:#2962ff;border-color:#2962ff;color:#fff}
.go{width:100%;padding:10px;border:0;font-size:13px;border-radius:10px}
.pnl{font-size:21px;font-weight:800;margin:4px 0;font-variant-numeric:tabular-nums}.pos{color:#089981}.neg{color:#f23645}
.row{display:flex;justify-content:space-between;align-items:center;padding:5px 8px;background:var(--u);border-radius:8px;margin-top:4px;font-size:12px}
.steps{display:grid;grid-template-columns:repeat(4,1fr);gap:4px;margin-top:9px}
.st{text-align:center;font-size:10px;color:var(--m)}.bar{height:4px;border-radius:99px;background:var(--b);margin-bottom:3px}
.st.on .bar{background:#089981}.st.cur .bar{background:#2962ff}.st.cur{color:var(--t);font-weight:700}
.lock{text-align:center;padding:16px 8px;border:1px dashed #f59e0b;border-radius:12px}
.msg{font-size:11px;color:#d97706;min-height:14px;margin-top:5px;text-align:center;font-weight:600}
</style></head><body>
<div class=hero><div id=app></div><div id=msg class=msg></div></div>
<script>
var S={sd:'L',mg:'250000',lv:5,pick:null},D={},H=[],T=window.TelegramWidget;
function fmt(n){return Number(n||0).toLocaleString('en-US')}
function req(cmd){var m=document.getElementById('msg');m.textContent='...';try{var r=T&&T.request?T.request(cmd):null;if(r&&r.then)r.then(function(x){m.textContent=x||'';});}catch(e){m.textContent='Помилка';}}
function pickRole(id,rl){req('role:'+id+':'+rl);S.pick=null;render();}
function steps(p){var k={L:0,X:1,T:1,S:2,D:3,F:4}[p]||0;return '<div class=steps>'+['Лобі','Торги','Синергія','Дуель'].map(function(n,i){return '<div class="st '+(i<k?'on':(i===k?'cur':''))+'"><div class=bar></div>'+n+'</div>';}).join('')+'</div>';}
function draw(){var cv=document.getElementById('cv');if(!cv||!cv.getContext||H.length<2)return;var ctx=cv.getContext('2d'),w=cv.width=cv.clientWidth||300,h=cv.height=64,mn=Math.min.apply(null,H),mx=Math.max.apply(null,H),sp=(mx-mn)||.02;mn-=sp*.2;mx+=sp*.2;var c=H[H.length-1]>=H[0]?'#089981':'#f23645';ctx.clearRect(0,0,w,h);ctx.beginPath();H.forEach(function(v,i){var x=8+(w-16)*(i/(H.length-1)),y=h-8-((v-mn)/(mx-mn))*(h-16);i?ctx.lineTo(x,y):ctx.moveTo(x,y);});ctx.strokeStyle=c;ctx.lineWidth=2.5;ctx.stroke();ctx.beginPath();ctx.arc(w-8,h-8-((H[H.length-1]-mn)/(mx-mn))*(h-16),4,0,6.28);ctx.fillStyle=c;ctx.fill();}
function render(){
  var a=document.getElementById('app'),p=D.p||'L';
  var lt=p==='X'?'Очікування':(p==='T'?(D.paused?'Пауза':'Live · '+Number(D.pr||1).toFixed(3)):(D.sn||'Фокус Синдикат'));
  var dc=p==='X'?'a':(D.paused?'r':'');
  var h='<div class=top><span class=pill><span class="dot '+dc+'"></span>'+lt+'</span><span class=bal>'+fmt(D.w)+' FD</span></div>';
  if(p==='X'){a.innerHTML=h+'<div class=card><div class=lock><div style=font-size:20px>⏳</div><div class=t1>Скоро почнуться торги</div><div class=mut>Дії заблоковані до команди ведучого.</div></div>'+steps(p)+'</div>';return;}
  if(p==='T'){
    var sp=D.sp||'Спікер',pr=Number(D.pr||1).toFixed(3),ps=D.pos,npr=Number(D.pr||1);
    if(!H.length||Math.abs(H[H.length-1]-npr)>1e-4){H.push(npr);if(H.length>28)H.shift();}
    h+='<canvas id=cv></canvas><div class=card><div class=hdr><div class=av>'+sp[0]+'</div><div><div class=t1>'+sp+'</div><div class=mut>'+(D.sn||'Трейдер')+'</div></div><div class=pr><div class=t1>'+pr+'</div><div class=mut>FD</div></div></div>';
    if(D.me){h+='<div class=mut>Ваш Синдикат на сцені — 2% роялті з угод.</div>';}
    else if(ps){var pnl=ps[5];h+='<div class=row><span>'+ps[0]+' x'+ps[2]+' · '+Number(ps[3]).toFixed(3)+'</span><span>Лікв '+Number(ps[4]).toFixed(3)+'</span></div><div class="pnl '+(pnl>=0?'pos':'neg')+'">'+(pnl>=0?'+':'')+fmt(pnl)+' FD</div><div class=mut style=margin-bottom:8px>Маржа: '+fmt(ps[1])+' FD</div><button class="go red" onclick="req(\'close\')">Закрити угоду</button>';}
    else if(D.paused){h+='<div class=lock><div class=t1>⏸ Графік на паузі</div></div>';}
    else{
      h+='<div class=g2><button class="'+(S.sd==='L'?'sl':'')+'" onclick="S.sd=\'L\';render()">🟢 LONG</button><button class="'+(S.sd==='S'?'ss':'')+'" onclick="S.sd=\'S\';render()">🔴 SHORT</button></div><div class=g5>'
       +['100000','250000','500000','ALL_IN'].map(function(v){return '<button class="'+(S.mg===v?'sa':'')+'" onclick="S.mg=\''+v+'\';render()">'+(v==='ALL_IN'?'ALL':(v/1000)+'k')+'</button>';}).join('')
       +'<button onclick="req(\'ask_amt:'+S.sd+':'+S.lv+'\')">✏️</button></div><div class=g3>'
       +[1,3,5].map(function(l){return '<button class="'+(S.lv===l?'sa':'')+'" onclick="S.lv='+l+';render()">x'+l+'</button>';}).join('')
       +'</div><button class="go '+(S.sd==='S'?'red':'')+'" onclick="req(\'open:'+S.sd+':'+S.mg+':'+S.lv+'\')">Відкрити '+(S.sd==='L'?'LONG':'SHORT')+' · x'+S.lv+'</button>';
    }
    a.innerHTML=h+steps(p)+'</div>';setTimeout(draw,0);return;
  }
  if(p==='S'){a.innerHTML=h+'<div class=card><div class=t1>⚡ Синергія</div><div style=margin:5px 0>Ресурс: <b>'+(D.res||'-')+'</b> · Код: <b>'+(D.sc||'-')+'</b></div><div class=g2><button class=sa onclick="req(\'myqr\')">📷 Мій QR</button><button onclick="req(\'ally_ask\')">🤝 Ввести код</button></div>'+steps(p)+'</div>';return;}
  if(p==='D'){var dl=D.d||['A','B',0,''];a.innerHTML=h+'<div class=card><div class=t1 style=margin-bottom:6px>🤝 '+dl[0]+' vs '+dl[1]+'</div>'+(dl[2]?'<div class=mut style=margin-bottom:6px>Вибір: <b>'+(dl[3]||'—')+'</b></div><div class=g2><button class=sl onclick="req(\'duel:SPLIT\')">🤝 ПОДІЛИТИ</button><button class=ss onclick="req(\'duel:STEAL\')">🥷 ЗАБРАТИ</button></div>':'<div class=g2><button onclick="req(\'pbet:BOTH_SPLIT:100000\')">50/50</button><button onclick="req(\'pbet:A_STEALS:100000\')">Кине '+dl[0]+'</button><button onclick="req(\'pbet:B_STEALS:100000\')">Кине '+dl[1]+'</button><button onclick="req(\'pbet:BOTH_STEAL:100000\')">Обидва</button></div>')+steps(p)+'</div>';return;}
  if(!D.sn){a.innerHTML=h+'<div class=card><div class=hdr><div class=av style=background:#2962ff>FS</div><div><div class=t1>Синдикат</div><div class=mut>Створіть або введіть код</div></div></div><div class=g2><button class=sa onclick="req(\'syn_new\')">➕ Створити</button><button onclick="req(\'syn_join\')">🔑 Код</button></div>'+steps(p)+'</div>';}
  else{
    h+='<div class=card><div class=hdr><div class=av>'+D.sn[0]+'</div><div><div class=t1>'+D.sn+' ('+fmt(D.st)+')</div><div class=mut>Код: <b>'+D.sc+'</b> · '+D.rk+'</div></div></div>';
    (D.m||[]).forEach(function(u){h+='<div class=row><span>'+u[1]+' ('+u[2]+')</span>'+(D.ld?'<button style="padding:2px 6px;font-size:10px" onclick="S.pick='+u[0]+';render()">Роль</button>':'')+'</div>';});
    if(S.pick&&D.ld){h+='<div class=g4 style=margin-top:6px>'+['CEO','DIPLOMAT','ANALYST','MEMBER'].map(function(r){return '<button style=font-size:10px onclick="pickRole('+S.pick+',\''+r+'\')">'+r+'</button>';}).join('')+'</div>';}
    a.innerHTML=h+'<div class=g2 style=margin-top:8px><button class=sa onclick="req(\'myqr\')">📷 QR</button><button onclick="req(\'refresh\')">🔄 Оновити</button></div>'+steps(p)+'</div>';
  }
}
function load(){try{D=JSON.parse((T&&T.chatData)||'{}');}catch(e){D={};}render();}
if(T&&T.onEvent){T.onEvent('chatDataChanged',load);}
load();if(T&&T.ready){T.ready();}
</script></body></html>"""


def get_widget_gzip_size() -> int:
    return len(gzip.compress(PLAYER_WIDGET_HTML.encode("utf-8"), compresslevel=9))


def get_widget_zlib_size() -> int:
    return len(zlib.compress(PLAYER_WIDGET_HTML.encode("utf-8"), level=9))


def build_player_chat_data(
    phase: str,
    player: dict[str, Any],
    syndicate: dict[str, Any] | None = None,
    pitch: dict[str, Any] | None = None,
    open_pos: dict[str, Any] | None = None,
    live_pnl: int = 0,
    duel: dict[str, Any] | None = None,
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

    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode("utf-8")) > 1024 and "m" in data:
        data["m"] = data["m"][:4]
    return data
