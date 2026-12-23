/**
 * Tests for the list syncing in index.html: waiting ticks, error handling and
 * the order in which live events and responses arrive.
 *
 * Run with: npm test
 *
 * The page's own script runs here against small stand-ins for Vue and the
 * browser, so there is nothing to install. Timers never fire: tests reply to
 * requests and call resync() themselves, which keeps the ordering exact.
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';

const html = readFileSync(new URL('./index.html', import.meta.url), 'utf8');
const pageScript = html.slice(html.lastIndexOf('<script>') + '<script>'.length, html.lastIndexOf('</script>'));

const LIST = 'abc12';
const MILK = 1;
const EGGS = 2;

/** localStorage, with keys as own properties like the real one. Share one between tabs. */
class FakeStorage {
    getItem(key) { return Object.hasOwn(this, key) ? this[key] : null; }
    setItem(key, value) { this[key] = String(value); }
    removeItem(key) { delete this[key]; }
}

function snapshot(revision, { milk = false, eggs = false } = {}) {
    return {
        list_id: LIST,
        supermarket: 'tesco',
        supermarket_display: 'Tesco',
        revision,
        groups: [{
            area: 'dairy',
            area_display: 'Dairy & Eggs',
            items: [
                { id: MILK, name: 'Milk', quantity: null, checked: milk },
                { id: EGGS, name: 'Eggs', quantity: null, checked: eggs }
            ]
        }]
    };
}

const settle = async () => {
    for (let i = 0; i < 5; i++) await new Promise(resolve => setImmediate(resolve));
};

/** Load the page as one browser tab. */
function openTab(storage = new FakeStorage(), path = `/${LIST}`) {
    const requests = [];
    const tab = { storage, requests, streams: [] };
    const location = { pathname: path, search: '', origin: 'http://test' };

    class Vue {
        constructor({ data, computed, methods, created, mounted }) {
            Object.assign(this, data);
            for (const [name, get] of Object.entries(computed)) Object.defineProperty(this, name, { get });
            for (const [name, method] of Object.entries(methods)) this[name] = method.bind(this);
            this.$refs = {};
            tab.page = this;
            created.call(this);
            mounted.call(this);
        }
        $set(object, key, value) { object[key] = value; }
        $delete(object, key) { delete object[key]; }
        $nextTick(callback) { callback(); }
    }

    class EventSource {
        static CLOSED = 2;
        readyState = 1;
        listeners = {};
        constructor() { tab.streams.push(this); }
        addEventListener(type, listener) { this.listeners[type] = listener; }
        close() { this.readyState = EventSource.CLOSED; }
    }

    const window = {
        location,
        localStorage: storage,
        history: { pushState: (state, title, url) => { location.pathname = url; } },
        addEventListener() {}
    };
    vm.runInNewContext(pageScript, {
        Vue, EventSource, AbortController, URLSearchParams, window,
        document: { hidden: false, addEventListener() {} },
        navigator: { onLine: true },
        console: { info() {}, log() {}, error() {} },
        setTimeout: () => 1, clearTimeout() {}, setInterval() {},
        fetch: (url, options = {}) => new Promise((resolve, reject) => {
            requests.push({ url, method: options.method || 'GET', body: options.body, resolve, reject });
        })
    });

    const take = async method => {
        await settle();
        assert.ok(requests.length, `expected a ${method} request`);
        const request = requests.shift();
        assert.equal(request.method, method);
        return request;
    };
    /** Answer the oldest open request. A string body stands for a page that isn't from the app. */
    tab.reply = async (method, status, body) => {
        const request = await take(method);
        const text = typeof body === 'string' ? body : JSON.stringify(body);
        request.resolve({ ok: status < 400, status, text: async () => text });
        await settle();
        return request;
    };
    tab.loseSignal = async method => {
        (await take(method)).reject(new TypeError('Load failed'));
        await settle();
    };
    tab.event = (revision, itemId, checked) => tab.streams.at(-1).listeners['list-change']({
        data: JSON.stringify({ type: 'item.updated', revision, item_id: itemId, checked })
    });
    tab.tap = async itemId => {
        tab.page.toggleItem(tab.page.findItem(itemId));
        await settle();
    };
    tab.isTicked = itemId => tab.page.findItem(itemId).checked;
    return tab;
}

async function openLoadedTab(revision = 10, storage) {
    const tab = openTab(storage);
    await tab.reply('GET', 200, snapshot(revision));
    return tab;
}

const sentTo = request => Number(request.url.split('/').at(-1));

test('a tick made without signal survives a reload and is sent afterwards', async () => {
    const tab = await openLoadedTab();
    await tab.tap(MILK);
    await tab.loseSignal('PUT');
    assert.ok(tab.isTicked(MILK));
    assert.match(tab.page.offlineMessage, /^No signal since .+ 1 change saved here/);

    const reopened = openTab(tab.storage);
    await settle();
    assert.ok(reopened.isTicked(MILK));
    const request = await reopened.reply('PUT', 200, { success: true, revision: 11 });
    assert.equal(sentTo(request), MILK);
    assert.deepEqual(JSON.parse(request.body), { checked: true });
    await reopened.reply('GET', 200, snapshot(11, { milk: true }));

    assert.equal(reopened.page.offlineMessage, '');
    const later = openTab(tab.storage);
    await later.reply('GET', 200, snapshot(11, { milk: true }));
    assert.equal(later.requests.length, 0);
});

