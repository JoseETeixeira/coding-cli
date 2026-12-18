'use strict';
// A dry run of the sidecar with a fake whatsapp-web.js client and a fake hub. No WhatsApp login.
const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const { createBridge } = require('../bridge');
const { PREFIX } = require('../filter');

const ME = '5511999990000@c.us';

class FakeClient extends EventEmitter {
	constructor() {
		super();
		this.info = { wid: { _serialized: ME, user: '5511999990000' } };
		this.sentMessages = [];
		this.loggedOut = false;
	}
	async getContactLidAndPhone() { return [{ lid: '777@lid', pn: ME }]; }
	async getChatById(id) { return { id: { _serialized: this.chatId || id }, isGroup: false, fetchMessages: async () => this.history || [] }; }
	async sendMessage(chat, text, options) {
		const id = `BOT${this.sentMessages.length + 1}`;
		this.sentMessages.push({ chat, text, options });
		// whatsapp-web.js emits message_create for its own output too.
		this.emit('message_create', {
			fromMe: true, type: 'chat', body: text, from: ME, to: ME,
			id: { fromMe: true, remote: ME, id, _serialized: `true_${ME}_${id}` }, _data: {},
		});
		return { id: { id, _serialized: `true_${ME}_${id}` } };
	}
	async logout() { this.loggedOut = true; }
}

function fakeHub() {
	return {
		states: [], received: [], sentResults: [],
		async state(update) { this.states.push(update); return {}; },
		async inbound(payload) { this.received.push(payload); return { result: 'ok' }; },
		async sent(result) { this.sentResults.push(result); return {}; },
		events: [],
		async event(item) { this.events.push(item); return {}; },
	};
}

async function ready(setup = () => {}) {
	const hub = fakeHub();
	const client = new FakeClient();
	setup(client);
	let restarts = 0;
	const lines = [];
	const bridge = createBridge({ hub, logger: (...parts) => lines.push(parts.join(' ')), onRestart: async () => { restarts += 1; } });
	bridge.attach(client, async () => 'data:image/png;base64,AAAA');
	await bridge.onReady();
	return { hub, client, bridge, lines, restarts: () => restarts };
}

const own = (body, id, over = {}) => ({
	fromMe: true, type: 'chat', body, from: ME, to: ME,
	id: { fromMe: true, remote: ME, id, _serialized: `true_${ME}_${id}` }, _data: {}, ...over,
});

test('the QR goes to the hub as a data URL', async () => {
	const hub = fakeHub();
	const bridge = createBridge({ hub, logger: () => {} });
	bridge.attach(new FakeClient(), async () => 'data:image/png;base64,QR');
	await bridge.onQr('raw', async () => 'data:image/png;base64,QR');
	assert.deepEqual(hub.states.at(-1), { state: 'qr', qr: 'data:image/png;base64,QR' });
});

test('ready reports the masked own number only', async () => {
	const { hub } = await ready();
	assert.deepEqual(hub.states.at(-1), { state: 'connected', me: '+55 … 0000' });
});

test('only own self-chat messages reach the hub', async () => {
	const { hub, bridge } = await ready();
	assert.equal(await bridge.onMessage(own('status', 'A1')), 'forwarded');
	assert.equal(await bridge.onMessage(own('hi', 'A2', { fromMe: false, from: '5511888880000@c.us', id: { remote: '5511888880000@c.us', id: 'A2' } })), 'ignored');
	assert.equal(await bridge.onMessage(own('hi', 'A3', { to: '5511888880000@c.us', id: { fromMe: true, remote: '5511888880000@c.us', id: 'A3' } })), 'ignored');
	assert.equal(await bridge.onMessage(own('hi', 'A4', { to: '1203@g.us', id: { fromMe: true, remote: '1203@g.us', id: 'A4' } })), 'ignored');
	assert.equal(await bridge.onMessage(own('hi', 'A5', { from: '777@lid', to: '777@lid', id: { fromMe: true, remote: '777@lid', id: 'A5' } })), 'forwarded');
	assert.deepEqual(hub.received.map((p) => p.id), ['A1', 'A5']);
});

test('the bot never reads its own output', async () => {
	const { hub, bridge, client } = await ready();
	await bridge.deliver({ messages: [{ id: 'o1', text: `${PREFIX} Status`, quote: null }], commands: [] }, 0);
	// The fake client emitted message_create for the sent message; the bridge also gets it directly here.
	assert.equal(await bridge.onMessage(own(`${PREFIX} Status`, 'BOT1')), 'own_output');
	assert.equal(hub.received.length, 0);
	assert.equal(client.sentMessages[0].chat, ME);
	assert.deepEqual(hub.sentResults, [{ id: 'o1', wa_id: 'BOT1' }]);
});

test('a reply quotes the owner message by its full id', async () => {
	const { bridge, client } = await ready();
	await bridge.onMessage(own('status', 'Q1'));
	await bridge.deliver({ messages: [{ id: 'o2', text: `${PREFIX} ok`, quote: 'Q1' }], commands: [] }, 0);
	assert.equal(client.sentMessages[0].options.quotedMessageId, `true_${ME}_Q1`);
});

test('a message without the bot mark is refused', async () => {
	const { hub, bridge, client } = await ready();
	await bridge.deliver({ messages: [{ id: 'o3', text: 'no mark', quote: null }], commands: [] }, 0);
	assert.equal(client.sentMessages.length, 0);
	assert.equal(hub.sentResults[0].id, 'o3');
	assert.ok(hub.sentResults[0].error);
});

