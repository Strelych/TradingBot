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
w.eval(find('script').textContent);

function tick(i, side) {
  socket.onmessage({data: JSON.stringify({
    type: 'ticker_update', is_trading: true,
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
  tick(0, 'Sell');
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
