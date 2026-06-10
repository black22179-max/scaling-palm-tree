"""
RemoteDesk Relay Server — Para desplegar en Render.com
Hace de intermediario entre los PCs (agentes) y la web de control
"""

from flask import Flask, render_template_string, request, jsonify, Response
from flask_socketio import SocketIO, emit, join_room, leave_room
import os, json, time, secrets

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", secrets.token_hex(16))
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading",
                    ping_timeout=60, ping_interval=25,
                    max_http_buffer_size=10 * 1024 * 1024)

# ── Contraseña de acceso al panel ─────────────────────────────────────────────
# Ponla como variable de entorno en Render: PANEL_PASSWORD
PANEL_PASSWORD = os.environ.get("PANEL_PASSWORD", "remotedesk2024")

# ── Estado de dispositivos conectados ─────────────────────────────────────────
devices = {}  # { device_name: { sid, name, platform, connected_at, viewers: [] } }
sid_to_device = {}  # { sid: device_name }
viewer_sessions = {}  # { sid: { token, viewing_device } }

def valid_token(req):
    token = req.cookies.get("rd_token") or req.args.get("token") or \
            req.headers.get("X-Token")
    return token == app.config.get("PANEL_TOKEN", "")

# ── Auth ──────────────────────────────────────────────────────────────────────
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        pwd = request.form.get("password", "")
        if pwd == PANEL_PASSWORD:
            token = secrets.token_urlsafe(32)
            app.config["PANEL_TOKEN"] = token
            from flask import make_response, redirect
            resp = make_response(redirect("/"))
            resp.set_cookie("rd_token", token, max_age=86400 * 30, httponly=True, samesite="Lax")
            return resp
        return render_template_string(LOGIN_HTML, error=True)
    return render_template_string(LOGIN_HTML, error=False)

@app.route("/logout")
def logout():
    from flask import make_response, redirect
    resp = make_response(redirect("/login"))
    resp.delete_cookie("rd_token")
    return resp

@app.route("/")
def index():
    from flask import redirect
    if not valid_token(request):
        return redirect("/login")
    return render_template_string(PANEL_HTML)

@app.route("/api/devices")
def api_devices():
    if not valid_token(request):
        return jsonify(error="unauthorized"), 401
    result = []
    for name, d in devices.items():
        result.append({
            "name": name,
            "platform": d.get("platform", "windows"),
            "connected_at": d.get("connected_at", 0),
            "online": True
        })
    return jsonify(devices=result)

# ── SocketIO ──────────────────────────────────────────────────────────────────
@socketio.on("connect")
def on_connect():
    pass

@socketio.on("disconnect")
def on_disconnect():
    sid = request.sid
    # Era un dispositivo
    if sid in sid_to_device:
        name = sid_to_device.pop(sid)
        if name in devices:
            # Notificar a viewers que el dispositivo se desconectó
            for vsid in devices[name].get("viewers", []):
                emit("device_disconnected", {"name": name}, room=vsid)
            del devices[name]
        emit("device_list", list(devices.keys()), broadcast=True)
    # Era un viewer
    if sid in viewer_sessions:
        viewing = viewer_sessions[sid].get("viewing_device")
        if viewing and viewing in devices:
            viewers = devices[viewing].get("viewers", [])
            if sid in viewers:
                viewers.remove(sid)
        del viewer_sessions[sid]

@socketio.on("register_device")
def on_register_device(data):
    """Un agente (PC) se registra"""
    sid = request.sid
    name = data.get("name", f"PC-{sid[:6]}")
    platform = data.get("platform", "windows")
    devices[name] = {
        "sid": sid,
        "name": name,
        "platform": platform,
        "connected_at": time.time(),
        "viewers": []
    }
    sid_to_device[sid] = name
    join_room(f"device_{name}")
    # Notificar a todos los viewers del nuevo dispositivo
    emit("device_list", list(devices.keys()), broadcast=True)
    print(f"[+] Dispositivo conectado: {name} ({platform})")

@socketio.on("viewer_auth")
def on_viewer_auth(data):
    """Un viewer (navegador) se autentica"""
    token = data.get("token", "")
    if token != app.config.get("PANEL_TOKEN", ""):
        emit("auth_result", {"ok": False})
        return
    viewer_sessions[request.sid] = {"token": token, "viewing_device": None}
    emit("auth_result", {"ok": True})
    emit("device_list", list(devices.keys()))

