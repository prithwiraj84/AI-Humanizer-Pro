// ==========================================
//   SHARED UI HELPERS (loaded on every page)
// ==========================================

const escapeHtml = (value) => String(value ?? '').replace(/[&<>"']/g, c => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
));

// SQLite stores timestamps in UTC as "YYYY-MM-DD HH:MM:SS"
const parseUtc = (timestamp) => new Date(String(timestamp).replace(' ', 'T') + 'Z');

const prefersReducedMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;

function icon(name, cls = '') {
    return `<svg class="icon ${cls}" aria-hidden="true"><use href="#i-${name}"/></svg>`;
}

function toast(message, type = 'success') {
    const stack = document.getElementById('toastStack');
    if (!stack) return;
    const el = document.createElement('div');
    el.className = `toast toast-${type}`;
    el.setAttribute('role', type === 'error' ? 'alert' : 'status');
    el.innerHTML = `${icon(type === 'error' ? 'alert' : 'check-circle')}<span>${escapeHtml(message)}</span>`;
    stack.appendChild(el);
    setTimeout(() => {
        el.classList.add('is-leaving');
        el.addEventListener('animationend', () => el.remove(), { once: true });
    }, 3200);
}

// Animate a number from its previous value to `to`
function countUp(el, to, { decimals = 0, suffix = '', duration = 900 } = {}) {
    const from = parseFloat(el.dataset.value) || 0;
    el.dataset.value = to;
    const start = performance.now();
    const step = (now) => {
        const t = prefersReducedMotion() ? 1 : Math.min(1, (now - start) / duration);
        const eased = 1 - Math.pow(1 - t, 3);
        el.textContent = (from + (to - from) * eased).toLocaleString('en-US', { minimumFractionDigits: decimals, maximumFractionDigits: decimals }) + suffix;
        if (t < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
}

async function copyText(text, button) {
    try {
        await navigator.clipboard.writeText(text);
    } catch {
        // Clipboard API is unavailable on plain-HTTP origins; fall back to a hidden textarea
        const area = document.createElement('textarea');
        area.value = text;
        area.style.position = 'fixed';
        area.style.opacity = '0';
        document.body.appendChild(area);
        area.select();
        document.execCommand('copy');
        area.remove();
    }
    if (button && !button.dataset.copying) {
        const original = button.innerHTML;
        button.dataset.copying = '1';
        button.innerHTML = `${icon('check')}<span>Copied</span>`;
        setTimeout(() => {
            button.innerHTML = original;
            delete button.dataset.copying;
        }, 1600);
    }
}

// Light syntax colouring for <pre data-lang="json|code"> blocks (strings, keys, numbers)
function highlightCode(pre) {
    const src = pre.textContent;
    const isJson = pre.dataset.lang === 'json';
    const pattern = isJson
        ? /("(?:\\.|[^"\\])*")(\s*:)?|\b(true|false|null)\b|-?\b\d+(?:\.\d+)?\b/g
        : /("(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')|\b(true|false|True|False|null)\b/g;
    let html = '';
    let last = 0;
    let match;
    while ((match = pattern.exec(src))) {
        html += escapeHtml(src.slice(last, match.index));
        if (isJson && match[1]) {
            html += `<span class="${match[2] ? 'tok-key' : 'tok-str'}">${escapeHtml(match[1])}</span>${match[2] ? escapeHtml(match[2]) : ''}`;
        } else if (match[1]) {
            html += `<span class="tok-str">${escapeHtml(match[1])}</span>`;
        } else if (match[isJson ? 3 : 2]) {
            html += `<span class="tok-bool">${escapeHtml(match[0])}</span>`;
        } else {
            html += `<span class="tok-num">${escapeHtml(match[0])}</span>`;
        }
        last = pattern.lastIndex;
    }
    pre.innerHTML = html + escapeHtml(src.slice(last));
}

// Tabbed code blocks: <div data-tabs> with .code-tab[data-tab] buttons and [data-panel] panes
function initCodeTabs(root = document) {
    root.querySelectorAll('[data-tabs]').forEach(group => {
        const tabs = group.querySelectorAll('.code-tab');
        const panels = group.querySelectorAll('[data-panel]');
        tabs.forEach(tab => tab.addEventListener('click', () => {
            tabs.forEach(t => {
                t.classList.toggle('active', t === tab);
                t.setAttribute('aria-selected', t === tab);
            });
            panels.forEach(p => { p.hidden = p.dataset.panel !== tab.dataset.tab; });
        }));
    });
}

// "On this page" sidebar: highlights the section in view and scrolls smoothly to clicked sections
function initScrollspy(linkSelector = '.docs-nav a', sectionSelector = '.doc-section') {
    const links = document.querySelectorAll(linkSelector);
    const observer = new IntersectionObserver((entries) => {
        entries.forEach(entry => {
            if (!entry.isIntersecting) return;
            links.forEach(link => link.classList.toggle('active', link.getAttribute('href') === `#${entry.target.id}`));
        });
    }, { rootMargin: '-90px 0px -65% 0px' });
    document.querySelectorAll(sectionSelector).forEach(section => observer.observe(section));

    links.forEach(link => link.addEventListener('click', (e) => {
        e.preventDefault();
        document.querySelector(link.getAttribute('href'))
            .scrollIntoView({ behavior: prefersReducedMotion() ? 'auto' : 'smooth', block: 'start' });
        history.replaceState(null, '', link.getAttribute('href'));
    }));
}

// Copies the visible <pre> inside the .code block that holds the button
function copyCode(button) {
    const block = button.closest('.code');
    const pre = [...block.querySelectorAll('pre')].find(p => !p.hidden);
    copyText(pre.textContent, button);
}

// ==========================================
//   PAYMENTS (Razorpay Checkout, loaded only when someone buys)
// ==========================================

let razorpayScript = null;

function loadRazorpay() {
    razorpayScript = razorpayScript || new Promise((resolve, reject) => {
        const script = document.createElement('script');
        script.src = 'https://checkout.razorpay.com/v1/checkout.js';
        script.onload = resolve;
        script.onerror = () => {
            razorpayScript = null;
            reject(new Error('Could not load the payment window. Check your connection and try again.'));
        };
        document.head.appendChild(script);
    });
    return razorpayScript;
}

// productId: 'pro', 'pro_yearly', 'topup', ... `autopay` starts a Razorpay Subscription (auto-renewal)
// instead of a one-time order; `coupon` applies to one-time orders only.
async function buyPlan(productId, button, { coupon = '', autopay = false } = {}) {
    const label = button.innerHTML;
    button.disabled = true;
    button.innerHTML = '<span class="spinner"></span><span>Opening checkout…</span>';
    try {
        const response = await fetch(autopay ? '/api/billing/subscribe' : '/api/billing/order', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(autopay ? { product: productId } : { product: productId, coupon })
        });
        if (response.status === 401) {
            window.location.href = '/signup?next=/pricing';
            return;
        }
        const order = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(order.error || 'Could not start checkout. Please try again.');
        if (order.free) {
            // A 100% coupon: nothing to pay, already granted
            window.location.href = '/dashboard?paid=1';
            return;
        }

        await loadRazorpay();
        // Razorpay's window covers the page and reports back through these callbacks, so the button
        // is restored right after opening (Razorpay can also fail with its own alert and no callback)
        const options = {
            key: order.key_id,
            name: document.querySelector('meta[name="application-name"]')?.content || document.title,
            description: order.description,
            prefill: order.prefill,
            theme: { color: '#16171B' },
        };
        const checkout = new Razorpay(autopay
            ? { ...options, subscription_id: order.subscription_id, handler: (p) => confirmPayment(p, '/api/billing/verify-subscription') }
            : { ...options, order_id: order.order_id, amount: order.amount, currency: order.currency, handler: (p) => confirmPayment(p) });
        checkout.on('payment.failed', (failure) => {
            toast((failure.error && failure.error.description) || 'The payment failed. You have not been charged.', 'error');
        });
        checkout.open();
    } catch (e) {
        toast(e.message, 'error');
    } finally {
        button.disabled = false;
        button.innerHTML = label;
    }
}

async function confirmPayment(payment, endpoint = '/api/billing/verify') {
    try {
        const response = await fetch(endpoint, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payment)
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.error || 'We could not confirm the payment yet.');
        window.location.href = '/dashboard?paid=1';
    } catch (e) {
        toast(`${e.message} If you were charged, your plan will activate within a few minutes.`, 'error');
    }
}

