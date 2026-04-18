// SSE client, table rendering, kill switch controls, equity chart

let killSwitchActive = false;
let tradingActive = false;
let equityChart = null;

// --- SSE Connection ---
function connectSSE() {
    const source = new EventSource('/api/stream');

    source.addEventListener('update', (e) => {
        const data = JSON.parse(e.data);
        updateDashboard(data);
        setStatus('connected');
    });

    source.onerror = () => {
        setStatus('disconnected');
        setTimeout(() => {
            source.close();
            connectSSE();
        }, 3000);
    };
}

function setStatus(state) {
    const dot = document.getElementById('status-dot');
    const text = document.getElementById('status-text');
    if (state === 'connected') {
        dot.className = 'status-dot active';
        text.textContent = 'Connected';
    } else {
        dot.className = 'status-dot danger';
        text.textContent = 'Disconnected';
    }
}

// --- Dashboard Update ---
function updateDashboard(data) {
    if (data.status) updateStatus(data.status);
    if (data.positions) updateTable('positions', data.positions, renderPositionRow);
    if (data.orders) updateTable('orders', data.orders, renderOrderRow);
    if (data.fills) updateTable('fills', data.fills, renderFillRow);
    if (data.strategy_stats) updateTable('strategy', data.strategy_stats, renderStrategyRow);
    if (data.risk_events) updateTable('risk', data.risk_events, renderRiskRow);
    if (data.pnl) updateEquityChart(data.pnl);
    if (data.manual_tickers !== undefined) renderManualTickers(data.manual_tickers);
}

function updateStatus(status) {
    // Mode badge
    const modeBadge = document.getElementById('mode-badge');
    modeBadge.textContent = status.mode.toUpperCase();
    modeBadge.className = status.mode === 'live' ? 'pill pill-red' : 'pill pill-blue';

    // Env badge
    const envBadge = document.getElementById('env-badge');
    envBadge.textContent = status.environment.toUpperCase();

    // Balance
    document.getElementById('metric-balance').textContent = formatCents(status.balance_cents);

    // Kill switch
    killSwitchActive = status.kill_switch;
    const killBtn = document.getElementById('kill-btn');
    if (killSwitchActive) {
        killBtn.className = 'kill-btn px-4 py-2 rounded-lg font-semibold text-sm bg-red-600 text-white';
        killBtn.textContent = 'RESUME TRADING';
    } else {
        killBtn.className = 'kill-btn px-4 py-2 rounded-lg font-semibold text-sm bg-slate-700 text-slate-300 hover:bg-red-600 hover:text-white';
        killBtn.textContent = 'KILL SWITCH';
    }

    // Trading active state
    tradingActive = status.trading_active;
    const startBtn = document.getElementById('start-btn');
    const stopBtn = document.getElementById('stop-btn');
    const tradingPill = document.getElementById('trading-status-pill');

    if (tradingActive) {
        startBtn.classList.add('hidden');
        stopBtn.classList.remove('hidden');
        tradingPill.textContent = 'RUNNING';
        tradingPill.className = 'pill pill-green';
    } else {
        startBtn.classList.remove('hidden');
        stopBtn.classList.add('hidden');
        tradingPill.textContent = 'STOPPED';
        tradingPill.className = 'pill pill-gray';
    }
}

// --- Table Rendering ---
function updateTable(name, rows, renderFn) {
    const tbody = document.getElementById(`${name}-table`);
    const empty = document.getElementById(`${name}-empty`);

    if (!rows || rows.length === 0) {
        tbody.innerHTML = '';
        if (empty) empty.classList.remove('hidden');
        return;
    }

    if (empty) empty.classList.add('hidden');
    tbody.innerHTML = rows.map(renderFn).join('');
}

