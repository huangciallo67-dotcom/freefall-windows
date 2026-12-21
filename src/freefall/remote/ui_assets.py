from html import escape


def build_remote_ui_html(*, tls_enabled: bool, transport_mode: str, is_derp_relayed: bool) -> str:
    banner = "HTTPS / WSS 已加密" if tls_enabled else "未加密局域网连接：严禁用于公共 Wi-Fi"
    if is_derp_relayed:
        banner += " · 经 Tailscale DERP 中继（推测）"
    return _PAGE.replace("@status@", banner + " · " + escape(transport_mode)).replace(
        "@color@", "#075e51" if tls_enabled else "#ab3000")


_PAGE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Freefall 遥控</title>
<style>
body{margin:0;background:#101823;color:#f7fafc;font:17px system-ui;text-align:center}
header{position:sticky;top:0;background:@color@;padding:14px;font-weight:bold}
main{max-width:420px;margin:auto;padding:18px}
button,input{padding:16px;border:none;border-radius:12px;font:inherit;margin:6px 0;
box-sizing:border-box;width:100%;background:#e4eefc;color:#122239;text-align:center}
input{letter-spacing:.4em;font-size:24px}button:disabled{opacity:.4}
#stop{background:#cf152c;color:white;font-size:32px;font-weight:bold;padding:32px}
#state{white-space:pre-line;overflow-wrap:anywhere;line-height:1.7}
#notice,#lock{color:#ffca84}
</style>
<header>@status@</header><main><h2>Freefall 遥控</h2>
<form id="pair" autocomplete="off"><label>输入桌面上的 6 位配对码
<input id="pin" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" required></label>
<button>配对</button></form>
<section id="panel" hidden><button id="stop">急停</button>
<p id="state"></p><p id="lock"></p>
<button id="pause">暂停</button><button id="resume" disabled>恢复</button></section>
<p id="notice" role="status"></p></main>
<script>
(()=>{
 const el=id=>document.getElementById(id);
 const open=path=>new WebSocket((location.protocol==='https:'?'wss:':'ws:')+'//'+location.host+path);
 let token,stopToken,ws,ready=false;
 function latch(value){
   el('resume').disabled=value || !ready;
   el('lock').textContent=value?'已急停锁存，请仅在桌面端解除':'';
 }
 function update(s){
   el('state').textContent='状态 · '+s.state+(s.paused?'（已暂停）':'')+'\\n麦克风 · '+s.mic_status+' '+s.recovery_reason;
   latch(s.estop_latched);
 }
 function send(op){if(ready && ws.readyState===1) ws.send(JSON.stringify({op}));}
 function connect(code){
   el('pair').hidden=true;
   el('notice').textContent='连接中…';
   ws=open('/ws');
   ws.onopen=()=>{ws.send(JSON.stringify(token?{op:'auth',token}:{op:'pair',code}));code=null;};
   ws.onmessage=e=>{
     const a=JSON.parse(e.data);
     if(!a.ok){
       if(a.code==='unauthorized'){token=stopToken=null;el('panel').hidden=true;}
       if(a.code==='estop_latched') latch(true);
       el('notice').textContent=a.code==='rate_limited'?'尝试过多，请稍后再试':a.code;
       return;
     }
     if(a.op==='pair'){token=a.data.token;stopToken=a.data.stop_token;}
     if(a.op==='auth'||a.op==='pair'){
       ready=true;el('panel').hidden=false;el('notice').textContent='';
     }
     if(a.data?.snapshot) update(a.data.snapshot);
   };
   ws.onclose=()=>{
     ready=false;el('resume').disabled=true;
     if(token){el('notice').textContent='连接断开，正在重连';setTimeout(()=>connect(),1500);}
     else el('pair').hidden=false;
   };
 }
 el('pair').onsubmit=e=>{e.preventDefault();connect(el('pin').value);el('pin').value='';};
 el('pause').onclick=()=>send('pause');
 el('resume').onclick=()=>send('resume');
 setInterval(()=>send('status'),1500);
 el('stop').onclick=()=>{
   const s=open('/ws/stop');
   el('notice').textContent='正在急停…';
   let confirmed=false;
   s.onopen=()=>s.send(JSON.stringify({op:'stop',token:stopToken}));
   s.onmessage=e=>{
     confirmed=JSON.parse(e.data).ok;
     if(confirmed){latch(true);el('notice').textContent='急停已确认';}
   };
   s.onclose=()=>{if(!confirmed) el('notice').textContent='急停未确认，请立即在桌面操作';};
   setTimeout(()=>s.close(),4000);
 };
})();
</script></html>"""