// ==========================================
//   PRICING CARDS (pricing page and landing page)
// ==========================================

const pricingState = { cycle: 'monthly', coupon: null };

function formatMoney(amount, currency) {
    const value = amount / 100;
    const digits = Number.isInteger(value) ? 0 : 2;
    const symbol = { INR: '₹', USD: '$' }[currency] || `${currency} `;
    return symbol + value.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

// Same rule as the server: whole-unit discount rounded down, never below the ₹1 / $1 minimum charge
function discountedAmount(amount, percent) {
    let result = amount - Math.floor(amount * percent / 100);
    if (result > 0 && result < 100) result = Math.min(amount, 100);
    return result;
}

function productFor(card) {
    const plan = card.dataset.plan;
    return plan === 'topup' || pricingState.cycle === 'monthly' ? plan : `${plan}_${pricingState.cycle}`;
}

function renderPricing() {
    const root = document.getElementById('pricingCards');
    if (!root) return;
    const { cycle, coupon } = pricingState;
    root.querySelectorAll('[data-monthly]').forEach(el => {
        el.textContent = el.dataset[cycle] || ' ';
    });
    root.querySelectorAll('[data-amount-monthly]').forEach(card => {
        const amount = Number(card.dataset[cycle === 'monthly' ? 'amountMonthly' : 'amountYearly']);
        const was = card.querySelector('.price-was');
        const price = card.querySelector('.amount');
        const applies = coupon && coupon.products.includes(productFor(card)) && !autopayOn(card);
        const discounted = applies ? discountedAmount(amount, coupon.percent_off) : amount;
        was.hidden = discounted === amount;
        was.textContent = formatMoney(amount, root.dataset.currency);
        price.textContent = formatMoney(discounted, root.dataset.currency);
        const unit = card.querySelector('.plan-unit');
        if (unit && discounted !== amount) {
            unit.textContent = unitLine(card, cycle, discounted, root.dataset.currency);
        }
    });
}

// The line under a plan's price, for a discounted price (same rules as billing.pricing_for on the server)
function unitLine(card, cycle, amount, currency) {
    const monthlyRequests = Number(card.dataset.requestsMonthly);
    if (cycle === 'monthly' && card.dataset.unit) return card.dataset.unit;
    if (cycle === 'monthly' || card.dataset.plan === 'topup') {
        return amount * 1000 >= monthlyRequests
            ? `About ${formatMoney(Math.round(amount / monthlyRequests * 1000), currency)} per 1,000 requests`
            : ' ';
    }
    const perMonth = currency === 'INR' ? Math.round(amount / 1200) * 100 : Math.round(amount / 12);
    const saving = Number(card.dataset.amountMonthly) * 12 - amount;
    return `${formatMoney(perMonth, currency)} a month, billed yearly · save ${formatMoney(saving, currency)}`;
}

function autopayOn(card) {
    const toggle = document.getElementById('autopayToggle');
    return Boolean(toggle && toggle.checked && card.dataset.plan !== 'topup');
}

function buyFromCard(button) {
    const card = button.closest('[data-plan]');
    const autopay = autopayOn(card);
    buyPlan(productFor(card), button, { coupon: autopay || !pricingState.coupon ? '' : pricingState.coupon.code, autopay });
}

(() => {
    const root = document.getElementById('pricingCards');
    if (!root) return;

    // Buy buttons on the cards (no inline handlers: pages with ads use a stricter policy)
    root.addEventListener('click', (e) => {
        const button = e.target.closest('[data-buy-card]');
        if (button) buyFromCard(button);
    });
    // #pro, #topup, and the old #editor and #api links: briefly mark the card they point to
    const markFromHash = () => {
        const target = document.getElementById(window.location.hash.slice(1));
        const card = target && root.contains(target) ? target.closest('.plan') : null;
        if (!card) return;
        card.classList.remove('is-target');
        requestAnimationFrame(() => card.classList.add('is-target'));
    };
    markFromHash();
    window.addEventListener('hashchange', markFromHash);

    initSegmented(document.getElementById('cycleControl'), (cycle) => {
        pricingState.cycle = cycle;
        renderPricing();
    });
    const autopay = document.getElementById('autopayToggle');
    if (autopay) autopay.addEventListener('change', renderPricing);

    const form = document.getElementById('couponForm');
    if (!form) return;
    form.addEventListener('submit', async (e) => {
        e.preventDefault();
        const input = document.getElementById('couponCode');
        const status = document.getElementById('couponStatus');
        const button = document.getElementById('couponBtn');
        const code = input.value.trim().toUpperCase();
        if (!code) {
            pricingState.coupon = null;
            status.textContent = '';
            renderPricing();
            return;
        }
        button.disabled = true;
        try {
            const response = await fetch('/api/billing/coupon', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ coupon: code })
            });
            const data = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(data.error || 'That coupon code isn\'t valid.');
            pricingState.coupon = data;
            input.value = data.code;
            status.textContent = `${data.code}: ${data.percent_off}% off ${data.summary}.` +
                (autopay && autopay.checked ? ' Coupons apply to one-time payments, not auto-renewal.' : '');
            status.classList.remove('is-error');
        } catch (error) {
            pricingState.coupon = null;
            status.textContent = error.message;
            status.classList.add('is-error');
        } finally {
            button.disabled = false;
            renderPricing();
        }
    });
})();

