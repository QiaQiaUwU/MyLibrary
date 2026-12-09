// MyLibrary 全站公共交互（v4.8.0）——和 ui.css 一起由服务端注入到每个页面。故意写成不依赖页面其它脚本。
(function(){
// ── mlDock：后台任务条。可以拖到任意位置浮着；拖到左 / 右边缘松手才贴边——贴边时平时藏进边里只露图标，移上去 / 点一下滑出来，
// 再往外一拖就又出来了。整条点一下 = opts.onOpen。
// v4.7.5：位置用 left 定死、宽度没定，贴右边时文字逐字折行（「查看」竖排）。v4.8.0~4.8.2：只能贴边，拖不出来。
window.mlDock=function(el,key,opts){if(!el||el._dock)return;el._dock=1;opts=opts||{};
  var EDGE=36,st={side:'right',x:0,y:null};
  try{var o=JSON.parse(localStorage.getItem(key)||'null');if(o&&o.side){st.side=o.side;st.x=o.x||0;st.y=o.y!=null?o.y:o.top;}}catch(e){}
  if(['left','right','none'].indexOf(st.side)<0)st.side='right';
  var timer=null,d=null,moved=false;
  function place(){var w=el.offsetWidth||236,h=el.offsetHeight||64,vh=window.innerHeight,vw=window.innerWidth;
    var y=st.y==null?vh-h-96:Math.max(8,Math.min(vh-h-8,st.y));
    el.style.top=y+'px';el.setAttribute('data-side',st.side);
    if(st.side==='none'){el.style.right='auto';el.style.left=Math.max(8,Math.min(vw-w-8,st.x))+'px';el.classList.remove('tucked');}
    else{el.style.left='';el.style.right='';}}
  function save(){try{localStorage.setItem(key,JSON.stringify(st));}catch(e){}}
  function docked(){return st.side!=='none';}
  function tuck(on){clearTimeout(timer);el.classList.toggle('tucked',!!on&&docked());}
  function later(){clearTimeout(timer);if(docked())timer=setTimeout(function(){tuck(true);},700);}
  el.addEventListener('pointerenter',function(e){if(e.pointerType==='mouse')tuck(false);});
  el.addEventListener('pointerleave',function(e){if(e.pointerType==='mouse'&&!d)later();});
  el.addEventListener('pointerdown',function(e){if(e.button>0)return;var r=el.getBoundingClientRect();
    d={x:e.clientX,y:e.clientY,l:r.left,t:r.top};moved=false;try{el.setPointerCapture(e.pointerId);}catch(_){}});
  el.addEventListener('pointermove',function(e){if(!d)return;var dx=e.clientX-d.x,dy=e.clientY-d.y;
    if(!moved&&Math.abs(dx)+Math.abs(dy)<5)return;
    if(!moved){moved=true;el.classList.add('moving');el.classList.remove('tucked');el.setAttribute('data-side','none');}
    el.style.right='auto';el.style.left=(d.l+dx)+'px';el.style.top=(d.t+dy)+'px';});
  function end(e){if(!d)return;var r=el.getBoundingClientRect();d=null;el.classList.remove('moving');
    if(moved){st.y=r.top;st.x=r.left;
      st.side=r.left<EDGE?'left':(r.right>window.innerWidth-EDGE?'right':'none');   // 碰到边才贴边，否则就停在松手的地方
      place();save();later();return;}
    if(el.classList.contains('tucked')){tuck(false);later();return;}                  // 触屏没有悬停：藏着时点一下先滑出来
    if(opts.onOpen)opts.onOpen(e);}
  el.addEventListener('pointerup',end);el.addEventListener('pointercancel',function(){d=null;el.classList.remove('moving');place();});
  window.addEventListener('resize',place);
  el._dockShow=function(on){if(on===!el.hidden)return;el.hidden=!on;if(on){place();el.classList.remove('tucked');later();}};
  place();if(docked())el.classList.add('tucked');};

// ── mlHScroll：同级选项排一行横向滚动。滚轮横滚（到头就把滚轮还给页面）、鼠标按住拖、两端渐隐。
window.mlHScroll=function(el){if(!el||el._hs)return;el._hs=1;el.classList.add('ml-hscroll');
  function fade(){var m=el.scrollWidth-el.clientWidth;el.classList.toggle('fade-l',el.scrollLeft>2);el.classList.toggle('fade-r',el.scrollLeft<m-2);}
  el.addEventListener('scroll',fade,{passive:true});
  if(window.ResizeObserver)new ResizeObserver(fade).observe(el);
  el.addEventListener('wheel',function(e){if(Math.abs(e.deltaX)>Math.abs(e.deltaY))return;      // 触控板自带横向分量，不接管
    var m=el.scrollWidth-el.clientWidth;if(m<=0)return;
    if((e.deltaY<0&&el.scrollLeft<=0)||(e.deltaY>0&&el.scrollLeft>=m-1))return;                // 到头：不拦，页面继续滚
    e.preventDefault();el.scrollLeft+=e.deltaY;},{passive:false});
  var d=null,dragged=false;
  el.addEventListener('pointerdown',function(e){if(e.pointerType!=='mouse'||e.button!==0)return;d={x:e.clientX,s:el.scrollLeft};dragged=false;});
  window.addEventListener('pointermove',function(e){if(!d)return;var dx=e.clientX-d.x;
    if(!dragged&&Math.abs(dx)<5)return;if(!dragged){dragged=true;el.classList.add('dragging');}
    el.scrollLeft=d.s-dx;});
  var dragEnd=0;
  window.addEventListener('pointerup',function(){if(!d)return;d=null;el.classList.remove('dragging');if(dragged)dragEnd=Date.now();dragged=false;});
  // 拖完那一下不算点击。用时间判断：click 和定时器谁先到不一定，原来用 setTimeout(0) 复位，拖完照样会点中
  el.addEventListener('click',function(e){if(Date.now()-dragEnd<350){e.stopPropagation();e.preventDefault();}},true);
  fade();setTimeout(fade,300);el._hsFade=fade;};

// ── mlCombo：能手填、也能从列表里点的下拉。input 外面套一层 .ml-combo。
// 原来用浏览器原生 <datalist>：它按框里已有的字过滤（框里是 deepseek-flash 就只剩这一项，「共 2 个」却只看到 1 个），
// 弹层位置和样式都改不了，会盖住下面的按钮。
window.mlCombo=function(input){if(!input)return null;if(input._combo)return input._combo;
  var wrap=document.createElement('div');wrap.className='ml-combo';input.parentNode.insertBefore(wrap,input);wrap.appendChild(input);
  var tg=document.createElement('button');tg.type='button';tg.className='ml-combo-tg';tg.tabIndex=-1;wrap.appendChild(tg);
  var list=document.createElement('div');list.className='ml-combo-list';wrap.appendChild(list);
  var items=[],typed=false,hi=-1;
  function draw(){var q=typed?input.value.trim().toLowerCase():'';
    var show=items.filter(function(x){return !q||x.toLowerCase().indexOf(q)>=0;});
    list.innerHTML='';hi=-1;
    show.forEach(function(x){var r=document.createElement('div');r.textContent=x;r.title=x;if(x===input.value)r.className='cur';
      r.addEventListener('mousedown',function(e){e.preventDefault();pick(x);});list.appendChild(r);});
    var cur=list.querySelector('.cur');if(cur)cur.scrollIntoView({block:'nearest'});}
  function open(){typed=false;wrap.classList.add('open');draw();}
  function close(){wrap.classList.remove('open');}
  function pick(x){input.value=x;close();input.dispatchEvent(new Event('change',{bubbles:true}));}
  tg.addEventListener('mousedown',function(e){e.preventDefault();if(wrap.classList.contains('open'))close();else{input.focus();open();}});
  input.addEventListener('input',function(){typed=true;if(!wrap.classList.contains('open'))wrap.classList.add('open');draw();});
  input.addEventListener('blur',close);
  input.addEventListener('keydown',function(e){var rows=list.children;
    if(e.key==='Escape'){close();return;}
    if(e.key==='ArrowDown'||e.key==='ArrowUp'){e.preventDefault();if(!wrap.classList.contains('open')){open();return;}
      if(!rows.length)return;if(hi>=0)rows[hi].classList.remove('hi');
      hi=(hi+(e.key==='ArrowDown'?1:-1)+rows.length)%rows.length;rows[hi].classList.add('hi');rows[hi].scrollIntoView({block:'nearest'});}
    if(e.key==='Enter'&&wrap.classList.contains('open')&&hi>=0){e.preventDefault();e.stopPropagation();pick(rows[hi].textContent);}});
  input._combo={set:function(a){items=(a||[]).slice();if(wrap.classList.contains('open'))draw();},open:open,close:close};
  return input._combo;};

// ── mlToast / mlArm（危险操作点两下：第一下变成「确认」，3 秒不点就还原。替掉原生 confirm）
window.mlToast=function(msg,ms){var t=document.createElement('div');t.className='ml-toast';t.textContent=msg;document.body.appendChild(t);
  setTimeout(function(){t.remove();},ms||2200);};
window.mlArm=function(btn,fn){if(btn._armed){clearTimeout(btn._armT);btn._armed=0;btn.classList.remove('armed');btn.textContent=btn._label;fn();return;}
  btn._armed=1;btn._label=btn.textContent;btn.textContent='确认';btn.classList.add('armed');
  btn._armT=setTimeout(function(){btn._armed=0;btn.classList.remove('armed');btn.textContent=btn._label;},3000);};
})();
