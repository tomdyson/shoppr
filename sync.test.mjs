/**
 * Tests for the list syncing in index.html (waiting changes, error handling and
 * the order in which live events and responses arrive) and for splitting a list.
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

function snapshot(revision, { milk = false, eggs = false, milkColor = null, eggsColor = null } = {}) {
    return {
        list_id: LIST,
        supermarket: 'tesco',
        supermarket_display: 'Tesco',
        revision,
        groups: [{
            area: 'dairy',
            area_display: 'Dairy & Eggs',
            items: [
                { id: MILK, name: 'Milk', quantity: null, checked: milk, color: milkColor },
                { id: EGGS, name: 'Eggs', quantity: null, checked: eggs, color: eggsColor }
            ]
        }]
    };
}

const settle = async () => {
    for (let i = 0; i < 5; i++) await new Promise(resolve => setImmediate(resolve));
};

/** Load the page as one browser tab. */
function openTab(storage = new FakeStorage(), path = `/${LIST}`, share = undefined) {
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
        constructor(url) { this.url = url; tab.streams.push(this); }
        addEventListener(type, listener) { this.listeners[type] = listener; }
        close() { this.readyState = EventSource.CLOSED; }
    }

    const window = {
        location,
        localStorage: storage,
        history: { pushState: (state, title, url) => { location.pathname = url; } },
        addEventListener() {},
        matchMedia: () => ({ matches: !!share })
    };
    vm.runInNewContext(pageScript, {
        Vue, EventSource, AbortController, URLSearchParams, window,
        document: { hidden: false, addEventListener() {} },
        navigator: { onLine: true, share },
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
        request.resolve({ ok: status < 400, status, text: async () => text, json: async () => body });
        await settle();
        return request;
    };
    tab.loseSignal = async method => {
        (await take(method)).reject(new TypeError('Load failed'));
        await settle();
    };
    tab.event = (revision, itemId, checked, color = null) => tab.streams.at(-1).listeners['list-change']({
        data: JSON.stringify({ type: 'item.updated', revision, item_id: itemId, checked, color })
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

/** Create a list on this device. share stands for a phone's share sheet. */
async function createList(share) {
    const tab = openTab(undefined, '/', share);
    tab.page.inputText = 'milk, eggs';
    tab.page.processInput();
    await tab.reply('POST', 200, snapshot(0));
    return tab;
}

const cancelled = () => Promise.reject(Object.assign(new Error('cancelled'), { name: 'AbortError' }));

test('Split stays hidden on a list created here until it is shared', async () => {
    const tab = await createList(async () => {});
    assert.equal(tab.page.canSplit, false);
    await tab.page.shareList();
    assert.ok(tab.page.canSplit);

    const reopened = await openLoadedTab(0, tab.storage);
    assert.ok(reopened.page.canSplit, 'remembered after a reload');
});

test('Split stays hidden if the share sheet is cancelled, or the list is only reloaded', async () => {
    const tab = await createList(cancelled);
    await tab.page.shareList();
    assert.equal(tab.page.canSplit, false);
    const reopened = await openLoadedTab(0, tab.storage);
    assert.equal(reopened.page.canSplit, false);
});

test('Split shows on a list someone sent, and on any list with colours', async () => {
    assert.ok((await openLoadedTab()).page.canSplit);

    const creator = await createList(cancelled);
    creator.event(1, MILK, false, 'blue');
    assert.ok(creator.page.canSplit);
});

test('the Split hint shows until it is used or dismissed, on every list', async () => {
    const tab = await openLoadedTab();
    assert.ok(tab.page.showSplitHint);
    tab.page.startSplit();
    assert.equal(tab.page.showSplitHint, false);
    const reopened = await openLoadedTab(10, tab.storage);
    assert.equal(reopened.page.showSplitHint, false);
});

test('a colour and a tick made without signal are both sent, separately', async () => {
    const tab = await openLoadedTab();
    tab.page.paintItem(tab.page.findItem(MILK));
    await tab.loseSignal('PUT');
    await tab.tap(MILK);
    await tab.loseSignal('PUT');

    const reopened = openTab(tab.storage);
    await settle();
    assert.equal(reopened.page.findItem(MILK).color, 'blue');
    const first = await reopened.reply('PUT', 200, { success: true, revision: 11 });
    const second = await reopened.reply('PUT', 200, { success: true, revision: 12 });
    assert.deepEqual([first, second].map(r => [sentTo(r), JSON.parse(r.body)]), [
        [MILK, { checked: true }], [MILK, { color: 'blue' }]
    ]);
});

test("a waiting colour doesn't hold back someone else's tick of the same item", async () => {
    const tab = await openLoadedTab(10);
    tab.page.paintItem(tab.page.findItem(MILK));
    tab.event(11, MILK, true, null);
    assert.ok(tab.isTicked(MILK));
    assert.equal(tab.page.findItem(MILK).color, 'blue');
    await tab.reply('PUT', 200, { success: true, revision: 12 });
    assert.equal(tab.requests.length, 0);
});

test('tapping a section colours all of it, and tapping again clears it', async () => {
    const tab = await openLoadedTab(10);
    const colors = () => [...tab.page.allItems.map(item => item.color)];
    tab.page.paintItem(tab.page.findItem(MILK));
    tab.page.paintGroup(tab.page.groups[0]);
    assert.deepEqual(colors(), ['blue', 'blue']);
    tab.page.paintGroup(tab.page.groups[0]);
    assert.deepEqual(colors(), [null, null]);
});

test('filters show one share, count what is left and are remembered', async () => {
    const tab = openTab();
    await tab.reply('GET', 200, snapshot(10));
    assert.equal(tab.page.filters.length, 0, 'nothing shows until a colour is used');

    tab.event(11, MILK, false, 'blue');
    const left = () => tab.page.filters.map(f => `${f.name} ${f.left}`).join(', ');
    assert.equal(left(), 'All 2, Blue 1, Rest 1');

    tab.page.updateView({ filter: 'blue' });
    assert.equal(tab.page.visibleGroups[0].items.map(i => i.name).join(), 'Milk');
    assert.equal(tab.page.progressMessage, '0 of 1 blue items checked');
    assert.equal(tab.page.shareDoneMessage, '');

    tab.event(12, MILK, true, 'blue');
    assert.equal(left(), 'All 1, Blue 0, Rest 1');
    assert.equal(tab.page.shareDoneMessage, 'Blue is done. 1 left on the full list.');

    const reopened = openTab(tab.storage);
    await reopened.reply('GET', 200, snapshot(12, { milk: true, milkColor: 'blue' }));
    assert.equal(reopened.page.activeFilter, 'blue');

    // The last blue item loses its colour: show everything rather than nothing
    reopened.event(13, MILK, true, null);
    assert.equal(reopened.page.activeFilter, 'all');
    assert.equal(reopened.page.progressMessage, '1 of 2 items checked');
});

test('a list saved before items had colours still opens without signal', async () => {
    const storage = new FakeStorage();
    const { groups, ...rest } = snapshot(10);
    groups[0].items.forEach(item => delete item.color);
    storage.setItem(`shoppr.list.${LIST}`, JSON.stringify({ savedAt: Date.now(), data: { ...rest, groups } }));
    storage.setItem(`shoppr.outbox.${LIST}.${MILK}`, JSON.stringify({ id: 'a', checked: true }));
    const tab = openTab(storage);
    await settle();
    assert.ok(tab.isTicked(MILK));
    assert.equal(tab.page.findItem(MILK).color, null);
});

test('tabs still open on the version before colours never see a waiting colour', async () => {
    const tab = await openLoadedTab();
    tab.page.paintItem(tab.page.findItem(MILK));
    await tab.loseSignal('PUT');
    await tab.tap(EGGS);

    // That version sends everything under this prefix as a tick
    const prefix = `shoppr.outbox.${LIST}.`;
    const seen = Object.keys(tab.storage).filter(key => key.startsWith(prefix));
    assert.deepEqual(seen, [`${prefix}${EGGS}`]);
});

test('forgetting a list clears its waiting colours too', async () => {
    const tab = await openLoadedTab();
    tab.page.paintItem(tab.page.findItem(MILK));
    await tab.loseSignal('PUT');
    tab.page.resync();
    await tab.reply('PUT', 404, { detail: 'Item not found' });
    tab.page.saveChange(tab.page.findItem(EGGS), 'color', 'blue');
    await tab.reply('GET', 404, { detail: 'Shopping list not found' });
    assert.deepEqual(Object.keys(tab.storage), []);
});

test('Split is not offered during an edit, so it cannot discard one', async () => {
    const tab = await openLoadedTab();
    assert.ok(tab.page.showSplitButton);
    tab.page.$refs.editTextarea = { focus() {} };
    tab.page.startEdit();
    assert.equal(tab.page.showSplitButton, false);
    assert.equal(tab.page.showSplitHint, false);
    tab.page.cancelEdit();
    assert.ok(tab.page.showSplitButton);
});

test('clearing the colour of items that have none sends nothing', async () => {
    const tab = await openLoadedTab();
    tab.page.brush = null;
    tab.page.paintItem(tab.page.findItem(MILK));
    tab.page.paintGroup(tab.page.groups[0]);
    await settle();
    assert.equal(tab.requests.length, 0);
    assert.deepEqual(Object.keys(tab.page.outbox), []);
});

test("a filter that runs out of items is dropped, and doesn't come back by itself", async () => {
    const tab = openTab();
    await tab.reply('GET', 200, snapshot(10, { milkColor: 'blue' }));
    tab.page.updateView({ filter: 'rest' });
    tab.event(11, EGGS, false, 'yellow');
    assert.equal(tab.page.activeFilter, 'all');
    tab.event(12, EGGS, false, null);
    assert.equal(tab.page.activeFilter, 'all');

    // The same when the list is reloaded rather than updated live
    tab.page.updateView({ filter: 'blue' });
    tab.page.resync();
    await tab.reply('GET', 200, snapshot(13, { eggsColor: 'yellow' }));
    tab.event(14, MILK, false, 'blue');
    assert.equal(tab.page.activeFilter, 'all');
});

test('a filter survives its colour being cleared and put back in Split mode', async () => {
    const tab = openTab();
    await tab.reply('GET', 200, snapshot(10, { milkColor: 'blue' }));
    tab.page.updateView({ filter: 'blue' });
    tab.page.startSplit();
    tab.page.paintItem(tab.page.findItem(MILK));
    await tab.reply('PUT', 200, { success: true, revision: 11 });
    tab.page.paintItem(tab.page.findItem(EGGS));
    tab.page.finishSplit();
    assert.equal(tab.page.activeFilter, 'blue');

    tab.page.startSplit();
    tab.page.paintItem(tab.page.findItem(EGGS));
    tab.page.finishSplit();
    assert.equal(tab.page.view.filter, 'all');
});

test('Split appears automatically when another device opens a list created here', async () => {
    const creator = await createList(cancelled);
    assert.equal(creator.page.canSplit, false);

    // Live notification while the creator has the list open
    creator.streams.at(-1).listeners['list-change']({
        data: JSON.stringify({ type: 'list.shared' })
    });
    assert.ok(creator.page.canSplit);
    const reopened = await openLoadedTab(0, creator.storage);
    assert.ok(reopened.page.canSplit, 'remembered after a reload');

    // Notification on reconnect (e.g. after switching back from a messaging app)
    const returning = await createList(cancelled);
    assert.equal(returning.page.canSplit, false);
    returning.streams.at(-1).listeners['list-change']({
        data: JSON.stringify({ type: 'connected', revision: 0, shared: true })
    });
    assert.ok(returning.page.canSplit);
});

test('tabs on the same device share one event stream client id, different devices do not', async () => {
    const first = await openLoadedTab();
    const second = await openLoadedTab(10, first.storage);
    const otherDevice = await openLoadedTab();

    const clientOf = tab => new URLSearchParams(tab.streams.at(-1).url.split('?')[1]).get('client');
    assert.ok(clientOf(first));
    assert.equal(clientOf(second), clientOf(first));
    assert.notEqual(clientOf(otherDevice), clientOf(first));

    // A new id for each list, so that server logs can't link a device's lists
    const otherList = openTab(first.storage, '/xyz34');
    await otherList.reply('GET', 200, { ...snapshot(10), list_id: 'xyz34' });
    assert.ok(clientOf(otherList));
    assert.notEqual(clientOf(otherList), clientOf(first));
    assert.equal(clientOf(await openLoadedTab(10, first.storage)), clientOf(first), 'remembered after a reload');

    // Tabs from before this id existed rewrite the whole view record
    first.storage.setItem(`shoppr.view.${LIST}`, JSON.stringify({ createdHere: true }));
    assert.equal(clientOf(await openLoadedTab(10, first.storage)), clientOf(first));
});

test("learning that a list is shared keeps each tab's own filter", async () => {
    const colored = () => snapshot(10, { milkColor: 'blue', eggsColor: 'yellow' });
    const first = openTab();
    await first.reply('GET', 200, colored());
    const second = openTab(first.storage);
    await second.reply('GET', 200, colored());
    second.page.updateView({ filter: 'yellow' });
    first.page.updateView({ filter: 'blue' });

    second.streams.at(-1).listeners['list-change']({ data: JSON.stringify({ type: 'list.shared' }) });
    assert.equal(second.page.activeFilter, 'yellow', "doesn't jump to the other tab's filter");

    const reopened = openTab(first.storage);
    await reopened.reply('GET', 200, colored());
    assert.equal(reopened.page.activeFilter, 'blue', 'the last filter chosen is the one saved');
    assert.ok(reopened.page.view.isShared);
});