@socketio.on("viewer_connect_device")
def on_viewer_connect(data):
    """Un viewer quiere controlar un dispositivo"""
    sid = request.sid
    if sid not in viewer_sessions:
        emit("error", {"msg": "No autenticado"})
        return
    device_name = data.get("device")
    if device_name not in devices:
        emit("error", {"msg": "Dispositivo no encontrado"})
        return
    # Desconectar del dispositivo anterior
    old_device = viewer_sessions[sid].get("viewing_device")
    if old_device and old_device in devices:
        viewers = devices[old_device].get("viewers", [])
        if sid in viewers:
            viewers.remove(sid)
        # Parar stream del dispositivo anterior si no hay más viewers
        if not viewers:
            device_sid = devices[old_device]["sid"]
            emit("stream_stop", {}, room=device_sid)
    # Conectar al nuevo dispositivo
    viewer_sessions[sid]["viewing_device"] = device_name
    devices[device_name]["viewers"].append(sid)
    join_room(f"viewer_{device_name}")
    # Arrancar stream en el dispositivo
    device_sid = devices[device_name]["sid"]
    emit("stream_start", {}, room=device_sid)
    emit("connected_to_device", {"name": device_name})
    print(f"[>] Viewer {sid[:6]} conectado a {device_name}")

@socketio.on("viewer_disconnect_device")
def on_viewer_disconnect_device(data):
    sid = request.sid
    if sid not in viewer_sessions:
        return
    device_name = viewer_sessions[sid].get("viewing_device")
    if not device_name or device_name not in devices:
        return
    viewers = devices[device_name].get("viewers", [])
    if sid in viewers:
        viewers.remove(sid)
    if not viewers:
        device_sid = devices[device_name]["sid"]
        emit("stream_stop", {}, room=device_sid)
    viewer_sessions[sid]["viewing_device"] = None

@socketio.on("frame_from_device")
def on_frame(data):
    """El dispositivo envía un frame, lo retransmitimos a sus viewers"""
    sid = request.sid
    if sid not in sid_to_device:
        return
    device_name = sid_to_device[sid]
    if device_name not in devices:
        return
    viewers = devices[device_name].get("viewers", [])
    for vsid in viewers:
        emit("frame", data, room=vsid)

@socketio.on("viewer_cmd")
def on_viewer_cmd(data):
    """El viewer manda un comando al dispositivo"""
    sid = request.sid
    if sid not in viewer_sessions:
        return
    device_name = viewer_sessions[sid].get("viewing_device")
    if not device_name or device_name not in devices:
        return
    device_sid = devices[device_name]["sid"]
    emit("cmd", data, room=device_sid)

# ── HTML Login ─────────────────────────────────────────────────────────────────
LOGIN_HTML = """<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>RemoteDesk — Acceso</title>
<link href="https://fonts.googleapis.com/css2?family=Fraunces:wght@400;700&family=DM+Sans:wght@400;600&display=swap" rel="stylesheet">
<style>
*{margin:0;padding:0;box-sizing:border-box;}
body{min-height:100vh;background:#faf9f6;display:flex;align-items:center;justify-content:center;font-family:'DM Sans',sans-serif;}
.card{background:#fff;border:1.5px solid #e0dbd2;border-radius:20px;padding:44px 36px;width:90%;max-width:380px;box-shadow:0 8px 32px rgba(0,0,0,.07);}
h1{font-family:'Fraunces',serif;font-size:30px;color:#1a2e1e;margin-bottom:6px;}
h1 span{color:#2d6a4f;}
.sub{font-size:13px;color:#7a7a6e;margin-bottom:30px;}
label{font-size:12px;font-weight:600;color:#3a3a32;letter-spacing:.5px;display:block;margin-bottom:7px;}
input{width:100%;padding:14px 16px;border:1.5px solid #ddd8d0;border-radius:12px;font-size:15px;font-family:'DM Sans',sans-serif;outline:none;background:#faf9f6;}
input:focus{border-color:#2d6a4f;}
.err{background:#fff0f0;border:1px solid #ffcdd2;color:#c62828;font-size:12px;padding:10px 14px;border-radius:10px;margin-top:12px;}
button{width:100%;margin-top:20px;padding:15px;background:#2d6a4f;color:#fff;border:none;border-radius:12px;font-size:15px;font-weight:600;cursor:pointer;}
button:hover{background:#1b4332;}
</style>
</head>
<body>
<div class="card">
  <h1>Remote<span>Desk</span></h1>
  <p class="sub">Panel de control remoto</p>
  <form method="POST">
    <label>Contraseña</label>
    <input type="password" name="password" placeholder="••••••••" autofocus>
    {% if error %}<div class="err">❌ Contraseña incorrecta</div>{% endif %}
    <button type="submit">Entrar →</button>
  </form>
</div>
</body>
</html>"""

