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
#pin{letter-spacing:.4em;font-size:24px}:disabled{opacity:.45}
#connection{display:inline-block;background:#264260;border-radius:20px;padding:5px 14px;margin-bottom:12px}
#receipt{display:block;white-space:nowrap;color:#94dfcb;margin:8px}
#stop{background:#cf152c;color:white;font-size:32px;font-weight:bold;padding:32px}
#state{white-space:pre-line;overflow-wrap:anywhere;line-height:1.7}
#notice,#lock{color:#ffca84}
</style>
<header>@status@</header><main><h2>Freefall 遥控</h2>
<span id="connection">未连接</span>
<form id="pair" autocomplete="off"><label>输入桌面上的 6 位配对码
<input id="pin" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" required></label>
<button>配对</button></form>
<section id="panel" hidden><button id="stop">急停</button>
<p id="state"></p><p id="lock"></p>
<form id="command" autocomplete="off">
<input id="text" aria-label="指令" placeholder="输入或使用键盘听写指令" enterkeyhint="send" required disabled>
<button id="send" disabled>发送指令</button></form>
<output id="receipt" role="status">等待指令</output>
<button id="pause">暂停</button><button id="resume" disabled>恢复</button></section>
<p id="notice" role="status"></p></main>
<script>
(()=>{
 const el=id=>document.getElementById(id);
 const open=path=>new WebSocket((location.protocol==='https:'?'wss:':'ws:')+'//'+location.host+path);
 let token,stopToken,ws,ready=false,paused=false,estop=false,delay=1000,pending=false;
 const labels={queued:'已接收',running:'执行中',completed:'执行完成',failed:'执行失败',
   cancelled:'已取消',paused:'已暂停',busy:'桌面忙，请稍后再试',invalid_command:'请输入 1 至 120 个有效字符',
   rate_limited:'发送过快，请稍后再试',estop_latched:'已急停'};
 function latch(value){
   estop=value;
   el('text').disabled=el('send').disabled=!ready || estop || paused || pending;
   el('resume').disabled=value || !ready;
   el('lock').textContent=value?'已急停锁存，请仅在桌面端解除':'';
 }
 function update(s){
   el('state').textContent='状态 · '+s.state+(s.paused?'（已暂停）':'')+'\\n麦克风 · '+s.mic_status+' '+s.recovery_reason;
   paused=s.paused || s.state==='paused';
   latch(s.estop_latched || s.state==='estop');
   if(s.last_command && !pending) el('receipt').textContent=labels[s.last_command] || '等待指令';
 }
 function send(op){if(ready && ws.readyState===1) ws.send(JSON.stringify({op}));}
 function connect(code){
   el('pair').hidden=true;
   el('connection').textContent='连接中…';
   ws=open('/ws');
   ws.onopen=()=>{ws.send(JSON.stringify(token?{op:'auth',token}:{op:'pair',code}));code=null;};
   ws.onmessage=e=>{
     const a=JSON.parse(e.data);
     if(a.op==='command'){
       pending=false;
       el('receipt').textContent=a.ok?'已接收':labels[a.code] || '发送失败';
       if(a.ok) el('text').value='';
       send('status');
     }
     if(!a.ok){
       if(a.code==='unauthorized'){ready=false;token=stopToken=null;el('panel').hidden=true;}
       if(a.code==='paused') paused=true;
       latch(estop || a.code==='estop_latched');
       el('notice').textContent=labels[a.code] || a.code;
       return;
     }
     if(a.op==='pair'){token=a.data.token;stopToken=a.data.stop_token;}
     if(a.op==='auth'||a.op==='pair'){
       ready=true;el('panel').hidden=false;el('notice').textContent='';
       delay=1000;el('connection').textContent='已连接';
     }
     if(a.data?.snapshot) update(a.data.snapshot);
   };
   ws.onclose=e=>{
     ready=pending=false;latch(false);
     if(e.code===4401 || e.code===4403) token=stopToken=null;
     if(token){
       el('connection').textContent='已断开 · '+delay/1000+' 秒后重连';
       setTimeout(()=>connect(),delay);delay=Math.min(delay*2,16000);
     }else{
       el('connection').textContent='未连接';el('panel').hidden=true;el('pair').hidden=false;
     }
   };
 }
 el('pair').onsubmit=e=>{e.preventDefault();connect(el('pin').value);el('pin').value='';};
 el('pause').onclick=()=>send('pause');
 el('command').onsubmit=e=>{
   e.preventDefault();
   if(el('send').disabled || ws.readyState!==1) return;
   const text=el('text').value;
   if(!text.trim() || [...text.trim()].length>120){el('notice').textContent=labels.invalid_command;return;}
   pending=true;el('send').disabled=el('text').disabled=true;
   el('notice').textContent='';el('receipt').textContent='发送中…';
   ws.send(JSON.stringify({op:'command',text}));
 };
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