function marketCell(ticker, event_ticker, title) {
    const label = title || ticker;
    const series = (event_ticker || ticker).split('-')[0];
    const url = `https://kalshi.com/markets/${series}`;
    return `<a href="${url}" target="_blank" class="text-blue-400 hover:text-blue-300 underline">${label}</a>
        <div class="text-xs text-slate-500 font-mono">${ticker}
            <button onclick="fetchOrderbook('${ticker}')" class="ml-2 text-blue-500 hover:text-blue-300">[book]</button>
        </div>`;
}

function renderPositionRow(p) {
    const pnlClass = p.realized_pnl_cents >= 0 ? 'text-green-400' : 'text-red-400';
    const cost = p.avg_price_cents.toFixed(0);
    // Status: holding YES = waiting for sell, holding NO = netting in progress, 0/0 = flat
    let status = '';
    if (p.yes_count > 0 && p.no_count === 0) {
        status = '<span class="pill pill-yellow">BUY FILLED → SELL</span>';
    } else if (p.yes_count > 0 && p.no_count > 0) {
        status = '<span class="pill pill-blue">NETTING</span>';
    } else {
        status = '<span class="pill pill-green">FLAT</span>';
    }
    return `<tr>
        <td>${marketCell(p.ticker, p.event_ticker, p.title)}</td>
        <td>${status}</td>
        <td>${p.yes_count > 0 ? p.yes_count + ' YES @ ' + cost + 'c' : '-'}</td>
        <td class="${pnlClass}">${formatCents(p.realized_pnl_cents)}</td>
    </tr>`;
}

function renderOrderRow(o) {
    const statusPill = {
        'filled': 'pill-green',
        'resting': 'pill-yellow',
        'pending': 'pill-yellow',
        'canceled': 'pill-gray',
        'partial': 'pill-blue',
    }[o.status] || 'pill-gray';

    return `<tr>
        <td class="text-xs text-slate-400">${formatTime(o.created_at)}</td>
        <td>${marketCell(o.ticker, o.event_ticker, o.title)}</td>
        <td class="text-xs">${o.strategy}</td>
        <td><span class="pill ${o.side === 'yes' ? 'pill-green' : 'pill-red'}">${o.side}</span></td>
        <td>${o.action}</td>
        <td>${o.price_cents}c</td>
        <td>${o.count}</td>
        <td><span class="pill ${statusPill}">${o.status}</span></td>
    </tr>`;
}

function renderFillRow(f) {
    return `<tr>
        <td class="text-xs text-slate-400">${formatTime(f.created_at)}</td>
        <td>${marketCell(f.ticker, f.event_ticker, f.title)}</td>
        <td><span class="pill ${f.side === 'yes' ? 'pill-green' : 'pill-red'}">${f.side}</span></td>
        <td>${f.action}</td>
        <td>${f.price_cents}c</td>
        <td>${f.count}</td>
        <td>${f.fee_cents}c</td>
    </tr>`;
}

function renderStrategyRow(s) {
    const pnlClass = s.net_pnl_cents >= 0 ? 'text-green-400' : 'text-red-400';
    return `<tr>
        <td class="font-semibold">${s.strategy}</td>
        <td>${s.signals_generated}</td>
        <td>${s.orders_placed}</td>
        <td>${s.orders_filled}</td>
        <td class="${pnlClass}">${formatCents(s.net_pnl_cents)}</td>
    </tr>`;
}

function renderRiskRow(r) {
    return `<tr>
        <td class="text-xs text-slate-400">${formatTime(r.created_at)}</td>
        <td><span class="pill pill-red">${r.event_type}</span></td>
        <td class="text-sm">${r.reason}</td>
    </tr>`;
}