# ── HTML Panel ─────────────────────────────────────────────────────────────────
PANEL_HTML = """<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>RemoteDesk — Panel</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/socket.io/4.7.2/socket.io.min.js"></script>
<link href="https://fonts.googleapis.com/css2?family=Fraunces:wght@400;700&family=DM+Sans:wght@400;500;600&family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">
<style>
:root{--bg:#faf9f6;--s1:#fff;--s2:#f3f0eb;--bd:#e0dbd2;--p:#2d6a4f;--p2:#40916c;--p3:#d8f3dc;--tx:#1a2e1e;--mt:#7a7a6e;--r:#c62828;--y:#e6a817;--shadow:0 2px 12px rgba(0,0,0,.07);}
*{margin:0;padding:0;box-sizing:border-box;-webkit-tap-highlight-color:transparent;}
body{background:var(--bg);color:var(--tx);font-family:'DM Sans',sans-serif;height:100dvh;display:flex;flex-direction:column;overflow:hidden;}
header{background:var(--s1);border-bottom:1px solid var(--bd);padding:12px 18px;display:flex;align-items:center;justify-content:space-between;flex-shrink:0;}
.logo{font-family:'Fraunces',serif;font-size:18px;} .logo span{color:var(--p);}
.hright{display:flex;gap:10px;align-items:center;}
.dot{width:8px;height:8px;border-radius:50%;background:var(--bd);} .dot.on{background:#52b788;box-shadow:0 0 6px #52b788;}
.logout{font-size:12px;color:var(--mt);cursor:pointer;padding:6px 12px;border:1px solid var(--bd);border-radius:8px;}

/* Devices sidebar */
#main{display:flex;flex:1;overflow:hidden;}
#sidebar{width:220px;background:var(--s1);border-right:1px solid var(--bd);display:flex;flex-direction:column;flex-shrink:0;}
.sb-title{font-size:10px;font-weight:700;letter-spacing:1.5px;text-transform:uppercase;color:var(--mt);padding:14px 16px 8px;font-family:'JetBrains Mono',monospace;}
#device-list{flex:1;overflow-y:auto;padding:8px;}
.device-card{padding:12px 14px;border-radius:12px;cursor:pointer;transition:all .15s;border:1.5px solid transparent;margin-bottom:6px;}
.device-card:hover{background:var(--s2);}
.device-card.active{background:var(--p3);border-color:var(--p);}
.device-card.active .dc-name{color:var(--p);}
.dc-name{font-size:13px;font-weight:600;display:flex;align-items:center;gap:6px;}
.dc-dot{width:7px;height:7px;border-radius:50%;background:#52b788;flex-shrink:0;}
.dc-plat{font-size:10px;color:var(--mt);font-family:'JetBrains Mono',monospace;margin-top:3px;}
.no-devices{padding:20px 16px;font-size:12px;color:var(--mt);text-align:center;line-height:1.7;}

/* Control area */
#control{flex:1;display:flex;flex-direction:column;overflow:hidden;}
#welcome{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;color:var(--mt);}
#welcome h2{font-family:'Fraunces',serif;font-size:24px;color:var(--tx);}
#welcome p{font-size:13px;text-align:center;max-width:300px;line-height:1.6;}
#remote-view{flex:1;display:none;flex-direction:column;}
#remote-view.on{display:flex;}

/* Nav tabs */
.ctrl-nav{background:var(--s1);border-bottom:1px solid var(--bd);display:flex;overflow-x:auto;scrollbar-width:none;flex-shrink:0;}
.ctrl-nav::-webkit-scrollbar{display:none;}
.ctrl-nav button{flex:0 0 auto;padding:10px 14px;background:none;border:none;border-bottom:2px solid transparent;color:var(--mt);font-family:'DM Sans',sans-serif;font-size:11px;font-weight:600;cursor:pointer;white-space:nowrap;}
.ctrl-nav button.active{color:var(--p);border-bottom-color:var(--p);}

/* Panels */
.cpanel{display:none;flex:1;overflow-y:auto;padding:14px;flex-direction:column;gap:10px;}
.cpanel.active{display:flex;}

/* Touchpad */
#pad-wrap{position:relative;border-radius:14px;overflow:hidden;background:#000;border:1px solid var(--bd);flex:1;min-height:250px;}
#pad-stream{width:100%;height:100%;object-fit:contain;display:block;opacity:0;transition:opacity .3s;}
#pad-stream.loaded{opacity:1;}
#pad-overlay{position:absolute;inset:0;cursor:none;}
#cursor-dot{position:absolute;width:12px;height:12px;border-radius:50%;background:rgba(231,111,81,.9);border:2px solid #fff;pointer-events:none;transform:translate(-50%,-50%);display:none;}
.live{position:absolute;top:8px;left:8px;background:#e76f51;color:#fff;font-size:9px;padding:2px 8px;border-radius:20px;font-family:'JetBrains Mono',monospace;display:none;animation:pulse 1.5s infinite;z-index:5;}
.live.on{display:block;}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}

/* Buttons */
.row{display:flex;gap:8px;}
.btn{flex:1;padding:11px 6px;background:var(--s1);border:1.5px solid var(--bd);border-radius:12px;color:var(--tx);font-family:'DM Sans',sans-serif;font-size:11px;font-weight:600;cursor:pointer;transition:all .13s;display:flex;flex-direction:column;align-items:center;gap:3px;box-shadow:var(--shadow);}
.btn .ic{font-size:18px;}
.btn:hover{background:var(--s2);}
.btn:active{transform:scale(.93);}
.btn.p{border-color:var(--p);color:var(--p);}
.btn.r{border-color:var(--r);color:var(--r);}
.btn.y{border-color:var(--y);color:var(--y);}
.lbl{font-size:10px;font-weight:700;letter-spacing:1.5px;text-transform:uppercase;color:var(--mt);font-family:'JetBrains Mono',monospace;margin-bottom:4px;}
.hkgrid{display:grid;grid-template-columns:repeat(3,1fr);gap:7px;}
.hk{padding:10px 4px;background:var(--s1);border:1.5px solid var(--bd);border-radius:10px;color:var(--mt);font-family:'JetBrains Mono',monospace;font-size:10px;text-align:center;cursor:pointer;transition:all .13s;line-height:1.7;box-shadow:var(--shadow);}
.hk .hi{font-size:16px;display:block;margin-bottom:2px;}
.hk:hover{background:var(--p3);color:var(--p);border-color:var(--p);}
#tinput{width:100%;padding:12px;background:var(--s2);border:1.5px solid var(--bd);border-radius:12px;color:var(--tx);font-family:'JetBrains Mono',monospace;font-size:13px;outline:none;resize:none;height:70px;}
#tinput:focus{border-color:var(--p);}
.kgrid{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;}
.key{padding:10px 3px;background:var(--s1);border:1.5px solid var(--bd);border-radius:9px;color:var(--tx);font-size:10px;text-align:center;cursor:pointer;font-family:'JetBrains Mono',monospace;transition:all .13s;box-shadow:var(--shadow);}
.key:hover{background:var(--p3);border-color:var(--p);color:var(--p);}

/* Media */
.media-card{background:var(--s1);border:1.5px solid var(--bd);border-radius:14px;padding:16px;text-align:center;box-shadow:var(--shadow);}
.media-controls{display:flex;align-items:center;justify-content:center;gap:10px;margin-top:14px;}
.mbtn{width:48px;height:48px;border-radius:50%;background:var(--s2);border:1.5px solid var(--bd);display:flex;align-items:center;justify-content:center;font-size:18px;cursor:pointer;transition:all .13s;}
.mbtn:hover{background:var(--p3);border-color:var(--p);}
.mbtn.main{width:60px;height:60px;background:var(--p);border-color:var(--p);font-size:22px;}

/* URL grid */
.url-grid{display:grid;grid-template-columns:repeat(5,1fr);gap:7px;}
.url-btn{padding:10px 4px;background:var(--s1);border:1.5px solid var(--bd);border-radius:12px;display:flex;flex-direction:column;align-items:center;gap:3px;cursor:pointer;transition:all .13s;box-shadow:var(--shadow);}
.url-btn:hover{background:var(--s2);}
.url-btn .ui{font-size:20px;}
.url-btn .un{font-size:9px;color:var(--mt);font-weight:600;font-family:'JetBrains Mono',monospace;}

/* FPS badge */
#fps-badge{font-size:10px;color:var(--p);font-family:'JetBrains Mono',monospace;background:var(--p3);padding:2px 8px;border-radius:8px;display:none;}
#fps-badge.on{display:block;}

/* Toast */
#toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%) translateY(20px);background:var(--tx);color:var(--bg);font-size:12px;padding:8px 18px;border-radius:20px;font-family:'DM Sans',sans-serif;font-weight:600;opacity:0;transition:all .3s;pointer-events:none;z-index:9999;white-space:nowrap;}
#toast.show{opacity:1;transform:translateX(-50%) translateY(0);}

/* Mobile responsive */
@media(max-width:600px){
  #sidebar{display:none;}
  #sidebar.mob-open{display:flex;position:fixed;inset:0;z-index:100;width:260px;}
  .mob-overlay{display:none;position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:99;}
  .mob-overlay.on{display:block;}
}
</style>
</head>
<body>

<header>
  <span class="logo">Remote<span>Desk</span></span>
  <div class="hright">
    <span id="fps-badge">-- FPS</span>
    <div class="dot" id="dot"></div>
    <span class="logout" onclick="window.location='/logout'">Salir</span>
  </div>
</header>

<div id="main">
  <div id="sidebar">
    <div class="sb-title">Dispositivos</div>
    <div id="device-list">
      <div class="no-devices">Esperando dispositivos...<br><br>Ejecuta el .vbs en un PC para que aparezca aquí</div>
    </div>
  </div>

  <div id="control">
    <div id="welcome">
      <h2>Selecciona un dispositivo</h2>
      <p>Elige un PC de la lista izquierda para empezar a controlarlo</p>
    </div>

    <div id="remote-view">
      <div class="ctrl-nav">
        <button class="active" onclick="ctab('mouse',this)">🖱️ Ratón</button>
        <button onclick="ctab('keys',this)">⌨️ Teclado</button>
        <button onclick="ctab('media',this)">🎵 Música</button>
        <button onclick="ctab('urls',this)">🌐 URLs</button>
        <button onclick="ctab('win',this)">⊞ Windows</button>
      </div>

      <!-- RATÓN -->
      <div class="cpanel active" id="cpanel-mouse">
        <div id="pad-wrap">
          <img id="pad-stream" src="" alt="">
          <div class="live" id="pad-live">● LIVE</div>
          <div id="cursor-dot"></div>
          <div id="pad-overlay"></div>
        </div>
        <div class="row">
          <button class="btn p" onclick="cmd({action:'click',button:'left'})"><span class="ic">👆</span>Izq</button>
          <button class="btn"   onclick="cmd({action:'dbl'})"><span class="ic">✌️</span>Doble</button>
          <button class="btn r" onclick="cmd({action:'click',button:'right'})"><span class="ic">☝️</span>Der</button>
        </div>
        <div class="row">
          <button class="btn" onclick="cmd({action:'scroll',dy:-3})"><span class="ic">⬆️</span>Scroll ↑</button>
          <button class="btn" onclick="cmd({action:'scroll',dy:3})"><span class="ic">⬇️</span>Scroll ↓</button>
        </div>
      </div>

      <!-- TECLADO -->
      <div class="cpanel" id="cpanel-keys">
        <div>
          <div class="lbl">Escribe texto</div>
          <textarea id="tinput" placeholder="Escribe y espera..."></textarea>
        </div>
        <div>
          <div class="lbl">Teclas</div>
          <div class="kgrid">
            <div class="key" onclick="cmd({action:'key',key:'enter'})">↵ Enter</div>
            <div class="key" onclick="cmd({action:'key',key:'escape'})">Esc</div>
            <div class="key" onclick="cmd({action:'key',key:'tab'})">Tab</div>
            <div class="key" onclick="cmd({action:'key',key:'backspace'})">⌫</div>
            <div class="key" onclick="cmd({action:'key',key:'up'})">▲</div>
            <div class="key" onclick="cmd({action:'key',key:'down'})">▼</div>
            <div class="key" onclick="cmd({action:'key',key:'left'})">◀</div>
            <div class="key" onclick="cmd({action:'key',key:'right'})">▶</div>
            <div class="key" onclick="cmd({action:'key',key:'windows'})" style="color:var(--p);font-weight:700;">⊞ Win</div>
            <div class="key" onclick="cmd({action:'key',key:'f5'})">F5</div>
            <div class="key" onclick="cmd({action:'key',key:'f11'})">F11</div>
            <div class="key" onclick="cmd({action:'key',key:'delete'})">Del</div>
          </div>
        </div>
        <div>
          <div class="lbl">Atajos</div>
          <div class="hkgrid">
            <div class="hk" onclick="cmd({action:'hotkey',keys:['ctrl','c']})"><span class="hi">📋</span>Ctrl+C</div>
            <div class="hk" onclick="cmd({action:'hotkey',keys:['ctrl','v']})"><span class="hi">📌</span>Ctrl+V</div>
            <div class="hk" onclick="cmd({action:'hotkey',keys:['ctrl','z']})"><span class="hi">↩️</span>Ctrl+Z</div>
            <div class="hk" onclick="cmd({action:'hotkey',keys:['ctrl','a']})"><span class="hi">☑️</span>Ctrl+A</div>
            <div class="hk" onclick="cmd({action:'hotkey',keys:['ctrl','s']})"><span class="hi">💾</span>Ctrl+S</div>
            <div class="hk" onclick="cmd({action:'hotkey',keys:['alt','tab']})"><span class="hi">🔄</span>Alt+Tab</div>
          </div>
        </div>
      </div>

      <!-- MÚSICA -->
      <div class="cpanel" id="cpanel-media">
        <div class="media-card">
          <div style="font-size:14px;font-weight:700;">🎵 Control de Música</div>
          <div class="media-controls">
            <div class="mbtn" onclick="cmd({action:'key',key:'prevtrack'})">⏮</div>
            <div class="mbtn" onclick="cmd({action:'key',key:'stop'})">⏹</div>
            <div class="mbtn main" onclick="cmd({action:'key',key:'playpause'})">⏯</div>
            <div class="mbtn" onclick="cmd({action:'key',key:'nexttrack'})">⏭</div>
          </div>
        </div>
        <div>
          <div class="lbl">Volumen</div>
          <div class="row">
            <button class="btn" onclick="cmd({action:'volume',v:'down'})"><span class="ic">🔉</span>Bajar</button>
            <button class="btn" onclick="cmd({action:'volume',v:'mute'})"><span class="ic">🔇</span>Mute</button>
            <button class="btn" onclick="cmd({action:'volume',v:'up'})"><span class="ic">🔊</span>Subir</button>
          </div>
        </div>
        <div>
          <div class="lbl">Brillo</div>
          <div class="row">
            <button class="btn y" onclick="cmd({action:'brightness',v:'down'})"><span class="ic">🌑</span>Bajar</button>
            <button class="btn y" onclick="cmd({action:'brightness',v:'up'})"><span class="ic">☀️</span>Subir</button>
          </div>
        </div>
      </div>

      <!-- URLs -->
      <div class="cpanel" id="cpanel-urls">
        <div class="lbl">Abrir en el PC</div>
        <div class="url-grid">
          <div class="url-btn" onclick="openUrl('https://youtube.com')"><span class="ui">▶️</span><span class="un">YouTube</span></div>
          <div class="url-btn" onclick="openUrl('https://amazon.es')"><span class="ui">📦</span><span class="un">Amazon</span></div>
          <div class="url-btn" onclick="openUrl('https://primevideo.com')"><span class="ui">🎬</span><span class="un">Prime</span></div>
          <div class="url-btn" onclick="openUrl('https://netflix.com')"><span class="ui">🔴</span><span class="un">Netflix</span></div>
          <div class="url-btn" onclick="openUrl('https://open.spotify.com')"><span class="ui">🎵</span><span class="un">Spotify</span></div>
          <div class="url-btn" onclick="openUrl('https://chat.openai.com')"><span class="ui">🤖</span><span class="un">ChatGPT</span></div>
          <div class="url-btn" onclick="openUrl('https://claude.ai')"><span class="ui">🌿</span><span class="un">Claude</span></div>
          <div class="url-btn" onclick="openUrl('https://grok.x.ai')"><span class="ui">✨</span><span class="un">Grok</span></div>
          <div class="url-btn" onclick="openUrl('https://mail.google.com')"><span class="ui">📧</span><span class="un">Gmail</span></div>
          <div class="url-btn" onclick="openUrl('https://drive.google.com')"><span class="ui">📁</span><span class="un">Drive</span></div>
        </div>
        <div style="display:flex;gap:8px;margin-top:4px;">
          <input id="custom-url" type="url" placeholder="https://..." style="flex:1;padding:11px 14px;background:var(--s2);border:1.5px solid var(--bd);border-radius:12px;color:var(--tx);font-size:13px;outline:none;font-family:'JetBrains Mono',monospace;">
          <button class="btn p" style="flex:0 0 auto;padding:11px 16px;" onclick="openUrl(document.getElementById('custom-url').value)"><span class="ic">🌐</span>Abrir</button>
        </div>
      </div>

      <!-- WINDOWS -->
      <div class="cpanel" id="cpanel-win">
        <div class="hkgrid">
          <div class="hk" onclick="cmd({action:'hotkey',keys:['ctrl','shift','esc']})"><span class="hi">📊</span>Task Manager</div>
          <div class="hk" onclick="cmd({action:'hotkey',keys:['win','d']})"><span class="hi">🖥️</span>Escritorio</div>
          <div class="hk" onclick="cmd({action:'hotkey',keys:['win','e']})"><span class="hi">📁</span>Explorador</div>
          <div class="hk" onclick="cmd({action:'hotkey',keys:['win','r']})"><span class="hi">▶️</span>Ejecutar</div>
          <div class="hk" onclick="cmd({action:'hotkey',keys:['win','l']})"><span class="hi">🔒</span>Bloquear</div>
          <div class="hk" onclick="cmd({action:'key',key:'printscreen'})"><span class="hi">📷</span>Captura</div>
          <div class="hk" onclick="cmd({action:'key',key:'windows'})"><span class="hi">⊞</span>Menú Win</div>
          <div class="hk" onclick="cmd({action:'hotkey',keys:['win','i']})"><span class="hi">⚙️</span>Ajustes</div>
          <div class="hk" onclick="cmd({action:'hotkey',keys:['win','tab']})"><span class="hi">🗂️</span>Task View</div>
        </div>
      </div>
    </div>
  </div>
</div>

<div class="mob-overlay" id="mob-overlay" onclick="closeSidebar()"></div>
<div id="toast"></div>

<script>
// ── Auth ──────────────────────────────────────────────────────────────────
const token = document.cookie.split(';').map(c=>c.trim()).find(c=>c.startsWith('rd_token='))?.split('=')[1] || '';

// ── Socket ────────────────────────────────────────────────────────────────
const socket = io({ transports: ['websocket'] });
let currentDevice = null;
let streamDims = { sw:1, sh:1, fw:1920, fh:1080 };
let fpsCount = 0, lastFpsTime = Date.now();

socket.on('connect', () => {
  document.getElementById('dot').classList.add('on');
  socket.emit('viewer_auth', { token });
});
socket.on('disconnect', () => {
  document.getElementById('dot').classList.remove('on');
});
socket.on('auth_result', d => {
  if (!d.ok) { window.location = '/login'; return; }
});
socket.on('device_list', devices => {
  renderDevices(devices);
});
socket.on('connected_to_device', d => {
  currentDevice = d.name;
  document.getElementById('welcome').style.display = 'none';
  document.getElementById('remote-view').classList.add('on');
  toast('🟢 Conectado a ' + d.name);
});
socket.on('device_disconnected', d => {
  if (currentDevice === d.name) {
    document.getElementById('remote-view').classList.remove('on');
    document.getElementById('welcome').style.display = 'flex';
    currentDevice = null;
    toast('🔴 ' + d.name + ' se desconectó');
  }
  renderDevices(Object.keys(window._devices || {}));
});
socket.on('frame', d => {
  const img = document.getElementById('pad-stream');
  img.src = 'data:image/jpeg;base64,' + d.d;
  img.classList.add('loaded');
  document.getElementById('pad-live').classList.add('on');
  streamDims = { sw: d.sw, sh: d.sh, fw: d.fw, fh: d.fh };
  fpsCount++;
  const now = Date.now();
  if (now - lastFpsTime >= 1000) {
    const fps = Math.round(fpsCount * 1000 / (now - lastFpsTime));
    const badge = document.getElementById('fps-badge');
    badge.textContent = fps + ' FPS'; badge.classList.add('on');
    fpsCount = 0; lastFpsTime = now;
  }
});

// ── Devices ───────────────────────────────────────────────────────────────
window._devices = {};
function renderDevices(list) {
  const el = document.getElementById('device-list');
  if (!list.length) {
    el.innerHTML = '<div class="no-devices">Esperando dispositivos...<br><br>Ejecuta el .vbs en un PC para que aparezca aquí</div>';
    return;
  }
  el.innerHTML = list.map(name => `
    <div class="device-card ${currentDevice===name?'active':''}" onclick="connectDevice('${name}')">
      <div class="dc-name"><div class="dc-dot"></div>${name}</div>
      <div class="dc-plat">Windows • Online</div>
    </div>`).join('');
}

function connectDevice(name) {
  if (currentDevice && currentDevice !== name) {
    socket.emit('viewer_disconnect_device', {});
  }
  socket.emit('viewer_connect_device', { device: name });
  // Update sidebar active state
  document.querySelectorAll('.device-card').forEach(c => {
    c.classList.toggle('active', c.querySelector('.dc-name').textContent.trim() === name);
  });
}

// ── Tabs ──────────────────────────────────────────────────────────────────
function ctab(name, btn) {
  document.querySelectorAll('.cpanel').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.ctrl-nav button').forEach(b => b.classList.remove('active'));
  document.getElementById('cpanel-' + name).classList.add('active');
  btn.classList.add('active');
}

// ── Commands ──────────────────────────────────────────────────────────────
function cmd(data) {
  if (!currentDevice) { toast('❌ No hay dispositivo conectado'); return; }
  socket.emit('viewer_cmd', data);
}
function openUrl(url) {
  if (!url) return;
  cmd({ action: 'open_url', url });
  toast('🌐 Abriendo ' + url.replace('https://',''));
}

// ── Touchpad ──────────────────────────────────────────────────────────────
let lt = null, tapT = null;
const overlay = document.getElementById('pad-overlay');
const cursorDot = document.getElementById('cursor-dot');
const SENS = 3;

overlay.addEventListener('mousemove', e => {
  const rect = document.getElementById('pad-wrap').getBoundingClientRect();
  const rx = e.clientX - rect.left;
  const ry = e.clientY - rect.top;
  cursorDot.style.display = 'block';
  cursorDot.style.left = rx + 'px';
  cursorDot.style.top = ry + 'px';
  cmd({ action:'mouse_move', mode:'absolute', x:rx, y:ry,
        sw:rect.width, sh:rect.height, fw:streamDims.fw, fh:streamDims.fh });
});
overlay.addEventListener('mouseleave', () => { cursorDot.style.display = 'none'; });
overlay.addEventListener('click', () => cmd({action:'click', button:'left'}));
overlay.addEventListener('contextmenu', e => { e.preventDefault(); cmd({action:'click',button:'right'}); });
overlay.addEventListener('wheel', e => { e.preventDefault(); cmd({action:'scroll', dy: e.deltaY > 0 ? 3 : -3}); }, {passive:false});

// Touch support
overlay.addEventListener('touchstart', e => {
  e.preventDefault();
  const t = e.touches[0];
  const rect = document.getElementById('pad-wrap').getBoundingClientRect();
  lt = { x: t.clientX, y: t.clientY, t: Date.now() };
  cmd({ action:'mouse_move', mode:'absolute',
        x: t.clientX-rect.left, y: t.clientY-rect.top,
        sw: rect.width, sh: rect.height, fw: streamDims.fw, fh: streamDims.fh });
}, {passive:false});
overlay.addEventListener('touchmove', e => {
  e.preventDefault();
  if (!lt) return;
  const t = e.touches[0];
  const rect = document.getElementById('pad-wrap').getBoundingClientRect();
  cmd({ action:'mouse_move', mode:'absolute',
        x: Math.max(0,Math.min(rect.width,t.clientX-rect.left)),
        y: Math.max(0,Math.min(rect.height,t.clientY-rect.top)),
        sw: rect.width, sh: rect.height, fw: streamDims.fw, fh: streamDims.fh });
}, {passive:false});
overlay.addEventListener('touchend', e => {
  e.preventDefault();
  if (!lt) return;
  if (Date.now() - lt.t < 200) cmd({action:'click',button:'left'});
  lt = null;
}, {passive:false});

// ── Type ──────────────────────────────────────────────────────────────────
let typeT;
document.getElementById('tinput').addEventListener('input', function() {
  clearTimeout(typeT);
  typeT = setTimeout(() => {
    if (this.value) { cmd({action:'key_type', text:this.value}); toast('⌨️ Enviado'); this.value=''; }
  }, 700);
});

// ── Toast ─────────────────────────────────────────────────────────────────
let toastT;
function toast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg; t.classList.add('show');
  clearTimeout(toastT); toastT = setTimeout(()=>t.classList.remove('show'), 2500);
}

function closeSidebar() {
  document.getElementById('sidebar').classList.remove('mob-open');
  document.getElementById('mob-overlay').classList.remove('on');
}
</script>
</body>
</html>"""

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    socketio.run(app, host="0.0.0.0", port=port, debug=False)
