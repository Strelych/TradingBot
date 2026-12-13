'use strict';
const $ = id => document.getElementById(id);
const clock = (ts, date=false, seconds=false) => new Date(ts*1000).toLocaleString('ru-RU', {
  timeZone:'Europe/Moscow', ...(date ? {day:'2-digit', month:'2-digit'} : {}),
  hour:'2-digit', minute:'2-digit', ...(seconds ? {second:'2-digit'} : {})
});
const fmt = (n, digits=2) => n == null ? '—' : n.toLocaleString('ru-RU', {
  minimumFractionDigits:digits, maximumFractionDigits:digits
});
const price = n => n == null ? '—' : fmt(n, n>=100 ? 2 : n>=1 ? 4 : n>=0.01 ? 6 : 8);
const signed = (n,digits=2) => n==null ? '—' : (n>0?'+':'')+fmt(n,digits);
const tone = n => n>0?'up':n<0?'down':'';
const duration = s => Math.floor(s/60)+' мин '+Math.floor(s%60)+' с';
const pnl = n => [signed(n),tone(n)];
const side = p => p.side==='Buy'?['Long','up']:['Short','down'];
const sum = rows => rows.reduce((v,t)=>v+t.pnl,0);
const put = (id,val,color='') => {
  $(id).textContent=val;
  $(id).className=color;
};
let latest, range=0, pointer=null, failed=false;

function table(id,columns,rows,empty){
  if(!rows.length){
    const msg=document.createElement('div');
    msg.className='empty';
    msg.textContent=empty;
    $(id).replaceChildren(msg);
    return;
  }
  const el=document.createElement('table');
  for(const [index,row] of [columns,...rows].entries()){
    const tr=el.insertRow();
    for(const value of row){
      const td=document.createElement(index?'td':'th');
      const [text,style,bar]=Array.isArray(value)?value:[value];
      td.className=style||'';
      if(bar){
        const progress=document.createElement('progress');
        progress.max=bar.target;
        progress.value=Math.min(bar.count,bar.target);
        progress.setAttribute('aria-label',bar.strategy+' '+bar.side);
        td.append(progress);
      }
      td.append(document.createTextNode(text??'—'));
      tr.append(td);
    }
  }
  $(id).replaceChildren(el);
}

function draw(){
  if(!latest)return;
  const canvas=$('chart'), w=canvas.clientWidth, h=canvas.clientHeight;
  const k=Math.min(devicePixelRatio||1,3);
  canvas.width=Math.round(w*k);canvas.height=Math.round(h*k);
  const c=canvas.getContext('2d');
  c.scale(k,k);c.font='11px system-ui';c.fillStyle='#bad0dd';
  const points=latest.curve.filter(p=>!range||p[0]>=latest.time-range*60);
  if(latest.equity!=null && (!points.length||points.at(-1)[0]<latest.time))
    points.push([latest.time,latest.equity,latest.drawdown]);
  if(points.length<2){c.fillText('Накапливаем данные для графика',6,60);return}
  const start=points[0][0], end=points.at(-1)[0], values=points.map(p=>p[1]);
  const lo=Math.min(...values), hi=Math.max(...values), margin=Math.max(.02,(hi-lo)*.12);
  const min=lo-margin,max=hi+margin, right=w-66;
  const X=t=>6+(t-start)/(end-start)*(right-6), Y=n=>10+(max-n)/(max-min)*(h-39);
  for(let i=0;i<4;i++){
    const v=max-(max-min)*i/3, y=Y(v);
    c.strokeStyle='#ffffff21';c.beginPath();c.moveTo(6,y);c.lineTo(right,y);c.stroke();
    c.textAlign='right';c.fillText(fmt(v),w-1,y+4);
    const t=start+(end-start)*i/3;
    c.textAlign=i===0?'left':i===3?'right':'center';c.fillText(clock(t),X(t),h-6);
  }
  const fill=c.createLinearGradient(0,0,0,h-28);
  fill.addColorStop(0,'#52e3bd4d');fill.addColorStop(1,'#52e3bd00');
  c.beginPath();points.forEach(([ts,v])=>c.lineTo(X(ts),Y(v)));
  c.lineWidth=2;c.strokeStyle='#58e2bf';c.stroke();
  c.lineTo(right,h-29);c.lineTo(6,h-29);c.closePath();c.fillStyle=fill;c.fill();
  const point=pointer==null?points.at(-1):points.reduce((a,b)=>
    Math.abs(X(a[0])-pointer)<Math.abs(X(b[0])-pointer)?a:b);
  const [ts,value]=point;
  c.strokeStyle='#d2f7ee77';c.lineWidth=1;c.beginPath();c.moveTo(X(ts),8);c.lineTo(X(ts),h-28);c.stroke();
  c.fillStyle='#78f5d2';c.beginPath();c.arc(X(ts),Y(value),4,0,2*Math.PI);c.fill();
  put('cursor',clock(ts,false,true)+' МСК · '+fmt(value)+' USDT');
  put('chart-note','Макс. просадка на графике '+fmt(Math.max(...points.map(p=>p[2]))*100)+'%');
}

