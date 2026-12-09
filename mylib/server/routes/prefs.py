# -*- coding: utf-8 -*-
"""界面偏好跨设备同步（v4.7.5）。

「移动端不能同步」的根因：主题、背景、羽化、阅读器排版、Quill 设置、我的标签、隐藏标签……
一共六十多项全写在浏览器 localStorage 里。localStorage 跟着「浏览器 + 地址」走，
电脑上调好的东西手机上根本看不到；电脑换个端口也会「丢」（v4.7.1 置顶作者就是这个问题）。

做法：服务端存一份 prefs.json（与 config.json 同目录，不跟书库盘走），
每个页面 <head> 最前面注入一段同步脚本（见 PREFS_SNIP）：
  · 打开页面时同步拉一次服务端的值写进 localStorage —— 早于页面自己的脚本，所以主题首帧就对
  · 包一层 localStorage.setItem / removeItem：页面照旧读写 localStorage，一行都不用改，改动自动推给服务端
  · 本机还没推上去的改动记在 __prefs_dirty 里，拉取时不会被服务端的旧值盖掉；断网时的修改下次打开再推
  · 第一次运行时把本机已有的设置整体推上去（老用户的设置不会因为升级而消失）
只同步「偏好」，不同步设备相关的东西（悬浮按钮位置、后台任务条折叠、推送重试时间）。
"""
import json
import threading
import time

from _state import app, Request, CONFIG_PATH

PREFS_PATH = CONFIG_PATH.parent / 'prefs.json'
_LOCK = threading.Lock()
MAX_VALUE = 256 * 1024          # 单项上限；背景图等大文件本来就走 /api/theme/upload
DEVICE_ONLY = ('bgtask_mini', 'quill_fab_pos', 'qpush_try_ts', 'home_local_ts', '__prefs')


def _load() -> dict:
    try:
        return json.loads(PREFS_PATH.read_text(encoding='utf-8'))
    except Exception:
        return {}


def _save(d: dict):
    tmp = PREFS_PATH.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(d, ensure_ascii=False), encoding='utf-8')
    tmp.replace(PREFS_PATH)


@app.get('/api/prefs')
async def get_prefs():
    with _LOCK:
        d = _load()
    # 删除也要带回去（v 为 null 的墓碑），否则一台设备删掉的设置在另一台上永远删不掉
    return {'prefs': d, 'now': time.time()}


@app.post('/api/prefs')
async def set_prefs(request: Request):
    try:
        body = await request.json()
    except Exception:
        # sendBeacon 发的是 text/plain
        body = json.loads((await request.body()).decode('utf-8') or '{}')
    sets = body.get('set') or {}
    dels = body.get('del') or []
    now = time.time()
    n = 0
    with _LOCK:
        d = _load()
        for k, v in sets.items():
            if not isinstance(k, str) or k.startswith(DEVICE_ONLY):
                continue
            if not isinstance(v, str) or len(v) > MAX_VALUE:
                continue
            d[k] = {'v': v, 't': now}
            n += 1
        for k in dels:
            if isinstance(k, str) and k in d:
                d[k] = {'v': None, 't': now}
                n += 1
        if n:
            _save(d)
    return {'ok': True, 'n': n}


# 注入到每个页面 <head> 最前面。故意写成 ES5、同步请求：必须早于页面脚本把值放进 localStorage，
# 否则主题会先按旧值画一帧再跳。本机服务，拉一次通常 <10ms。
PREFS_SNIP = r"""<script>(function(){try{
var ls=window.localStorage;if(!ls)return;
var SKIP=/^(bgtask_mini|quill_fab_pos|qpush_try_ts|home_local_ts|__prefs)/;
var P=Storage.prototype,oSet=P.setItem,oRem=P.removeItem;
function jget(k){try{return JSON.parse(ls.getItem(k)||'{}')||{}}catch(e){return {}}}
var dirty=jget('__prefs_dirty');
function saveDirty(){oSet.call(ls,'__prefs_dirty',JSON.stringify(dirty));}
try{var x=new XMLHttpRequest();x.open('GET','/api/prefs',false);x.send(null);
 if(x.status===200){var srv=(JSON.parse(x.responseText)||{}).prefs||{};
  for(var k in srv){if(!srv.hasOwnProperty(k)||SKIP.test(k)||dirty[k])continue;
   var v=srv[k].v;if(v===null){if(ls.getItem(k)!==null)oRem.call(ls,k);}else if(ls.getItem(k)!==v)oSet.call(ls,k,v);}
  if(!ls.getItem('__prefs_init')){for(var i=0;i<ls.length;i++){var key=ls.key(i);
   if(!SKIP.test(key)&&!(srv.hasOwnProperty(key)&&srv[key].v!==null))dirty[key]=1;}
   oSet.call(ls,'__prefs_init','1');saveDirty();}
 }}catch(e){}
var timer=null;
function flush(beacon){timer=null;var set={},del=[],n=0;
 for(var k in dirty){if(!dirty.hasOwnProperty(k))continue;var v=ls.getItem(k);
  if(v===null)del.push(k);else if(v.length<262144)set[k]=v;n++;}
 if(!n)return;var body=JSON.stringify({set:set,del:del});
 function done(){for(var k in set)if(ls.getItem(k)===set[k])delete dirty[k];
  for(var j=0;j<del.length;j++)if(ls.getItem(del[j])===null)delete dirty[del[j]];saveDirty();}
 if(beacon&&navigator.sendBeacon){if(navigator.sendBeacon('/api/prefs',body))done();return;}
 fetch('/api/prefs',{method:'POST',headers:{'Content-Type':'application/json'},body:body,keepalive:true})
  .then(function(r){if(r.ok)done();}).catch(function(){});}
function mark(k){if(SKIP.test(k))return;dirty[k]=1;saveDirty();if(!timer)timer=setTimeout(flush,800);}
P.setItem=function(k,v){oSet.call(this,k,v);if(this===ls)mark(String(k));};
P.removeItem=function(k){oRem.call(this,k);if(this===ls)mark(String(k));};
window.addEventListener('pagehide',function(){flush(true);});
if(Object.keys(dirty).length)timer=setTimeout(flush,1500);
}catch(e){}})();</script>"""


