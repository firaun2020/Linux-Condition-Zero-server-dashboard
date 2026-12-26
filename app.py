#!/usr/bin/env python3
"""Single-file local HLDS/CZero control panel."""
import asyncio, json, os, signal, subprocess, threading
import pty, termios, uuid, tempfile, re
from pathlib import Path
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

_hlds_candidates = [
    os.environ.get("HLDS_RUN", ""),
    str(Path.cwd() / "hlds_run"),
    str(Path.home() / ".local/share/Steam/steamapps/common/Half-Life/hlds_run"),
    str(Path.home() / ".steam/steam/steamapps/common/Half-Life/hlds_run"),
]
HLDS = next((Path(p).resolve() for p in _hlds_candidates if p and Path(p).is_file()), Path.cwd() / "hlds_run")
ROOT = Path(os.environ.get("CZERO_DIR") or (HLDS.parent / "czero")).resolve()
CFG = ROOT / "server.cfg"
PROFILE = Path(__file__).resolve().with_name(".hlds-settings.json")
DEFAULTS = dict(mp_timelimit=20, mp_winlimit=0, mp_maxrounds=0, mp_roundtime=5,
                mp_freezetime=6, mp_buytime=1.5, mp_startmoney=800, mp_footsteps=1,
                mp_forcecamera=0, mp_fadetoblack=0, mp_friendlyfire=0, mp_tkpunish=0,
                mp_autokick=1, mp_hostagepenalty=13, mp_flashlight=0)

def profile():
    return json.loads(PROFILE.read_text()) if PROFILE.exists() else {}

def save_profile(values):
    with tempfile.NamedTemporaryFile(mode="w", dir=PROFILE.parent, delete=False) as f:
        json.dump(values, f)
    os.replace(f.name, PROFILE)

def save_rules(edits):
    if not edits:
        return
    text = CFG.read_text() if CFG.exists() else ""
    for key, value in edits.items():
        pattern = rf'(?im)^([ \t]*{key}[ \t]+)"?-?[\d.]+"?(?=[ \t]*(?://.*)?$)'
        text, count = re.subn(pattern, lambda m: m[1]+str(value), text)
        if not count:
            text = text.rstrip("\n") + f"\n{key} {value}\n"
    CFG.write_text(text)
    write_startup_timers()

def write_startup_timers():
    values = options()["defaults"]
    lines = []
    for key in ("mp_roundtime", "mp_freezetime"):
        value = str(values[key])
        if re.fullmatch(r"\d+(?:\.\d+)?", value):
            lines.append(f"{key} {value}")
    (ROOT / "dashboard_round_timers.cfg").write_text("\n".join(lines) + "\n")

def prepare_map_timers(name):
    write_startup_timers()
    hook = ROOT / "maps" / (name + "_load.cfg")
    directive = b"exec dashboard_round_timers.cfg"
    old = hook.read_bytes() if hook.exists() else b""
    if directive not in old.splitlines():
        with hook.open("ab") as stream:
            stream.write(b"\n" + directive + b"\n")
app = FastAPI(title="Half-Life Dedicated Server")
state = {"process": None, "lines": [], "clients": set(), "lock": threading.Lock(), "started": None}

def maps():
    d = ROOT / "maps"
    return sorted(p.stem for p in d.glob("*.bsp")) if d.exists() else []

def log(line):
    line = str(line).rstrip("\n")
    if not line: return
    print(line, flush=True)
    with state["lock"]: state["lines"] = (state["lines"] + [line])[-500:]; clients = list(state["clients"])
    for q in clients:
        try: q.put_nowait(line)
        except asyncio.QueueFull: pass

def reader(proc):
    try:
        for line in proc.console:
            text = line.decode(errors="replace").strip()
            if re.search(r'\b(?:sv_password|rcon_password)\b', text, re.I):
                continue
            if capture is not None:
                capture.append(text)
            log(text)
    except OSError:
        pass
    finally:
        proc.console.close()
        proc.stdin.close()
    proc.wait(); log(f"[HLDS] process exited with code {proc.returncode}")

