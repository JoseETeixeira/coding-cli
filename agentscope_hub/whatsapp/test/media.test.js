'use strict';
// Media sends of the sidecar: a fake client, a fake hub and a temporary home folder. No WhatsApp login.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { EventEmitter } = require('node:events');
const { createBridge } = require('../bridge');
const { PREFIX, allowedMediaPath, isBotOutput } = require('../filter');

const ME = '5511999990000@c.us';
const home = fs.mkdtempSync(path.join(os.tmpdir(), 'wa-media-home-'));
const outside = fs.mkdtempSync(path.join(os.tmpdir(), 'wa-media-out-'));
test.after(() => {
	fs.rmSync(home, { recursive: true, force: true });
	fs.rmSync(outside, { recursive: true, force: true });
});
fs.mkdirSync(path.join(home, 'captures'));
fs.mkdirSync(path.join(home, '.config', 'agentscope-hub'), { recursive: true });
fs.writeFileSync(path.join(home, 'captures', 'still.png'), 'png');
fs.writeFileSync(path.join(home, 'captures', 'clip.mp4'), 'mp4');
fs.writeFileSync(path.join(home, 'captures', 'clip.webm'), 'webm');
fs.writeFileSync(path.join(home, '.config', 'agentscope-hub', 'secret.png'), 'png');
fs.writeFileSync(path.join(outside, 'escape.png'), 'png');
fs.symlinkSync(path.join(outside, 'escape.png'), path.join(home, 'captures', 'link.png'));
fs.writeFileSync(path.join(home, 'captures', 'huge.png'), Buffer.alloc(7 * 1024 * 1024));

test('the media path check', () => {
	assert.equal(allowedMediaPath(path.join(home, 'captures', 'still.png'), home), fs.realpathSync(path.join(home, 'captures', 'still.png')));
	assert.ok(allowedMediaPath(path.join(home, 'captures', 'clip.mp4'), home));
	assert.equal(allowedMediaPath('captures/still.png', home), null, 'relative');
	assert.equal(allowedMediaPath(path.join(home, 'captures', 'clip.webm'), home), null, 'not a prepared format');
	assert.equal(allowedMediaPath(path.join(home, '.config', 'agentscope-hub', 'secret.png'), home), null, '.config');
	assert.equal(allowedMediaPath(path.join(home, 'captures', 'link.png'), home), null, 'symlink out of home');
	assert.equal(allowedMediaPath(path.join(outside, 'escape.png'), home), null, 'outside home');
	assert.equal(allowedMediaPath(path.join(home, 'captures', 'huge.png'), home), null, 'too large');
	assert.equal(allowedMediaPath(path.join(home, 'captures', 'missing.png'), home), null, 'missing');
});

class FakeClient extends EventEmitter {
	constructor() {
		super();
		this.info = { wid: { _serialized: ME, user: '5511999990000' } };
		this.out = [];
	}
	async getContactLidAndPhone() { return [{ lid: '777@lid' }]; }
	async sendMessage(chat, content, options) {
		const id = `BOTM${this.out.length + 1}`;
		this.out.push({ chat, content, options });
		const isMedia = typeof content !== 'string';
		// whatsapp-web.js emits message_create for its own media too; the body is the caption.
		const echo = { fromMe: true, type: isMedia ? content.kind : 'chat', body: isMedia ? options.caption : content,
			from: ME, to: ME, id: { fromMe: true, remote: ME, id, _serialized: `true_${ME}_${id}` }, _data: {} };
		this.echo = echo;
		this.emit('message_create', echo);
		return { id: { id, _serialized: `true_${ME}_${id}` } };
	}
}

function hubFake() {
	return {
		states: [], received: [], results: [],
		async state(update) { this.states.push(update); },
		async inbound(payload) { this.received.push(payload); },
		async sent(result) { this.results.push(result); },
	};
}

async function ready() {
	const hub = hubFake();
	const client = new FakeClient();
	const loaded = [];
	const bridge = createBridge({
		hub, home, logger: () => {},
		loadMedia: async (file) => { loaded.push(file); return { kind: file.endsWith('.mp4') ? 'video' : 'image', file }; },
	});
	bridge.attach(client, async () => '');
	await bridge.onReady();
	return { hub, client, bridge, loaded };
}

test('a media message goes only to the self-chat with the marked caption', async () => {
	const { hub, client, bridge, loaded } = await ready();
	const caption = `${PREFIX} 🖼️ #s3 still 1/1: still.png`;
	await bridge.deliver({ messages: [{ id: 'm1', text: caption, quote: null,
		media: { path: path.join(home, 'captures', 'still.png'), kind: 'image', name: 'still.png' } }], commands: [] }, 0);
	assert.equal(client.out.length, 1);
	assert.equal(client.out[0].chat, ME);
	assert.equal(client.out[0].options.caption, caption);
	assert.deepEqual(loaded, [fs.realpathSync(path.join(home, 'captures', 'still.png'))]);
	assert.deepEqual(hub.results, [{ id: 'm1', wa_id: 'BOTM1' }]);
	// The echo of the own media message never reaches the hub.
	assert.equal(await bridge.onMessage(client.echo), 'ignored');
	assert.equal(isBotOutput(client.echo, bridge.state.sent), true);
	assert.equal(isBotOutput({ body: '', id: { id: 'BOTM1' } }, bridge.state.sent), true, 'the id alone is enough');
	assert.equal(hub.received.length, 0);
});

test('a refused media path is not sent and the hub hears of it', async () => {
	const { hub, client, bridge, loaded } = await ready();
	for (const file of [path.join(home, '.config', 'agentscope-hub', 'secret.png'), path.join(home, 'captures', 'link.png'), '/etc/hostname']) {
		await bridge.deliver({ messages: [{ id: file, text: `${PREFIX} x`, quote: null, media: { path: file, kind: 'image', name: 'x' } }], commands: [] }, 0);
	}
	assert.equal(client.out.length, 0);
	assert.equal(loaded.length, 0);
	assert.deepEqual(hub.results.map((r) => r.error), ['MediaRefused', 'MediaRefused', 'MediaRefused']);
});

test('a media caption without the bot mark is refused', async () => {
	const { client, bridge } = await ready();
	await bridge.deliver({ messages: [{ id: 'm2', text: 'no mark', quote: null,
		media: { path: path.join(home, 'captures', 'still.png'), kind: 'image', name: 'still.png' } }], commands: [] }, 0);
	assert.equal(client.out.length, 0);
});
