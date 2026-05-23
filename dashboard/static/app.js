// Dashboard: polls the bot for one state snapshot and redraws.
// Nothing here trades on its own; every order starts with a button press.

const POLL_MS = 2000;
const busy = new Set();   // opportunity and order ids with a request in flight
let state = null;

const $ = (id) => document.getElementById(id);

const escapeHtml = (text) =>
    String(text).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

function money(cents) {
    const sign = cents < 0 ? '-' : '';
    return `${sign}$${(Math.abs(cents) / 100).toFixed(2)}`;
}

// Small amounts read better in cents: 9¢, not $0.09.
const price = (cents) => (cents < 100 ? `${cents}¢` : money(cents));

function closesIn(iso) {
    if (!iso) return '';
    const hours = (new Date(iso) - Date.now()) / 36e5;
    if (hours < 1) return 'closes within the hour';
    if (hours < 48) return `closes in ${Math.round(hours)} hours`;
    return `closes in ${Math.round(hours / 24)} days`;
}

function setHtml(id, html) {
    const el = $(id);
    if (el.innerHTML !== html) el.innerHTML = html;
}

// --- actions ---

async function post(path, busyId) {
    if (busyId) busy.add(busyId);
    draw();
    try {
        await fetch(path, { method: 'POST', headers: { 'X-Kalshi-Bot': '1' } });
    } finally {
        if (busyId) busy.delete(busyId);
        await refresh();
    }
}

document.addEventListener('click', (event) => {
    const button = event.target.closest('button[data-action]');
    if (!button) return;
    const id = button.dataset.id;
    const encoded = encodeURIComponent(id || '');
    const paths = {
        trade: `/api/opportunities/${encoded}/trade`,
        skip: `/api/opportunities/${encoded}/skip`,
        cancel: `/api/orders/${encoded}/cancel`,
        pause: '/api/pause',
        resume: '/api/resume',
    };
    post(paths[button.dataset.action], id);
});

// --- drawing ---

function spreadTicket(o) {
    const { bid, ask } = o.numbers;
    const leg = o.legs[0];
    return `
        <div class="ruler" role="img" aria-label="Best bid ${bid} cents, best ask ${ask} cents">
            <span class="gap" style="left:${bid}%; width:${ask - bid}%"></span>
        </div>
        <div class="ruler-scale"><span>0¢</span><span>bid ${bid}¢, ask ${ask}¢</span><span>$1</span></div>
        <p class="plan">Bid ${price(leg.price_cents)} for ${leg.count} YES. Once it fills, the bot offers it
            back at the ask. Both filling keeps ${price(o.edge_cents)}. Resting orders usually pay no fee.</p>`;
}

function ladderTicket(o) {
    const { cost, fees, payout } = o.numbers;
    const buying = o.kind === 'ladder_buy';
    // Each segment is one bracket's YES price; the dark line marks $1.
    const yesPrices = o.legs.map((leg) => (buying ? leg.price_cents : 100 - leg.price_cents));
    const total = yesPrices.reduce((a, b) => a + b, 0);
    const scale = Math.max(total, 100);
    const segments = yesPrices.map((p) => `<span class="bracket" style="width:${(p / scale) * 100}%"></span>`).join('');
    const legs = o.legs.map((leg) =>
        `<span>${escapeHtml(leg.title || leg.ticker)} <b>${price(leg.price_cents)}</b></span>`).join('');

    const plan = buying
        ? `Buy YES on all ${o.legs.length} brackets for ${price(cost)}. One of them pays $1.
           After ${price(fees)} in fees that keeps ${price(o.edge_cents)}.`
        : `Buy NO on ${o.legs.length} brackets for ${money(cost)}. At most one can lose, so at least
           ${money(payout)} comes back. After ${price(fees)} in fees that keeps ${price(o.edge_cents)}.`;
    const caveat = buying
        ? `<p class="caveat">Only safe if one of these brackets has to win. Check on Kalshi that they cover every outcome.</p>`
        : '';

    return `
        <div class="ruler" role="img" aria-label="Bracket prices add up to ${total} cents against a 1 dollar payout">
            ${segments}<span class="dollar" style="left:${(100 / scale) * 100}%"></span>
        </div>
        <div class="ruler-scale"><span>0¢</span><span>brackets add up to ${price(total)}</span><span>${scale > 100 ? price(scale) : '$1'}</span></div>
        <p class="plan">${plan}</p>
        ${caveat}
        <div class="legs">${legs}</div>`;
}

function ticket(o) {
    const spread = o.kind === 'spread';
    const action = spread ? `Place bid at ${price(o.legs[0].price_cents)}` : `Buy all ${o.legs.length} legs`;
    const disabled = busy.has(o.id) || state.paused_because ? 'disabled' : '';
    const kind = { spread: 'Wide spread', ladder_buy: 'Ladder under $1', ladder_sell: 'Ladder over $1' }[o.kind];
    return `
        <article class="ticket ${spread ? '' : 'ladder'}">
            <div class="ticket-head">
                <div>
                    <div class="ticket-title"><a href="${escapeHtml(o.url)}" target="_blank" rel="noopener">${escapeHtml(o.title)}</a></div>
                    <div class="kind">${kind}, ${closesIn(o.closes_at)}</div>
                </div>
                <div class="edge">+${price(o.edge_cents)}</div>
            </div>
            ${spread ? spreadTicket(o) : ladderTicket(o)}
            <div class="ticket-actions">
                <button class="button" type="button" data-action="trade" data-id="${escapeHtml(o.id)}" ${disabled}>${action}</button>
                <button class="button quiet" type="button" data-action="skip" data-id="${escapeHtml(o.id)}">Skip</button>
            </div>
        </article>`;
}