def running(): return state["process"] is not None and state["process"].poll() is None

def game_processes():
    """Only this user's Condition Zero servers from the selected installation."""
    found = []
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            if entry.stat().st_uid != os.getuid() or (entry/"cwd").resolve() != HLDS.parent:
                continue
            args = (entry/"cmdline").read_bytes().split(b"\0")
            if not any(args[i:i+2] == [b"-game", b"czero"] for i in range(len(args))):
                continue
            exe = (entry/"exe").resolve()
            wrapper = len(args)>1 and (HLDS.parent/os.fsdecode(args[1])).resolve()==HLDS
            if exe != HLDS.parent/"hlds_linux" and not wrapper:
                continue
            fields = (entry/"stat").read_text().rsplit(") ",1)[1].split()
            found.append(dict(pid=int(entry.name),group=int(fields[2]),birth=fields[19],
                              kind="Launcher" if wrapper else "Engine"))
        except (OSError, ValueError, IndexError):
            continue
    return found

def server_list():
    groups = {}
    for row in game_processes():
        groups.setdefault(row["group"], []).append(row)
    return [{"members":rows,"id":":".join(map(str,(min(rows,key=lambda r:r["pid"])["pid"],
             min(rows,key=lambda r:r["pid"])["birth"])))} for rows in groups.values()]

def signal_members(rows, sig):
    for row in sorted(rows,key=lambda r:r["kind"]!="Launcher"):
        try:
            fd = os.pidfd_open(row["pid"])
            try:
                if row in game_processes():
                    signal.pidfd_send_signal(fd,sig)
            finally:
                os.close(fd)
        except ProcessLookupError:
            continue

async def end_servers(groups):
    for group in groups:
        members = group["members"]
        group_id = members[0]["group"]
        for attempt in range(71):
            current = game_processes()
            if not any(row in current for row in members):
                break
            members = [row for row in current if row["group"] == group_id]
            if attempt in (0,50,60):
                signal_members(members, signal.SIGTERM if attempt==0 else signal.SIGKILL)
            await asyncio.sleep(.1)
        else:
            return JSONResponse({"error":"HLDS is still running. Check the process list."},409)
    return {"ok":True}

@app.post("/api/servers/{identity}/stop")
async def stop_selected(identity: str, req: Request):
    if req.headers.get("sec-fetch-site") == "cross-site":
        return JSONResponse({"error":"Open the local dashboard to stop a server."},403)
    groups = [group for group in server_list() if group["id"]==identity]
    if not groups:
        return JSONResponse({"error":"This process has changed. Refresh the list."},409)
    return await end_servers(groups)

@app.get("/", response_class=HTMLResponse)
def index(): return HTML

@app.get("/api/running")
def server_running():
    return {"running": running(),"servers":server_list()}

@app.get("/api/state")
def get_state():
    return {"running": running(), "maps": maps(), "cfg": CFG.read_text(errors="replace") if CFG.exists() else "", "lines": state["lines"], "root": str(ROOT)}