function render(d){
  const a=d.account, gain=d.equity==null?null:d.equity-a.initial_balance;
  put('equity',fmt(d.equity));
  put('change',gain==null?'Нет оценки':signed(gain)+' USDT  ·  '+signed(100*gain/a.initial_balance)+'%',tone(gain));
  put('start','С '+clock(a.start_time,true)+' МСК');
  put('initial',fmt(a.initial_balance)+' USDT');
  put('closed',...pnl(a.total_pnl));
  put('unreal',...pnl(gain==null?null:d.positions.reduce((s,p)=>s+p.current_pnl,0)));
  put('dd',d.drawdown==null?'—':fmt(d.drawdown*100)+'%');
  put('count',a.total_trades);
  put('wr',a.total_trades?fmt(a.winning_trades*100/a.total_trades,1)+'%':'—');
  const losses=-sum(d.trades.filter(t=>t.pnl<0));
  put('pf',losses?fmt(sum(d.trades.filter(t=>t.pnl>0))/losses):'—');
  put('pos-num',d.positions.length);put('ord-num',d.orders.length);
  table('positions',['Пара','Сторона','Стратегия','Объём','Вход','Сейчас','В позиции','PnL, USDT'],
    d.positions.map(p=>[p.symbol,side(p),p.strategy,fmt(p.qty,4),price(p.entry_price),
      price(p.current_price),duration(Math.max(0,d.time-p.entry_time)),pnl(p.current_pnl)]),'Открытых позиций нет');
  table('orders',['Пара','Сторона','Стратегия','Объём','Лимит','Bid / Ask','Ожидание'],
    d.orders.map(p=>[p.symbol,side(p),p.strategy,fmt(p.qty,4),price(p.price),price(p.current_price),
      duration(p.age_sec)]),'Нет ожидающих заявок');
  table('trades',['Пара','Закрыта, МСК','Сторона','Стратегия','Вход','Выход','PnL, USDT'],
    d.trades.map(t=>[t.symbol,clock(t.exit_timestamp,true),side(t),t.strategy,price(t.entry_price),
      price(t.exit_price),pnl(t.pnl)]),'Здесь появятся сделки после закрытия позиций');
  const strategies=[...new Set(d.learning.map(s=>s.strategy).concat(d.trades.map(t=>t.strategy)))];
  table('results',['Стратегия','Сделки','В плюсе','Доля прибыльных','PnL, USDT'],strategies.map(name=>{
    const rows=d.trades.filter(t=>t.strategy===name),wins=rows.filter(t=>t.pnl>0).length;
    return [name,rows.length,wins,rows.length?fmt(100*wins/rows.length,1)+'%':'—',pnl(rows.length?sum(rows):null)];
  }),'Пока нет данных');
  table('training',['Стратегия','Направление','Набор выборки','Зачтено','Итог, R','Этап'],
    d.learning.map(r=>[r.strategy,side(r),[r.count+' / '+r.target,'',r],r.total,
      r.total?[signed(r.net,3),tone(r.net)]:'—',r.stage]),'Пока нет данных');
  put('mode',d.practice?'Учебные входы включены':'Входы по строгому допуску');
  draw();
}

function statusLine(){
  const stale=failed||!latest||!latest.fresh||Date.now()/1000-latest.time>15;
  put('status',latest?(stale?'Последние данные':latest.running?'В работе':'Входы приостановлены')+
    ' · '+clock(latest.time,false,true)+' МСК':'Нет данных',stale?'':'ok');
  $('stale').hidden=!stale;
  $('stale').textContent=latest?'Обновления задерживаются. Показан последний полученный снимок.':'Ожидаем данные от сервера…';
}
async function refresh(){
  try{
    const response=await fetch('/snapshot.json',{cache:'no-store',signal:AbortSignal.timeout(6000)});
    if(!response.ok)throw Error();
    latest=await response.json();render(latest);failed=false;
  }catch{failed=true}
  statusLine();setTimeout(refresh,document.hidden?15000:3000);
}
for(const btn of document.querySelectorAll('button')){
  btn.onclick=()=>{
    for(const b of btn.parentElement.querySelectorAll('button'))b.setAttribute('aria-pressed',String(b===btn));
    if(btn.dataset.page){
      for(const id of ['book','history','strategies'])$(id).hidden=id!==btn.dataset.page;
    }else{range=Number(btn.dataset.range);draw()}
  };
}
$('chart').onpointermove=e=>{pointer=e.offsetX;draw()};
$('chart').onpointerleave=()=>{pointer=null;draw()};
window.addEventListener('resize',draw);
setInterval(statusLine,3000);
refresh();