function marketLink(item) {
    return `<a href="${escapeHtml(item.url)}" target="_blank" rel="noopener">${escapeHtml(item.title || item.ticker)}</a>`;
}

function signed(cents) {
    const tone = cents > 0 ? 'up' : cents < 0 ? 'down' : '';
    return `<span class="${tone}">${cents > 0 ? '+' : ''}${money(cents)}</span>`;
}

function positionRow(p) {
    const now = p.price_cents === null ? 'no current price yet' : `now ${price(p.price_cents)} each`;
    const paid = Math.round(p.cost_cents / p.count);
    return `
        <div class="row">
            <div>
                <div class="row-title">${marketLink(p)}</div>
                <div class="row-detail"><span class="side-${p.side}">${p.count} ${p.side.toUpperCase()}</span>
                    bought at ${price(paid)} for ${money(p.cost_cents)}, ${now}</div>
            </div>
            <div class="row-profit">${p.profit_cents === null ? '' : signed(p.profit_cents)}</div>
        </div>`;
}

// One block per strategy, so it is clear which ones are running and what each found.
function strategySection(scan) {
    const found = state.opportunities.filter((o) => o.strategy === scan.strategy);
    const misses = scan.near_misses.map((m) => `
        <li><a href="${escapeHtml(m.url)}" target="_blank" rel="noopener">${escapeHtml(m.title)}</a>
            <span>${escapeHtml(m.text)}</span></li>`).join('');
    const nothing = misses
        ? `<p class="empty">None mispriced right now. The closest:</p><ul class="misses">${misses}</ul>`
        : '<p class="empty">Nothing worth trading right now. New finds appear here.</p>';
    return `
        <section class="strategy">
            <h3>${escapeHtml(scan.label)} <span class="count">${found.length}</span></h3>
            <p class="scan-summary">${escapeHtml(scan.summary)}</p>
            ${found.map(ticket).join('') || nothing}
        </section>`;
}

function orderRow(o) {
    return `
        <div class="row">
            <div>
                <div class="row-title">${marketLink(o)}</div>
                <div class="row-detail"><span class="side-${o.side}">Buy ${o.remaining} ${o.side.toUpperCase()}</span>
                    at ${price(o.price_cents)}${o.managed ? ', managed by the bot' : ''}</div>
            </div>
            <button class="button quiet" type="button" data-action="cancel" data-id="${escapeHtml(o.order_id)}"
                ${busy.has(o.order_id) ? 'disabled' : ''}>Cancel</button>
        </div>`;
}

function banner() {
    if (state.paused_because) return `Trading is paused: ${state.paused_because}. Nothing will be placed until you resume.`;
    if (state.account_error) return `Could not read your Kalshi account: ${state.account_error}`;
    if (!state.live) return 'Dry run. Buttons show what would be sent, but no order reaches Kalshi. Start with --mode live to trade.';
    return '';
}

function draw() {
    if (!state) return;

    $('mode').textContent = state.live ? `Live on ${state.environment}` : 'Dry run';
    $('mode').classList.toggle('live', state.live);

    $('cash').textContent = money(state.balance_cents);
    setHtml('at-risk', `${money(state.exposure_cents)} <small>of ${money(state.exposure_limit_cents)}</small>`);
    setHtml('open-profit', signed(state.open_profit_cents));
    setHtml('session', signed(state.session_pnl_cents));

    const pause = $('pause');
    pause.textContent = state.paused_because ? 'Resume trading' : 'Pause and cancel all orders';
    pause.dataset.action = state.paused_because ? 'resume' : 'pause';
    pause.classList.toggle('resume', Boolean(state.paused_because));

    const message = banner();
    $('banner').hidden = !message;
    $('banner').textContent = message;

    setHtml('queue', state.scans.map(strategySection).join(''));

    const noAccount = '<p class="empty">Add your Kalshi API key to see your account here.</p>';
    setHtml('positions', state.positions.map(positionRow).join('')
        || (state.has_account ? '<p class="empty">No open positions.</p>' : noAccount));
    setHtml('orders', state.orders.map(orderRow).join('') || '<p class="empty">No resting orders.</p>');

    setHtml('activity', state.activity.map((a) => `
        <li><time>${new Date(a.time).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</time>
            <span class="${a.level}">${escapeHtml(a.text)}</span></li>`).join('')
        || '<li class="empty">Nothing yet.</li>');
}

async function refresh() {
    try {
        state = await (await fetch('/api/state')).json();
        draw();
    } catch (error) {
        $('banner').hidden = false;
        $('banner').textContent = 'Lost contact with the bot. Is run.py still running?';
    }
}

refresh();
setInterval(refresh, POLL_MS);