# 边缘羽化（全站唯一实现）。v4.7.5 末：四边羽化按用户要求去掉（调节项已删，旧存档的羽化值不再生效），
# 只保留边栏插画朝正文一侧的淡出（opts.side），那是布局需要不是可调效果。
#v4.7.5 之前各处各写一条 radial-gradient：
#  · 椭圆半径 118%，边缘在半径的 42% 处，羽化值低于 ~60 时边上根本没有变化，看起来「没效果」
#  · 圆/椭圆去套长方形的图，四角先透明、四边还是硬的
#  · 除书房主背景外都是两段式线性停靠点，过渡是一道直线硬边
# 现在：横向、纵向各一条 smoothstep 曲线渐变，取交集 —— 按元素宽高换算，四条边的淡出带像素宽度相同，角上自然更淡。
# opts.side='left'|'right'|'top'|'bottom' 只羽化那一侧（边栏插画向正文淡出）；
# opts.size/opts.pos 让遮罩只覆盖框选区域（主题编辑器预览用）。
FEATHER_SNIP = r"""<script>window.mlFeather=function(el,amount,opts){if(!el)return;opts=opts||{};var st=el.style;
function clear(){st.webkitMaskImage=st.maskImage='';st.webkitMaskComposite=st.maskComposite='';
 st.webkitMaskSize=st.maskSize='';st.webkitMaskPosition=st.maskPosition='';st.webkitMaskRepeat=st.maskRepeat='';}
amount=+amount||0;if(amount<=0||!opts.side){clear();return;}
var band=Math.min(49,amount*0.7),n=8;
function ramp(dir,both,band){var s=[];for(var i=0;i<=n;i++){var t=i/n,a=t*t*(3-2*t);s.push('rgba(0,0,0,'+a.toFixed(3)+') '+(t*band).toFixed(2)+'%');}
 if(both)for(var j=n;j>=0;j--){var u=j/n,b=u*u*(3-2*u);s.push('rgba(0,0,0,'+b.toFixed(3)+') '+(100-u*band).toFixed(2)+'%');}
 return 'linear-gradient('+dir+','+s.join(',')+')';}
var m,multi=false;
if(opts.side==='left')m=ramp('to right',false,band);else if(opts.side==='right')m=ramp('to left',false,band);
else if(opts.side==='top')m=ramp('to bottom',false,band);else if(opts.side==='bottom')m=ramp('to top',false,band);
else{var w=el.offsetWidth||1,h=el.offsetHeight||1,bw=band,bh=band;
 if(w>h)bw=Math.min(49,band*h/w);else bh=Math.min(49,band*w/h);
 m=ramp('to right',true,bw)+','+ramp('to bottom',true,bh);multi=true;}
st.webkitMaskImage=st.maskImage=m;
st.webkitMaskComposite=multi?'source-in':'';st.maskComposite=multi?'intersect':'';
if(opts.size){st.webkitMaskSize=st.maskSize=opts.size;st.webkitMaskPosition=st.maskPosition=opts.pos||'0 0';st.webkitMaskRepeat=st.maskRepeat='no-repeat';}
else{st.webkitMaskSize=st.maskSize='';st.webkitMaskPosition=st.maskPosition='';st.webkitMaskRepeat=st.maskRepeat='';}
};</script>"""


# 任务条的拖动贴边（mlDock）v4.8.0 起在 frontend/shared/ui.js，和公共样式一起注入。


def with_prefs(html: str) -> str:
    from frontend_loader import shared_head
    snip = PREFS_SNIP + FEATHER_SNIP + shared_head()
    if '<head>' in html:
        return html.replace('<head>', '<head>' + snip, 1)
    return snip + html