// Segmented control: slide the thumb under the checked option
function initSegmented(control, onChange) {
    const thumb = control.querySelector('.segmented-thumb');
    const move = () => {
        const label = control.querySelector('input:checked + label');
        if (!label || !thumb) return;
        thumb.style.width = `${label.offsetWidth}px`;
        thumb.style.transform = `translateX(${label.offsetLeft}px)`;
    };
    control.addEventListener('change', () => {
        move();
        if (onChange) onChange(control.querySelector('input:checked').value);
    });
    window.addEventListener('resize', move);
    if (thumb) {
        thumb.style.transition = 'none';
        move();
        requestAnimationFrame(() => { thumb.style.transition = ''; });
    }
    if (document.fonts) document.fonts.ready.then(move);
    return move;
}

// Sticky nav gets a hairline border once the page scrolls; --header-h keeps the sidebar just below it
(() => {
    const nav = document.querySelector('.nav');
    if (!nav) return;
    const onScroll = () => nav.classList.toggle('is-scrolled', window.scrollY > 4);
    onScroll();
    window.addEventListener('scroll', onScroll, { passive: true });
    const setHeight = () => document.documentElement.style.setProperty('--header-h', `${nav.offsetHeight}px`);
    if ('ResizeObserver' in window) new ResizeObserver(setHeight).observe(nav);
    setHeight();
})();

