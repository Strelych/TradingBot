// Node 20 with jsdom@26 installed: node tests/panel_stream.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const dom = new JSDOM(fs.readFileSync(path.join(__dirname, '../web_ui.html'), 'utf8'), {
  url: 'http://localhost:8765', runScripts: 'outside-only',
});
const w = dom.window;
const find = selector => w.document.querySelector(selector);
let socket;
const errors = [];
w.WebSocket = class { constructor() { socket = this; } };
w.console.error = (...args) => errors.push(args);
w.eval(find('script').textContent+'\nwindow.testView={hRow,money,aggRows,renderGrid,renderPullback,renderPilot,renderV16};');

function tick(i, side) {
  socket.onmessage({data: JSON.stringify({
    type: 'ticker_update', is_trading: true,
    stats: {daily_trades:31,daily_trade_limit:0,total_trades:38,initial_balance:500,total_pnl:0,daily_pnl:0},
    data: {
      ZETAUSDT: {breakout: {active: !!side, side, range_pct: 0.04, vol_ratio: 7}},
      XRPUSDT: {price: 100 + i},
    },
    open_positions: [{
      key: 'XRPUSDT', symbol: 'XRPUSDT', side: 'Buy',
      current_price: 100 + i, current_pnl: i, hold_time_sec: 3600 + i,
    }],
    pending_orders: [{
      order_id: 1, symbol: 'SOLUSDT', side: 'Buy',
      price: 99, current_price: 100 + i, age_sec: i,
    }],
  })});
}