test('the logout command logs out and restarts for a new QR', async () => {
	const { hub, bridge, client, restarts } = await ready();
	await bridge.deliver({ messages: [], commands: [{ op: 'logout' }] }, 0);
	assert.equal(client.loggedOut, true);
	assert.equal(bridge.state.ready, false);
	assert.equal(hub.states.at(-1).state, 'logged_out');
	assert.equal(restarts(), 1);
});

const OWN_LID = '777@lid';
const OTHER_LID = '998877665544332@lid';
const lidChat = (body, id, over = {}) => own(body, id, {
	from: OWN_LID, to: OWN_LID, id: { fromMe: true, remote: OWN_LID, id, _serialized: `true_${OWN_LID}_${id}` }, ...over,
});

test('a LID self-chat is forwarded and the answer goes to the same chat', async () => {
	const { hub, bridge, client } = await ready();
	assert.equal(await bridge.onMessage(lidChat('status', 'L1')), 'forwarded');
	await bridge.deliver({ messages: [{ id: 'o9', text: `${PREFIX} Status`, quote: 'L1' }] }, 0);
	assert.equal(client.sentMessages[0].chat, OWN_LID);
	assert.equal(client.sentMessages[0].options.quotedMessageId, `true_${OWN_LID}_L1`);
	assert.deepEqual(hub.received.map((p) => p.id), ['L1']);
});

test('a mixed c.us and LID self-chat message with a device part is forwarded', async () => {
	const { hub, bridge } = await ready();
	assert.equal(await bridge.onMessage(lidChat('help', 'M1', { from: '5511999990000:7@c.us' })), 'forwarded');
	assert.equal(await bridge.onMessage(own('help', 'M2', { to: '777:2@lid' })), 'forwarded');
	assert.deepEqual(hub.received.map((p) => p.id), ['M1', 'M2']);
});

test('a self-chat id known only from getChat is used', async () => {
	const { hub, bridge, client } = await ready((c) => { c.chatId = '4242@lid'; });
	assert.equal(bridge.state.selfChat, '4242@lid');
	const msg = own('status', 'C1', { from: ME, to: '4242@lid', id: { fromMe: true, remote: '4242@lid', id: 'C1' } });
	assert.equal(await bridge.onMessage(msg), 'forwarded');
	await bridge.deliver({ messages: [{ id: 'o1', text: `${PREFIX} ok` }] }, 0);
	assert.equal(client.sentMessages[0].chat, '4242@lid');
	assert.equal(hub.received.length, 1);
});

test('an own message in another person\'s LID chat is dropped with a safe reason', async () => {
	const { hub, bridge, lines } = await ready();
	let chatReads = 0;
	const msg = own('private words', 'P1', {
		to: OTHER_LID, id: { fromMe: true, remote: OTHER_LID, id: 'P1' },
		getChat: async () => { chatReads += 1; return { id: { _serialized: OTHER_LID }, isGroup: false }; },
	});
	assert.equal(await bridge.onMessage(msg), 'ignored');
	assert.equal(chatReads, 1);
	assert.equal(hub.received.length, 0);
	const line = lines.find((l) => l.startsWith('dropped_own:'));
	assert.equal(line, 'dropped_own: chat_not_own chat=lid/other resolved=lid/other from=c.us/own to=lid/other author=none type=chat');
	assert.deepEqual(hub.events, [{ kind: 'dropped_own', detail: line.slice('dropped_own: '.length) }]);
	for (const text of [...lines, JSON.stringify(hub.events)]) assert.doesNotMatch(text, /private|998877|5511999990000|P1/);
});

test('messages of other people stay silent and their chat is not read', async () => {
	const { hub, bridge, lines } = await ready();
	let chatReads = 0;
	const msg = own('hi', 'X1', { fromMe: false, from: OTHER_LID, id: { remote: OTHER_LID, id: 'X1' }, getChat: async () => { chatReads += 1; } });
	assert.equal(await bridge.onMessage(msg), 'ignored');
	assert.equal(chatReads, 0);
	assert.equal(hub.events.length, 0);
	assert.equal(lines.filter((l) => l.startsWith('dropped_own')).length, 0);
});

test('a missing hub event route is not an error', async () => {
	const { hub, bridge, lines } = await ready();
	hub.event = async () => { const err = new Error('HTTP 404'); err.name = 'HTTP404'; throw err; };
	assert.equal(await bridge.onMessage(own('x', 'G1', { to: '1203@g.us', id: { fromMe: true, remote: '1203@g.us', id: 'G1' } })), 'ignored');
	assert.ok(lines.some((l) => l.startsWith('dropped_own: group_or_broadcast')));
	assert.ok(!lines.some((l) => l.startsWith('hub event post failed')));
});

test('the ready probe logs the filter result of recent own self-chat messages and forwards nothing', async () => {
	const { hub, lines } = await ready((c) => { c.history = [lidChat('status', 'H1'), own('help', 'H2', { type: 'image' })]; });
	assert.deepEqual(lines.filter((l) => l.startsWith('probe:')), [
		'probe: ok chat=lid/own resolved=none from=lid/own to=lid/own author=none type=chat',
		'probe: not_text chat=c.us/own resolved=none from=c.us/own to=c.us/own author=none type=image',
	]);
	assert.equal(hub.received.length, 0);
	assert.ok(lines.some((l) => l.startsWith('connected; own ids: 2 (c.us,lid); self-chat kind: c.us')));
});