// The announcement bar (admin page, Site tab): shown until dismissed
(() => {
    const bar = document.querySelector('[data-announce]');
    if (!bar) return;
    const key = `announce:${bar.dataset.announce}`;
    try { if (localStorage.getItem(key)) return; } catch { /* private mode: show it */ }
    bar.hidden = false;
    bar.querySelector('[data-announce-close]').addEventListener('click', () => {
        bar.hidden = true;
        try { localStorage.setItem(key, '1'); } catch { /* nothing to remember it in */ }
    });
})();

// The desktop sidebar: full width or an icon rail, remembered on this device
(() => {
    const toggle = document.querySelector('[data-sidebar-toggle]');
    if (!toggle) return;
    const root = document.documentElement;
    const sync = () => {
        const rail = root.classList.contains('sidebar-rail');
        toggle.setAttribute('aria-expanded', String(!rail));
        toggle.title = rail ? 'Expand the sidebar' : 'Collapse the sidebar';
        toggle.querySelector('span').textContent = rail ? 'Expand' : 'Collapse';
    };
    toggle.addEventListener('click', () => {
        root.classList.toggle('sidebar-rail');
        try { localStorage.setItem('sidebar', root.classList.contains('sidebar-rail') ? 'rail' : 'full'); } catch { /* not remembered */ }
        sync();
        window.dispatchEvent(new Event('resize'));
    });
    sync();
})();

// ==========================================
//   MENUS: "Free tools", the account menu and the phone menu
// ==========================================