try {
  const {hRow,money,aggRows}=w.testView;
  const pb={accepted:3,long:1,short:2,wins:1,r:-1,stress:-1.3,independent:2,independent_r:-.5};
  w.testView.renderPullback({start:100,max_cost_r:.25,pending:0,excluded:1,outcomes:{base:pb,cost:{...pb,accepted:2,r:.5}}});
  assert.match(find('#pb-table').textContent,/-1.500/);
  w.testView.renderPullback(null);
  assert.equal(find('#pb-table').textContent,'');
  const gridRow={placed:2,pending:0,cancelled:1,filled:1,partial:0,fill_rate:.5,avg_wait:12.43,
    equity:500.01,positions:0,trades:31,daily_trades:31,daily_trade_limit:0,net:.01,avg_r:.04,dd:.002,stress:-.001,
    move30:[-.002,1],move60:[0,0],missed:0,reasons:{'смена стороны':1},blocked:{}};
  const probe={...gridRow, open:[],blocked:{'Проверка':5}};
  const research={...probe,orders:[],checks:{days:false},independent:3,active:1};
  w.testView.renderV16({start:200,last:300,gaps:0,ready:.99,capital_only:true,
    books:{alpha:research,maker:research,selective:research,adaptive_exit:research},
    recent:[],curve:[[200,500,500,500,500],[300,501,499,500,500]],forecasts:[
      {side:'Sell',symbol:'SOLUSDT',strategy:'TREND',forecast:{bps:{60:-3.7},stable:.4}}],
    fees:{maker:.0005,taker:.001},reference:{maker:.0002,taker:.00055},
    matched:{rules:{base:{wins:0}},finished:0,pending:1,excluded:0},
    execution:{samples:2,fills:0,pending:1,excluded:0,brier:null,groups:{}},
    ml:{checked:245,counts:{},models:{Buy:{training:180,validation:29,rejected:172}}}});
  assert.equal(find('#v16-content').hidden,false);
  assert.match(find('#v16-books').textContent,/Adaptive Exit/);
  assert.match(find('#v16-errors').textContent,/180/);
  assert.match(find('#v16-forecast').textContent,/-3.7/);
  assert.equal(w.document.querySelectorAll('#v16-chart polyline').length,4);
  assert.ok(!find('#v16-content').textContent.includes('NaN'));
  w.testView.renderV16(null);
  assert.equal(find('#v16-content').hidden,true);
  w.testView.renderPilot({start:200,last:300,gaps:0,books:{pilot:probe,grid3:probe,pullback2:probe},
    recent:[],curve:[[200,500,500,500],[300,501,499,500]],choices:[],ml:{training:630,validation:129}});
  assert.equal(find('#pilot-content').hidden,false);
  assert.match(find('#pilot-books').textContent,/PULLBACK v2/);
  assert.match(find('#pilot-books').textContent,/без лимита/);
  assert.match(find('#pilot-ml').textContent,/630/);
  assert.equal(w.document.querySelectorAll('#pilot-chart polyline').length,3);
  w.testView.renderPilot(null);
  assert.equal(find('#pilot-content').hidden,true);
  w.testView.renderGrid({variants:{base:gridRow,A:gridRow,B:gridRow,C:gridRow},recent:[],hold:120,threshold:.15});
  assert.equal(find('#grid-content').hidden,false);
  assert.match(find('#grid-orders').textContent,/50.000%/);
  assert.match(find('#grid-pnl').textContent,/-0.0010/);
  assert.match(find('#grid-pnl').textContent,/31 · без лимита/);
  assert.equal(w.dailyTrades({daily_trades:29,daily_trade_limit:30}),'29 / 30');
  assert.match(w.policyText({reason:'research_daily_trade_limit',body:{effective:0}}),/GRID.*без лимита/);
  assert.match(find('#grid-reasons').textContent,/-0.200%/);
  w.testView.renderGrid(null);
  assert.equal(find('#grid-content').hidden,true);
  const cases=[['BTCUSDT',-.00110825729999,'-$0.0011'],['ALGOUSDT',-.002214159379,'-$0.0022'],['ENAUSDT',-.01317086735999,'-$0.0132']];
  for(const [symbol,pnl,expected] of cases){
    const row=hRow({symbol,pnl,qty:.001,entry_price:47000,exit_price:46900,margin_used:23.5,gross_pnl:.1,exit_reason:'TRAILING_STOP',timestamp:1,exit_timestamp:2});
    assert(row.includes(expected)&&row.includes('Плечо: 2×')&&row.includes('TRAILING_STOP'));
  }
  assert.equal(aggRows(cases.map(([symbol,pnl])=>({symbol,pnl,gross_pnl:.09}))).be,3);
  assert.equal(aggRows([{pnl:.00001},{pnl:-.00001}]).wr,50);
  assert.equal(money(-.00001),'-＜$0.0001');
  tick(0, 'Sell');
  assert.match(find('#stat-trades-day').textContent,/31 · без лимита/);
  const badge = find('.m-bo');
  assert(badge.classList.contains('down'));
  tick(1, 'Buy');
  assert.equal(find('.m-bo'), badge);
  assert(!badge.classList.contains('down'));
  tick(2, null);
  assert.equal(badge.style.display, 'none');
  tick(3, 'Sell');
  assert.equal(errors.length, 0);
  assert.match(find('.d-now').textContent, /103/);
  assert.match(find('.pnl').textContent, /3\.00/);
  assert.match(find('.d-time').textContent, /03с/);
  assert.match(find('.pending-age').textContent, /3с/);
  assert.match(find('.pending-quote').textContent, /Ask: .*103/);
  assert.match(find('.pending-gap').textContent, /3\.883%/);
  // A damaged market card must not freeze the next symbol or the account.
  badge.remove();
  tick(4, 'Sell');
  assert.equal(errors.length, 1);
  assert.match(find('[data-key="XRPUSDT"].market-card .price').textContent, /104/);
  assert.match(find('.d-now').textContent, /104/);
  assert.match(find('.pending-age').textContent, /4с/);
  socket.onmessage({data: JSON.stringify({
    type: 'ticker_update', data: {}, open_positions: [], pending_orders: [],
  })});
  assert.equal(find('.position-card'), null);
  assert.equal(find('.pending-card'), null);
  console.log('Panel stream OK');
} finally {
  w.close();
}