const NOT_FROM_THE_APP = [
    ['a JSON 403', 403, { detail: 'Forbidden' }],
    ['a JSON 401', 401, { error: 'login required' }],
    ['a JSON 404 from a gateway', 404, { message: 'no route' }],
    ['a plain text 404', 404, '404 page not found'],
    ['a JSON 500', 500, { detail: 'boom' }],
    ['a wifi login page', 200, '<html>Welcome</html>'],
    ['unrelated JSON', 200, { status: 'login' }],
    ['a JSON null', 200, null]
];

for (const [name, status, body] of NOT_FROM_THE_APP) {
    test(`${name} never discards a tick or a saved list`, async () => {
        const tab = await openLoadedTab();
        await tab.tap(MILK);
        await tab.reply('PUT', status, body);
        assert.ok(tab.isTicked(MILK));
        assert.match(tab.page.offlineMessage, /1 change saved here/);

        // The same answer when loading the list
        tab.page.resync();
        await tab.reply('PUT', 200, { success: true, revision: 11 });
        await tab.reply('GET', status, body);
        assert.equal(tab.page.listId, LIST);
        assert.notEqual(tab.page.offlineMessage, '');

        const reopened = openTab(tab.storage);
        await settle();
        assert.ok(reopened.isTicked(MILK));
    });
}

test('a tick for an item that was removed is dropped and the list refreshed', async () => {
    const tab = await openLoadedTab();
    await tab.tap(MILK);
    await tab.reply('PUT', 404, { detail: 'Item not found' });
    await tab.reply('GET', 200, snapshot(11));
    assert.equal(tab.requests.length, 0);
    assert.equal(tab.page.offlineMessage, '');
});

test('a list the app says is gone is forgotten', async () => {
    const tab = await openLoadedTab();
    tab.page.resync();
    await tab.reply('GET', 404, { detail: 'Shopping list not found' });
    assert.equal(tab.page.isViewMode, false);
    assert.deepEqual(Object.keys(tab.storage), []);
});

test("someone else's change to the same item, made after ours, wins", async () => {
    const tab = await openLoadedTab(10);
    await tab.tap(MILK);
    // Both events overtake the response to our own tick
    tab.event(11, MILK, true);
    tab.event(12, MILK, false);
    await tab.reply('PUT', 200, { success: true, revision: 11 });
    await tab.reply('GET', 200, snapshot(12, { milk: false }));
    assert.equal(tab.isTicked(MILK), false);
});

test("our change to the same item, made after someone else's, wins", async () => {
    const tab = await openLoadedTab(10);
    await tab.tap(MILK);
    tab.event(11, MILK, false);
    tab.event(12, MILK, true);
    await tab.reply('PUT', 200, { success: true, revision: 12 });
    assert.ok(tab.isTicked(MILK));
    assert.equal(tab.requests.length, 0, 'nothing was missed, so no refresh');
});

test('confirming our tick reveals a change we missed', async () => {
    const tab = await openLoadedTab(10);
    await tab.tap(MILK);
    await tab.reply('PUT', 200, { success: true, revision: 12 });
    await tab.reply('GET', 200, snapshot(12, { milk: true, eggs: true }));
    assert.ok(tab.isTicked(EGGS));
});

test('an item tapped again while being sent ends on the last tap', async () => {
    const tab = await openLoadedTab(10);
    await tab.tap(MILK);
    await tab.tap(MILK);
    await tab.reply('PUT', 200, { success: true, revision: 11 });
    const request = await tab.reply('PUT', 200, { success: true, revision: 12 });
    assert.deepEqual(JSON.parse(request.body), { checked: false });
    assert.equal(tab.isTicked(MILK), false);
});

test('two tabs without signal keep each other\'s ticks', async () => {
    const first = await openLoadedTab(10);
    const second = await openLoadedTab(10, first.storage);
    await first.tap(MILK);
    await first.loseSignal('PUT');
    await second.tap(EGGS);
    await second.loseSignal('PUT');

    const reopened = openTab(first.storage);
    await settle();
    assert.ok(reopened.isTicked(MILK));
    assert.ok(reopened.isTicked(EGGS));
});

test('a tab does not resend a tick that another tab has sent', async () => {
    const first = await openLoadedTab(10);
    await first.tap(MILK);
    await first.loseSignal('PUT');
    const second = openTab(first.storage);
    await second.reply('PUT', 200, { success: true, revision: 11 });
    await second.reply('GET', 200, snapshot(11, { milk: true }));

    // Someone unticks it before the first tab wakes up
    first.page.resync();
    await first.reply('GET', 200, snapshot(12, { milk: false }));
    assert.equal(first.isTicked(MILK), false);
});

test('confirming a tick leaves a newer one from another tab waiting', async () => {
    const first = await openLoadedTab(10);
    const second = await openLoadedTab(10, first.storage);
    await first.tap(MILK);
    await second.tap(MILK);
    await second.tap(MILK);
    await first.reply('PUT', 200, { success: true, revision: 11 });

    const reopened = openTab(first.storage);
    const request = await reopened.reply('PUT', 200, { success: true, revision: 12 });
    assert.deepEqual(JSON.parse(request.body), { checked: false });
});

test('ticks still work when storage is unavailable', async () => {
    const blocked = new Proxy({}, {
        get() { throw new Error('blocked'); },
        ownKeys() { throw new Error('blocked'); }
    });
    const tab = await openLoadedTab(10, blocked);
    await tab.tap(MILK);
    await tab.loseSignal('PUT');
    assert.ok(tab.isTicked(MILK));
    tab.page.resync();
    await tab.reply('PUT', 200, { success: true, revision: 11 });
    await tab.reply('GET', 200, snapshot(11, { milk: true }));
    assert.equal(tab.page.offlineMessage, '');
});