function closeMenus(except = null) {
    document.querySelectorAll('[data-menu]').forEach(menu => {
        if (menu === except) return;
        const button = menu.querySelector('[data-menu-button]');
        const panel = menu.querySelector('[data-menu-panel]');
        if (panel && !panel.hidden) {
            panel.hidden = true;
            button.setAttribute('aria-expanded', 'false');
        }
    });
}

(() => {
    document.querySelectorAll('[data-menu]').forEach(menu => {
        const button = menu.querySelector('[data-menu-button]');
        const panel = menu.querySelector('[data-menu-panel]');
        button.addEventListener('click', (e) => {
            e.stopPropagation();
            const open = panel.hidden;
            closeMenus(menu);
            panel.hidden = !open;
            button.setAttribute('aria-expanded', String(open));
            if (open) {
                menu.dispatchEvent(new CustomEvent('menu:open'));
                const first = panel.querySelector('a, button:not([hidden])');
                if (first && e.detail === 0) first.focus();   // keyboard: into the menu
            }
        });
        panel.addEventListener('keydown', (e) => {
            const items = [...panel.querySelectorAll('a, button:not([hidden])')];
            const i = items.indexOf(document.activeElement);
            if (e.key === 'ArrowDown') { e.preventDefault(); items[(i + 1) % items.length].focus(); }
            if (e.key === 'ArrowUp') { e.preventDefault(); items[(i - 1 + items.length) % items.length].focus(); }
        });
    });
    document.addEventListener('click', (e) => { if (!e.target.closest('[data-menu]')) closeMenus(); });

    // The phone menu: opened by the top bar's ☰ or the bottom bar's "More"
    // It is a fixed layer below the top bar, so opening it never moves or resizes the page.
    const sheet = document.getElementById('navSheet');
    const backdrop = document.querySelector('.sheet-backdrop');
    const openers = [...document.querySelectorAll('[data-sheet-open]')];
    const burger = document.querySelector('.nav-burger');
    let sheetOpener = null;
    const setSheet = (open, opener) => {
        if (!sheet || open === !sheet.hidden) return;
        if (open) {
            // Start below the top bar wherever it is (an announcement above it moves it down until you scroll)
            const header = document.querySelector('.nav');
            const top = header ? Math.max(0, Math.round(header.getBoundingClientRect().bottom)) : 0;
            document.documentElement.style.setProperty('--sheet-top', `${top}px`);
            sheetOpener = opener || null;
        }
        sheet.hidden = !open;
        if (backdrop) backdrop.hidden = !open;
        openers.forEach(button => {
            button.setAttribute('aria-expanded', String(open));
            button.classList.toggle('is-open', open);
        });
        if (burger) burger.innerHTML = icon(open ? 'x' : 'menu');
        document.body.classList.toggle('sheet-open', open);
        if (open) {
            const first = sheet.querySelector('a, button:not([hidden])');
            if (first) first.focus({ preventScroll: true });
        } else if (sheetOpener && document.activeElement && sheet.contains(document.activeElement)) {
            sheetOpener.focus({ preventScroll: true });
        }
    };
    openers.forEach(button => button.addEventListener('click', () => setSheet(sheet.hidden, button)));
    if (backdrop) backdrop.addEventListener('click', () => setSheet(false));
    if (sheet) sheet.addEventListener('click', (e) => { if (e.target.closest('a[href]')) setSheet(false); });
    window.addEventListener('resize', () => { if (window.innerWidth > 860) setSheet(false); });

    document.addEventListener('keydown', (e) => {
        if (e.key !== 'Escape') return;
        const open = document.querySelector('[data-menu] [data-menu-panel]:not([hidden])');
        if (open) {
            closeMenus();
            open.closest('[data-menu]').querySelector('[data-menu-button]').focus();
        }
        if (sheet && !sheet.hidden) setSheet(false);
    });

    // Account menu: words left, read when it opens
    const wordsLeft = document.querySelector('[data-words-left]');
    if (wordsLeft) {
        wordsLeft.closest('[data-menu]').addEventListener('menu:open', async () => {
            try {
                const response = await fetch('/api/editor/quota');
                if (!response.ok) throw new Error();
                wordsLeft.textContent = quotaLine(await response.json());
            } catch { wordsLeft.textContent = ''; }
        });
    }
})();