// --- Equity Chart ---
function updateEquityChart(pnlData) {
    const reversed = [...pnlData].reverse();
    const labels = reversed.map(p => formatTime(p.created_at));
    const values = reversed.map(p => p.equity_cents / 100);

    if (!equityChart) {
        const ctx = document.getElementById('equity-chart').getContext('2d');
        equityChart = new Chart(ctx, {
            type: 'line',
            data: {
                labels: labels,
                datasets: [{
                    label: 'Equity ($)',
                    data: values,
                    borderColor: '#3b82f6',
                    backgroundColor: 'rgba(59, 130, 246, 0.1)',
                    fill: true,
                    tension: 0.3,
                    pointRadius: 0,
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                scales: {
                    x: {
                        display: true,
                        ticks: { color: '#64748b', maxTicksLimit: 8 },
                        grid: { color: '#1e293b' },
                    },
                    y: {
                        ticks: { color: '#64748b', callback: v => '$' + v.toFixed(2) },
                        grid: { color: '#1e293b' },
                    }
                },
                plugins: {
                    legend: { display: false },
                }
            }
        });
    } else {
        equityChart.data.labels = labels;
        equityChart.data.datasets[0].data = values;
        equityChart.update('none');
    }

    // Update daily PnL metric
    if (pnlData.length > 0) {
        const latest = pnlData[0];
        const el = document.getElementById('metric-daily-pnl');
        el.textContent = formatCents(latest.daily_pnl_cents);
        el.className = 'metric-value ' + (latest.daily_pnl_cents >= 0 ? 'text-green-400' : 'text-red-400');

        // Update positions count
        document.getElementById('metric-positions').textContent =
            document.querySelectorAll('#positions-table tr').length;
    }

    // Update orders count
    document.getElementById('metric-orders').textContent =
        document.querySelectorAll('#orders-table tr').length;
}

// --- Kill Switch ---
async function toggleKillSwitch() {
    const action = killSwitchActive ? 'deactivate' : 'activate';

    if (!killSwitchActive) {
        if (!confirm('Are you sure you want to activate the kill switch? This will cancel all orders and stop trading.')) {
            return;
        }
    }

    try {
        const res = await fetch(`/api/kill_switch/${action}`, { method: 'POST' });
        const data = await res.json();
        console.log('Kill switch:', data);
    } catch (e) {
        console.error('Kill switch error:', e);
    }
}

// --- Orderbook Viewer ---
async function fetchOrderbook(tickerParam) {
    const ticker = tickerParam || document.getElementById('ob-ticker').value.trim();
    if (!ticker) return;

    // Use inline viewer if called from position row, otherwise use bottom viewer
    const useInline = !!tickerParam;
    const container = useInline ? document.getElementById('inline-orderbook') : null;
    const display = useInline ? document.getElementById('inline-ob-content') : document.getElementById('orderbook-display');

    if (useInline) {
        container.classList.remove('hidden');
        document.getElementById('ob-title').textContent = ticker;
    }
    display.textContent = 'Loading...';

    try {
        const res = await fetch(`/api/orderbook/${ticker}`);
        const data = await res.json();

        if (data.error) {
            display.textContent = 'Error: ' + data.error;
            return;
        }

        let html = '';

        // Summary bar at top
        if (data.best_yes_bid !== null && data.best_yes_ask !== null) {
            html += `<div class="flex gap-4 mb-3 p-2 bg-slate-900 rounded text-sm">
                <span>Bid: <span class="text-green-400 font-bold">${data.best_yes_bid}c</span></span>
                <span>Ask: <span class="text-red-400 font-bold">${data.best_yes_ask}c</span></span>
                <span>Spread: <span class="text-yellow-400 font-bold">${data.spread}c</span></span>
            </div>`;
        }

        html += '<div class="grid grid-cols-2 gap-4">';

        // YES bids
        html += '<div><div class="text-green-400 font-semibold mb-2">YES Bids</div>';
        if (data.yes_bids && data.yes_bids.length) {
            data.yes_bids.sort((a, b) => b.price - a.price);
            data.yes_bids.forEach(l => {
                html += `<div class="flex justify-between text-xs py-0.5"><span>${l.price}c</span><span class="text-slate-400">${l.quantity}</span></div>`;
            });
        } else {
            html += '<div class="text-slate-500 text-xs">Empty</div>';
        }
        html += '</div>';

        // NO bids (= YES asks)
        html += '<div><div class="text-red-400 font-semibold mb-2">NO Bids (YES Asks)</div>';
        if (data.no_bids && data.no_bids.length) {
            data.no_bids.sort((a, b) => b.price - a.price);
            data.no_bids.forEach(l => {
                const yesAsk = 100 - l.price;
                html += `<div class="flex justify-between text-xs py-0.5"><span>${l.price}c <span class="text-slate-600">(ask ${yesAsk}c)</span></span><span class="text-slate-400">${l.quantity}</span></div>`;
            });
        } else {
            html += '<div class="text-slate-500 text-xs">Empty</div>';
        }
        html += '</div></div>';

        display.innerHTML = html;
    } catch (e) {
        display.textContent = 'Error: ' + e.message;
    }
}

// --- Helpers ---
function formatCents(cents) {
    if (cents === null || cents === undefined) return '$0.00';
    const dollars = cents / 100;
    const sign = dollars < 0 ? '-' : '';
    return sign + '$' + Math.abs(dollars).toFixed(2);
}

function formatTime(ts) {
    if (!ts) return '-';
    try {
        const d = new Date(ts + (ts.includes('Z') || ts.includes('+') ? '' : 'Z'));
        return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    } catch {
        return ts;
    }
}

// --- Trading Start/Stop ---
async function startTrading() {
    const btn = document.getElementById('start-btn');
    btn.disabled = true;
    btn.textContent = 'Starting...';
    try {
        const res = await fetch('/api/trading/start', { method: 'POST' });
        const data = await res.json();
        console.log('Start trading:', data);
    } catch (e) {
        console.error('Start trading error:', e);
    } finally {
        btn.disabled = false;
        btn.textContent = 'Start Trading';
    }
}

async function stopTrading() {
    if (!confirm('Stop trading? This will cancel all open orders.')) return;
    const btn = document.getElementById('stop-btn');
    btn.disabled = true;
    btn.textContent = 'Stopping...';
    try {
        const res = await fetch('/api/trading/stop', { method: 'POST' });
        const data = await res.json();
        console.log('Stop trading:', data);
    } catch (e) {
        console.error('Stop trading error:', e);
    } finally {
        btn.disabled = false;
        btn.textContent = 'Stop Trading';
    }
}

// --- Manual Tickers ---
async function addManualTicker() {
    const input = document.getElementById('manual-ticker-input');
    const ticker = input.value.trim().toUpperCase();
    if (!ticker) return;

    try {
        const res = await fetch('/api/manual_tickers', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ticker }),
        });
        const data = await res.json();
        if (data.error) {
            console.error('Add ticker error:', data.error);
            return;
        }
        input.value = '';
    } catch (e) {
        console.error('Add ticker error:', e);
    }
}

async function removeManualTicker(ticker) {
    try {
        await fetch(`/api/manual_tickers/${ticker}`, { method: 'DELETE' });
    } catch (e) {
        console.error('Remove ticker error:', e);
    }
}

function renderManualTickers(tickers) {
    const list = document.getElementById('manual-tickers-list');
    const empty = document.getElementById('manual-tickers-empty');

    if (!tickers || tickers.length === 0) {
        list.innerHTML = '';
        empty.classList.remove('hidden');
        return;
    }

    empty.classList.add('hidden');
    list.innerHTML = tickers.map(t => `
        <span class="inline-flex items-center gap-1 bg-slate-700 text-slate-200 px-3 py-1 rounded-full text-sm font-mono">
            ${t}
            <button onclick="removeManualTicker('${t}')"
                class="text-slate-400 hover:text-red-400 ml-1 text-xs font-bold">&times;</button>
        </span>
    `).join('');
}

// --- Init ---
connectSSE();