@app.post("/api/start")
async def start(req: Request):
    x = await req.json()
    if running() or server_list(): return JSONResponse({"error":"A Condition Zero server is already running. See the server list."}, 409)
    if not HLDS.exists(): return JSONResponse({"error":f"hlds_run not found at {HLDS}"}, 400)
    if x.get("map") not in maps():
        return JSONResponse({"error":"Choose an installed map."}, 400)
    args = [str(HLDS), "-game", "czero", "-port", str(int(x["port"])), "+maxplayers", str(int(x["maxplayers"]))]
    args.extend(["+map", x["map"]])
    try:
        prepare_map_timers(x["map"])
        args[1:1] = ["-norestart", "-secure" if x.get("vac", True) else "-insecure"]
        args.extend(["+sv_lan", "1" if x.get("lan") == "1" else "0"])
        master, slave = pty.openpty()
        attrs = termios.tcgetattr(slave)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(slave, termios.TCSANOW, attrs)
        try:
            p = subprocess.Popen(args, cwd=HLDS.parent, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        except OSError:
            os.close(master)
            raise
        finally:
            os.close(slave)
        p.console = os.fdopen(master, "rb")
        p.stdin = os.fdopen(os.dup(master), "wb", buffering=0)
        for key, field in [("hostname","hostname"), ("sv_password","password"), ("rcon_password","rcon")]:
            value = re.sub(r'[";\x00-\x1f\\]', '', x.get(field, ''))
            p.stdin.write(f'{key} "{value}"\n'.encode())
    except OSError as e: return JSONResponse({"error":str(e)}, 400)
    state["process"] = p
    save_profile({key:x[key] for key in ("hostname","map","port","maxplayers","lan","vac","password","rcon") if key in x})
    log(f"[HLDS] started process {p.pid} in {HLDS.parent}")
    threading.Thread(target=reader, args=(p,), daemon=True).start()
    return {"ok":True, "pid":p.pid}

@app.post("/api/stop")
async def stop_all(req: Request):
    if req.headers.get("sec-fetch-site") == "cross-site":
        return JSONResponse({"error":"Open the local dashboard to stop a server."},403)
    groups = server_list()
    result = await stop()
    ended = await end_servers(groups)
    if isinstance(ended, JSONResponse):
        return ended
    if server_list():
        return JSONResponse({"error":"A server is still present. Check the process list."},409)
    return result

async def stop():
    p = state["process"]
    if not p or p.poll() is not None: state["process"] = None; return {"ok":True}
    try: os.killpg(p.pid, signal.SIGTERM)
    except ProcessLookupError: pass
    try:
        p.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try: os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError: pass
        p.wait()
    log("[HLDS] stopped")
    return {"ok":True, "pid":p.pid}

app.add_event_handler("shutdown", stop) if hasattr(app, "add_event_handler") else app.router.add_event_handler("shutdown", stop)

@app.post("/api/command")
async def command(req: Request):
    p = state["process"]; cmd = (await req.json()).get("command", "").strip()
    if not cmd: return {"ok":True}
    if not p or p.poll() is not None: return JSONResponse({"error":"Server is not running"}, 400)
    p.stdin.write((cmd + "\n").encode())
    p.stdin.flush()
    if cmd.split()[0].lower() not in {"sv_password", "rcon_password"}:
        log("> " + cmd)
    match = re.fullmatch(r'(hostname|sv_password|rcon_password) "([^"]*)"', cmd)
    if match:
        key = {"hostname":"hostname","sv_password":"password","rcon_password":"rcon"}[match[1]]
        save_profile({**profile(), key:match[2]})
    return {"ok":True}

@app.post("/api/config")
async def config(req: Request):
    CFG.parent.mkdir(parents=True, exist_ok=True); CFG.write_text((await req.json()).get("text", "")); write_startup_timers(); return {"ok":True}

@app.get("/events")
async def events():
    q = asyncio.Queue(maxsize=100); state["clients"].add(q)
    async def stream():
        try:
            for line in state["lines"]: yield f"data: {json.dumps(line)}\n\n"
            while True: yield f"data: {json.dumps(await q.get())}\n\n"
        finally: state["clients"].discard(q)
    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control":"no-cache", "X-Accel-Buffering":"no"})

import re
capture = None
rule_lock = asyncio.Lock()

@app.post("/api/map")
async def change_map(req: Request):
    global capture
    name = (await req.json()).get("map")
    if name not in maps() or not re.fullmatch(r"[\w-]+", name):
        return JSONResponse({"error":"Choose an installed map."}, 400)
    async with rule_lock:
        if not running():
            return JSONResponse({"error":"Start the server first."}, 409)
        proc = state["process"]
        capture = []
        try:
            proc.stdin.write(f"changelevel {name}\n".encode())
            for i in range(100):
                if proc.poll() is not None:
                    break
                if i % 5 == 0:
                    proc.stdin.write(b"status\n")
                await asyncio.sleep(.2)
                if any(re.match(r"^map\s*:\s*"+re.escape(name)+r"(?=\s|$)", line, re.I) for line in capture):
                    save_profile({**profile(),"map":name})
                    return {"map":name}
            return JSONResponse({"error":f"HLDS did not confirm {name}. Check Console for the engine message."}, 409)
        finally:
            capture = None

@app.post("/api/rules")
async def rule_values(req: Request):
    global capture
    edits = await req.json()
    schema = options()["rules"]
    if not isinstance(edits, dict):
        return JSONResponse({"error":"Invalid rule selection"}, 400)
    for key, value in edits.items():
        if key not in schema or not re.fullmatch(r"-?\d{1,8}(?:\.\d{1,8})?", str(value)):
            return JSONResponse({"error":f"Invalid value for {key}"}, 400)
        choices = schema[key]["choices"]
        if key == "mp_buytime" and float(value) < .25:
            return JSONResponse({"error":"Buy time starts at 0.25 minutes (15 seconds). For round-long buying, set it to the round length."}, 400)
        if choices and str(value) not in choices:
            return JSONResponse({"error":f"Invalid choice for {key}"}, 400)
    async with rule_lock:
        if not running():
            save_rules(edits)
            return {"values":options()["defaults"], "live":False}
        proc = state["process"]
        keys = list(edits or schema)
        marker = "dashboard_" + uuid.uuid4().hex
        commands = [f"{key} {value}" for key,value in edits.items()] + keys + ["echo " + marker]
        capture = []
        try:
            proc.stdin.write(("\n".join(commands)+"\n").encode())
            proc.stdin.flush()
            for _ in range(300):
                if marker in capture:
                    break
                await asyncio.sleep(.05)
            else:
                return JSONResponse({"error":"HLDS did not confirm the console request."}, 504)
            values = {}
            for line in capture:
                match = re.fullmatch(r'"(mp_\w+)" is "(-?\d+(?:\.\d+)?)"', line)
                if match and match[1] in keys:
                    values[match[1]] = match[2]
            for key,value in edits.items():
                if key not in values or float(values[key]) != float(value):
                    return JSONResponse({"error":f"{key}: engine reports {values.get(key,'unsupported or unreadable')}"}, 409)
            save_rules(edits)
            return {"values":values, "live":True}
        finally:
            capture = None

@app.get("/api/options")
def options():
    spec = ROOT / "GameServerConfig.vdf"
    rules = {}
    if spec.exists():
        for key, block in re.findall(r'"(mp_\w+)"\s*\{(.*?)\n\t\}', spec.read_text(), re.S):
            fields = dict(re.findall(r'"([^"]+)"\s+"([^"]*)"', block))
            choices = dict(re.findall(r'"(\d+)"\s+"([^"]+)"', block))
            rules[key] = {"name": fields["name"], "choices": choices}
    cycle = ROOT / "mapcycle.txt"
    defaults = DEFAULTS.copy()
    if CFG.exists():
        for key,value in re.findall(r'(?im)^[ \t]*(mp_\w+)[ \t]+"?(-?[\d.]+)', CFG.read_text(errors="replace")):
            if key in rules:
                defaults[key] = value
    return {"rules":rules, "defaults":defaults, "launch":profile(), "cycle":cycle.read_text(errors="replace") if cycle.exists() else ""}

@app.post("/api/cycle")
async def save_cycle(req: Request):
    names = (await req.json())["text"].split()
    if not names or set(names) - set(maps()):
        return JSONResponse({"error":"Enter one installed map name per line."}, 400)
    (ROOT / "mapcycle.txt").write_text("\n".join(names) + "\n")
    return {"ok":True}

HTML = r'''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Condition Zero · Dedicated server</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#202925;color:#e8eee7;font:14px system-ui}main{max-width:810px;margin:5vh auto;background:#35403a;border:1px solid #68756a;box-shadow:0 14px 48px #101611}header,footer,section,nav{padding:14px 20px}header,footer,nav,.actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap}header{background:#26312c;border-top:4px solid #bdcd76}h1{font-size:19px;margin:0}#status{margin-left:auto;color:#d8e99b}nav{padding-bottom:0}button,input,select,textarea{font:inherit;color:inherit;border:1px solid #79867a;background:#253029;padding:6px 9px;border-radius:3px}button{background:#49564b;cursor:pointer}button:hover,button[aria-current=true]{background:#cad99a;color:#202820}section{min-height:290px}label{display:grid;grid-template-columns:minmax(130px,1fr) minmax(100px,1fr);align-items:center;gap:12px;padding:5px;border-bottom:1px solid #48554a}footer{border-top:1px solid #697668}pre,textarea{display:block;width:100%;height:230px;overflow:auto;background:#17201b;padding:10px;white-space:pre-wrap;font:13px monospace}h2{font-size:16px}.actions{margin:10px 0}#notice{color:#e5d99e}canvas{width:100%;background:#17201b}input[type=checkbox]{justify-self:start}
</style><main><header><h1>Condition Zero Dedicated Server</h1><strong id="status">Connecting…</strong></header><nav></nav>
<section id="Main"><label>Game <span>Counter-Strike: Condition Zero</span></label><label>Server name<input id="hostname" value="Condition Zero Server"></label><label>Map<select id="map"></select></label><button id="changeMap" disabled onclick="control('map')">Change map now</button><label>Network<select id="lan"><option value="0">Internet</option><option value="1">LAN</option></select></label><label>Max players<input type="number" id="maxplayers" min="1" max="32" value="16"></label><label>UDP port<input type="number" id="port" min="1" max="65535" value="27015"></label><label>Player password<input type="password" id="password"></label><label>RCON password<input type="password" id="rcon"></label><label>Valve Anti-Cheat<input type="checkbox" checked id="vac"></label><details><summary>Map cycle</summary><textarea id="cycle"></textarea><button onclick="post('/api/cycle',{text:el('cycle').value})">Save map cycle</button></details></section>
<section id="Configure"><div id="rules"></div><button onclick="applyRules()" id="applyRulesButton">Save rules</button><small id="applyHint"></small></section>
<section id="Statistics"><label>Graph<select id="metric"></select></label><canvas id="plot" width="700" height="150"></canvas><pre id="stats"></pre></section>
<section id="Players"><button onclick="command('status')">Refresh players</button><pre id="roster"></pre><label>User ID<input id="uid" type="number" min="1"></label><button onclick="command('kick #'+Number(el('uid').value))">Kick player</button></section>
<section id="Bans"><label>Steam ID or IPv4 address<input id="target"></label><label>Minutes (0 = permanent)<input id="minutes" type="number" min="0" value="0"></label><div class="actions"><button onclick="ban(true)">Add ban</button><button onclick="ban(false)">Remove ban</button><button onclick="showBans()">Refresh bans</button></div><pre id="banlist"></pre></section>
<section id="Console"><pre id="out"></pre><form class="actions" onsubmit="event.preventDefault();command(el('cmd').value);el('cmd').value=''"><input id="cmd" placeholder="Server command"><button>Send</button></form><div id="quick" class="actions"></div></section>
<section id="server.cfg"><textarea id="cfg"></textarea><button onclick="post('/api/config',{text:el('cfg').value})">Save server.cfg</button></section>
<style>button:disabled{opacity:.4;cursor:default}footer button:enabled{border-color:#cddd87}#notice{flex-basis:100%}</style>
<aside style="padding:0 20px"><h2>Condition Zero servers on this installation</h2><div id="servers">Checking processes…</div></aside>
<footer><button disabled id="startGame" onclick="control('start')">Start game server</button><button disabled id="stopGame" onclick="control('stop')">Stop all listed servers</button><button disabled id="restartGame" onclick="control('restart')">Restart managed server</button><output id="notice" aria-live="polite"></output></footer></main>
<script>
const el=id=>document.getElementById(id), sections=[...document.querySelectorAll('section')];
let online=false,active='',history=[],collect='',samples=[];
async function post(path,data={}){
 const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
 const result=await r.json();el('notice').textContent=r.ok?'Done':result.error;if(!r.ok)throw Error(result.error);return result;
}
const command=cmd=>post('/api/command',{command:cmd});
const liveSettings=document.createElement('div');
liveSettings.className='actions';
el('Main').insertBefore(liveSettings,el('Main').querySelector('details'));
for(const [label,key,field] of [['Apply name','hostname','hostname'],['Apply player password','sv_password','password'],['Apply RCON password','rcon_password','rcon']]){
 button(liveSettings,label,()=>{const value=el(field).value;
 if(/[";\\\r\n]/.test(value)){el('notice').textContent='Unsupported character in value';return;}
 return command(key+' "'+value+'"');});
}
function launch(){const data={};for(const id of ['hostname','map','lan','maxplayers','port','password','rcon'])data[id]=el(id).value;
 return post('/api/start',{...data,vac:el('vac').checked});}
async function restart(){
 const stopped=await post('/api/stop');
 const started=await launch();
 el('notice').textContent='Stopped process '+stopped.pid+' · Launched new server process '+started.pid;
}
let pending='',listed=[];
async function refreshServers(){
 const snapshot=await(await fetch('/api/running')).json();
 listed=snapshot.servers;
 const box=el('servers');box.replaceChildren();
 if(!listed.length)box.textContent='No server processes detected';
 for(const group of listed){
  const row=document.createElement('div');row.className='actions';
  row.textContent=group.members.map(m=>m.kind+' PID '+m.pid).join(' · ');
  button(row,'Stop this server',async()=>{
   if(pending)return;
   pending='Stopping server…';status(online);
   try{await post('/api/servers/'+group.id+'/stop');el('notice').textContent='Server processes stopped';}
   finally{pending='';await refreshServers();}
  });box.append(row);
 }
 status(snapshot.running);
}
function status(value){
 online=value;
 el('applyRulesButton').textContent=online?'Apply and save rules':'Save rules for next launch';
 el('applyHint').textContent=online?' Round and freeze times update next round. Starting money applies to new players or a fresh match.':'';
 el('status').textContent=pending||(online?'● Managed game server running':listed.length?'● Existing game server running':'○ Game server stopped');
 el('startGame').disabled=!!pending||online||listed.length>0;
 for(const id of ['stopGame','restartGame','changeMap'])el(id).disabled=!!pending||!online;
 el('stopGame').disabled=!!pending||(!online&&!listed.length);
 for(const b of el('servers').querySelectorAll('button'))b.disabled=!!pending;
}
async function control(action){
 if(pending)return;
 pending={start:'Starting…',stop:'Stopping…',restart:'Restarting…',map:'Changing map…'}[action];status(online);
 try{
  if(action==='map'){const result=await post('/api/map',{map:el('map').value});el('notice').textContent='Playing '+result.map;}
  else if(action==='start')await launch();
  else if(action==='restart')await restart();
  else await post('/api/stop');
 }catch(e){el('notice').textContent=e.message;}
 finally{pending='';await refreshServers();}
}
async function showBans(){el('banlist').textContent='';await command('listid');await command('listip');}
async function ban(add){const id=el('target').value.trim(),ip=/^\d{1,3}(\.\d{1,3}){3}$/.test(id);
 if(!(ip||/^STEAM_\d+:\d+:\d+$/i.test(id)))return el('notice').textContent='Enter a Steam ID or IPv4 address';
 const verb=add?(ip?'addip':'banid'):(ip?'removeip':'removeid');
 await command([verb,...(add?[Number(el('minutes').value)]:[]),id,...(add&&!ip?['kick']:[])].join(' '));await command(ip?'writeip':'writeid');await showBans();}
function tab(id){active=id;sections.forEach(s=>s.hidden=s.id!==id);document.querySelectorAll('nav button').forEach(b=>b.setAttribute('aria-current',b.textContent===id));if(online){if(id==='Players')command('status');if(id==='Bans')showBans();if(id==='Statistics')command('stats');}}
function button(parent,name,fn){const b=document.createElement('button');b.textContent=name;b.onclick=fn;parent.append(b);}
for(const s of sections)button(document.querySelector('nav'),s.id,()=>tab(s.id));tab('Main');
for(const cmd of ['bot_add','bot_kick','sv_restart 1'])button(el('quick'),cmd,()=>command(cmd));
async function syncRules(edits={}){
 const {values,live}=await post('/api/rules',edits);
 for(const field of el('rules').querySelectorAll('input,select')){
   if(Object.hasOwn(values,field.name)){field.value=String(Number(values[field.name]));field.dataset.original=field.value;field.disabled=false;}
 }
 if(Object.keys(edits).length){
   el('notice').textContent=live?'HLDS confirmed the changes. Rules saved; match continues.':'Saved for next launch';
   const fresh=await(await fetch('/api/state')).json();
   if(el('cfg').value===el('cfg').defaultValue){el('cfg').value=fresh.cfg;el('cfg').defaultValue=fresh.cfg;}
 }else el('notice').textContent=Object.keys(values).length+' rule values loaded';
}
async function applyRules(){
 const edits={};
 for(const field of el('rules').querySelectorAll('input,select')){
   if(!field.disabled && field.value!=='' && field.value!==field.dataset.original)edits[field.name]=field.value;
 }
 await syncRules(edits);
}
document.querySelector('nav').addEventListener('click',()=>{if(active==='Configure'&&online)syncRules();});
const metrics=['CPU %','Incoming KB/s','Outgoing KB/s','Uptime (minutes)','Map changes','FPS','Players'];
metrics.forEach((name,i)=>el('metric').add(new Option(name,i)));
function draw(){const ctx=el('plot').getContext('2d'),values=samples.map(row=>row[+el('metric').value]);ctx.clearRect(0,0,700,150);ctx.beginPath();values.forEach((v,i)=>ctx.lineTo(i*699/Math.max(values.length-1,1),145-v*140/Math.max(...values,1)));ctx.strokeStyle='#cddd87';ctx.stroke();}
el('metric').onchange=draw;
function line(text){history.push(text);if(history.length>500)history.shift();el('out').textContent=history.join('\n');el('out').scrollTop=el('out').scrollHeight;
 if(/^hostname\s*:/i.test(text)){collect='roster';el('roster').textContent='';}
 if(/UserID filter list|IP filter list/i.test(text))collect='banlist';
 if(/^CPU\s+In/i.test(text)){collect='stats';el('stats').textContent=text+'\n';return;}
 if(collect==='stats'){const row=text.trim().split(/\s+/).map(Number);if(row.length>=7&&row.every(Number.isFinite)){samples.push(row);if(samples.length>720)samples.shift();draw();el('stats').textContent+=text;}collect='';}
 else if(collect && !text.startsWith('>'))el(collect).textContent=(el(collect).textContent+text+'\n').slice(-16000);}
async function init(){const state=await(await fetch('/api/state')).json(),options=await(await fetch('/api/options')).json();
 state.maps.forEach(m=>el('map').add(new Option(m,m)));el('cfg').value=state.cfg;el('cycle').value=options.cycle;
 el('cfg').defaultValue=state.cfg;
 for(const [key,value] of Object.entries(options.launch)){
   if(key==='vac')el(key).checked=value;
   else if(key!=='map'||state.maps.includes(value))el(key).value=value;
 }
 for(const [key,rule] of Object.entries(options.rules)){const label=document.createElement('label');label.textContent=rule.name;const choices=Object.entries(rule.choices),field=document.createElement(choices.length?'select':'input');field.name=key;
 if(choices.length){choices.forEach(([v,n])=>field.add(new Option(n,v)));}else{field.type='number';field.step='any';}field.value=String(Number(options.defaults[key]));field.dataset.original=field.value;label.append(field);el('rules').append(label);}
 const buy=el('rules').querySelector('[name=mp_buytime]');
 if(buy){buy.min='0.25';buy.parentElement.firstChild.textContent='Buy time (minutes · minimum 0.25 / 15 sec)';}
 status(state.running);
 await refreshServers();new EventSource('/events').onmessage=e=>line(JSON.parse(e.data));setInterval(async()=>{await refreshServers();if(online&&active==='Statistics')await command('stats');},3000);}
init().catch(e=>el('notice').textContent=e.message);
</script></html>'''

if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='127.0.0.1', port=int(os.environ.get('WEB_PORT', 8080)), timeout_graceful_shutdown=1, access_log=False)