// "4,200 words left today · 2,000 bonus" for the editor's allowance (engage.allowance on the server)
function quotaLine(q) {
    if (!q || q.unlimited) return 'Unlimited words';
    const bonus = q.bonus ? ` · ${q.bonus.toLocaleString()} bonus` : '';
    return `${q.daily_left.toLocaleString()} of ${q.daily_limit.toLocaleString()} words left today${bonus}`;
}

// ==========================================
//   INSTALLABLE APP (service worker + install button)
// ==========================================

let installPrompt = null;

// Which browser this is, for the install steps (only Chrome, Edge, Samsung Internet and Opera offer their own
// install prompt; Safari, Firefox and every iPhone browser need a menu step)
function installPlatform() {
    const ua = navigator.userAgent;
    const ios = /iPad|iPhone|iPod/.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
    if (ios) return /CriOS|FxiOS|EdgiOS/.test(ua) ? 'ios-other' : 'ios-safari';
    if (/Android/.test(ua)) {
        if (/Firefox/.test(ua)) return 'android-firefox';
        if (/SamsungBrowser/.test(ua)) return 'android-samsung';
        return 'android-chrome';
    }
    if (/Firefox/.test(ua)) return 'desktop-firefox';
    if (/Edg\//.test(ua)) return 'desktop-edge';
    if (/Chrome|Chromium|OPR\//.test(ua)) return 'desktop-chrome';
    if (/Safari/.test(ua)) return 'desktop-safari';
    return 'other';
}

const INSTALL_STEPS = {
    'ios-safari': ['Tap the <strong>Share</strong> button (the square with an arrow) in the toolbar.',
                   'Scroll down and tap <strong>Add to Home Screen</strong>.', 'Tap <strong>Add</strong>.'],
    'ios-other': ['Tap the <strong>Share</strong> button (in the address bar or the menu).',
                  'Tap <strong>Add to Home Screen</strong>. If it isn’t listed, open this page in Safari and use Share there.',
                  'Tap <strong>Add</strong>.'],
    'android-chrome': ['Tap the <strong>⋮</strong> menu at the top right.',
                       'Tap <strong>Install app</strong> (or <strong>Add to Home screen</strong>, then <strong>Install</strong>).'],
    'android-samsung': ['Tap the <strong>☰</strong> menu at the bottom.', 'Tap <strong>Add page to</strong>, then <strong>Home screen</strong>.'],
    'android-firefox': ['Tap the <strong>⋮</strong> menu.', 'Tap <strong>Add to Home screen</strong> (or <strong>Install</strong>).'],
    'desktop-chrome': ['Click the <strong>install icon</strong> at the right end of the address bar (a screen with a down arrow).',
                       'Or open the <strong>⋮</strong> menu, then <strong>Cast, save and share</strong> → <strong>Install page as app</strong>.'],
    'desktop-edge': ['Click the <strong>App available</strong> icon at the right end of the address bar.',
                     'Or open the <strong>…</strong> menu, then <strong>Apps</strong> → <strong>Install this site as an app</strong>.'],
    'desktop-safari': ['In the menu bar, choose <strong>File</strong> → <strong>Add to Dock</strong> (macOS Sonoma or later).'],
    'desktop-firefox': ['Firefox on a computer can’t install websites as apps.',
                        'Open this page in <strong>Chrome</strong> or <strong>Edge</strong> and install it from there, or bookmark it.'],
    'other': ['Open your browser’s menu and look for <strong>Install app</strong> or <strong>Add to Home screen</strong>.',
              'If there isn’t one, open this page in Chrome, Edge or (on iPhone) Safari.'],
};

function isInstalledApp() {
    return window.matchMedia('(display-mode: standalone)').matches || window.matchMedia('(display-mode: minimal-ui)').matches
        || navigator.standalone === true;
}

function showInstallHelp() {
    let modal = document.getElementById('installHelp');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'installHelp';
        modal.className = 'modal';
        modal.setAttribute('role', 'dialog');
        modal.setAttribute('aria-modal', 'true');
        modal.setAttribute('aria-labelledby', 'installHelpTitle');
        document.body.appendChild(modal);
        modal.addEventListener('click', (e) => { if (e.target === modal || e.target.closest('[data-install-close]')) closeInstallHelp(); });
        document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && modal.classList.contains('active')) closeInstallHelp(); });
    }
    const platform = installPlatform();
    const insecure = !window.isSecureContext;
    const steps = insecure ? [
        'This page was opened on a plain <strong>http://</strong> address, and browsers only install apps from secure <strong>https://</strong> addresses.',
        `Open <strong>${escapeHtml('https://' + location.host + location.pathname)}</strong> instead, then choose Install app again.`,
    ] : INSTALL_STEPS[platform];
    modal.innerHTML = `
        <div class="modal-dialog install-help">
            <div class="modal-head">
                <div class="modal-icon"><svg class="icon icon-lg" aria-hidden="true"><use href="#i-download"/></svg></div>
                <div class="modal-title" id="installHelpTitle">${insecure ? 'Installing needs a secure address' : 'Install AI Humanizer'}</div>
                <p class="modal-desc">${insecure ? 'The app can’t be installed from this address.'
                    : 'It opens in its own window, like any other app, with a home-screen or desktop icon.'}</p>
            </div>
            <div class="modal-body">
                <ol class="install-steps">${steps.map(s => `<li>${s}</li>`).join('')}</ol>
                ${!insecure && ['desktop-chrome', 'desktop-edge', 'android-chrome'].includes(platform) ? `
                <p class="hint">No install option? You may have dismissed it earlier, or the app is already installed: look for AI Humanizer in your apps.</p>` : ''}
            </div>
            <div class="modal-foot"><button class="btn btn-primary" type="button" data-install-close>Got it</button></div>
        </div>`;
    requestAnimationFrame(() => modal.classList.add('active'));
    modal.querySelector('[data-install-close]').focus();
}

function closeInstallHelp() {
    const modal = document.getElementById('installHelp');
    if (modal) modal.classList.remove('active');
}

(() => {
    // Service workers need HTTPS (or localhost); the worker keeps an offline page and the app shell
    if ('serviceWorker' in navigator && window.isSecureContext) {
        const register = () => navigator.serviceWorker.register('/sw.js').catch(() => {});
        if (document.readyState === 'complete') register(); else window.addEventListener('load', register);
    }
    const buttons = () => document.querySelectorAll('[data-install]');
    // The menu and phone-menu entries are always there (unless this already is the installed app): with the
    // browser's own prompt where it has one, else with the steps for this browser. The top-bar button shows only
    // when a one-click prompt is ready
    const show = () => {
        buttons().forEach(b => { b.hidden = isInstalledApp() || (b.classList.contains('install-btn') && !installPrompt); });
        const card = document.getElementById('installCard');     // the dashboard's "Use it like an app"
        if (card) card.hidden = isInstalledApp();
    };
    show();
    window.addEventListener('beforeinstallprompt', (e) => {
        e.preventDefault();
        installPrompt = e;
        show();
    });
    window.addEventListener('appinstalled', () => {
        installPrompt = null;
        buttons().forEach(b => { b.hidden = true; });
        closeInstallHelp();
        toast('Installed. Open AI Humanizer from your home screen or app list.');
    });
    document.addEventListener('click', async (e) => {
        const button = e.target.closest('[data-install]');
        if (!button) return;
        closeMenus();
        const burger = document.querySelector('[data-sheet-open]');
        if (button.closest('#navSheet') && burger) burger.click();     // close the phone menu first
        if (!installPrompt) {
            showInstallHelp();
            return;
        }
        const prompt = installPrompt;
        installPrompt = null;
        prompt.prompt();
        const { outcome } = await prompt.userChoice.catch(() => ({}));
        if (outcome !== 'accepted') toast('Not installed. You can install it any time from this menu.');
        show();
    });
})();

// ==========================================
//   BROWSER NOTIFICATIONS (opt-in, for long rewrites)
// ==========================================

const notifySupported = () => 'Notification' in window;

async function askNotifyPermission() {
    if (!notifySupported()) return 'unsupported';
    if (Notification.permission !== 'default') return Notification.permission;
    try { return await Notification.requestPermission(); } catch { return 'denied'; }
}

// Shown only while the tab is in the background; clicking it brings the tab back
function notify(title, body) {
    if (!notifySupported() || Notification.permission !== 'granted' || document.visibilityState === 'visible') return;
    try {
        const n = new Notification(title, { body, icon: '/static/img/icon-192.png', tag: 'humanizer-result' });
        n.onclick = () => { window.focus(); n.close(); };
    } catch { /* some mobile browsers only allow notifications from the service worker */ }
}

// --- CHECKERS (AI detector, grammar, plagiarism): run a check, following a background job if the server starts one ---
const countWordsQuick = (text) => (String(text).match(/[^\s]+/g) || []).length;

async function runCheck(url, body, { onProgress, form = false } = {}) {
    const init = form
        ? { method: 'POST', body }
        : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
    const fail = (data, status) => {
        const error = new Error(data.error || (status === 429 ? 'Too many checks. Please wait a moment.' : 'The check failed. Please try again.'));
        error.code = data.code; error.status = status;
        return error;
    };
    const response = await fetch(url, init);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw fail(data, response.status);
    if (response.status !== 202 || !data.status_url) return data;
    let wait = 900;
    for (;;) {
        await new Promise(resolve => setTimeout(resolve, wait));
        wait = Math.min(2500, wait + 300);
        const r = await fetch(data.status_url, { cache: 'no-store' });
        const d = await r.json().catch(() => ({}));
        if (!r.ok) throw fail(d, r.status);
        if (d.status === 'running') { if (onProgress) onProgress(d.progress || 0, d.queued); continue; }
        return d;
    }
}

// Text handed from the editor to a checker ("Check for AI", "Check grammar", "Check plagiarism")
function takeHandoff() {
    try {
        const text = sessionStorage.getItem('tools:prefill');
        if (text) sessionStorage.removeItem('tools:prefill');
        return text || '';
    } catch { return ''; }
}
function handOff(text, url) {
    try { sessionStorage.setItem('tools:prefill', text); } catch {}
    window.location.href = url;
}

// --- ADS (Google AdSense, ads.py): only on pages that show them, never for Pro ---
(() => {
    if (!document.body.classList.contains('has-ads')) return;
    // Fixed spots (templates/_ad.html): start each unit; fold a spot away when no ad comes for it
    const units = document.querySelectorAll('.ad-slot ins.adsbygoogle');
    const fold = (ins) => ins.closest('.ad-slot').classList.add('is-empty');
    if (units.length) {
        window.adsbygoogle = window.adsbygoogle || [];
        units.forEach(() => { try { window.adsbygoogle.push({}); } catch (e) { /* a unit AdSense refused */ } });
        const watch = new MutationObserver(records => records.forEach(r => {
            if (r.target.getAttribute('data-ad-status') === 'unfilled') fold(r.target);
        }));
        units.forEach(ins => watch.observe(ins, { attributes: true, attributeFilter: ['data-ad-status'] }));
        // Still untouched after a while: the ad script was blocked or didn't load
        setTimeout(() => units.forEach(ins => { if (!ins.hasAttribute('data-adsbygoogle-status')) fold(ins); }), 10000);
    }
    // Auto ads may add an anchor ad fixed to the bottom of the screen: lift the phone bottom bar, the menu and toasts
    // above it (--ad-anchor-h) so it never covers them
    const root = document.documentElement;
    let frame = 0;
    const measure = () => {
        frame = 0;
        let height = 0;
        document.querySelectorAll('ins.adsbygoogle[data-anchor-status]').forEach(ins => {
            const rect = ins.getBoundingClientRect();
            if (ins.getAttribute('data-anchor-status') !== 'dismissed' && rect.height > 0 &&
                rect.bottom >= window.innerHeight - 2 && rect.top > window.innerHeight / 2) {
                height = Math.max(height, Math.round(window.innerHeight - rect.top));
            }
        });
        const value = height ? `${height}px` : '';
        if (root.style.getPropertyValue('--ad-anchor-h') !== value) {
            if (value) root.style.setProperty('--ad-anchor-h', value); else root.style.removeProperty('--ad-anchor-h');
        }
    };
    const later = () => { if (!frame) frame = requestAnimationFrame(measure); };
    new MutationObserver(later).observe(document.body, {
        childList: true, subtree: true, attributes: true, attributeFilter: ['data-anchor-status', 'style', 'data-anchor-shown'],
    });
    window.addEventListener('resize', later);
})();
