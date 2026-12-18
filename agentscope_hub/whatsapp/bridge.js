'use strict';
// The WhatsApp sidecar of the coding-cli AgentScope hub.
//
//   node bridge.js            (the unit agentscope-whatsapp.service runs this)
//
// It runs whatsapp-web.js (Chromium) and talks only to the hub on
// 127.0.0.1 (AGENTSCOPE_HUB_URL). It binds no port. It reads and sends only in
// the owner's own "Message yourself" chat (filter.js). The WhatsApp session
// (LocalAuth) stays in ~/.config/agentscope-hub/whatsapp/auth (mode 0700).
// No log line holds message text, a phone number, the token or a session file.

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { PREFIX, serialized, normalizedId, ownIds, checkSelfChat, isBotOutput, toInbound, maskNumber, allowedMediaPath } = require('./filter');

const MAX_IDS = 500;

function log(...parts) {
	console.log(new Date().toISOString(), ...parts);
}

function remember(map, key, value) {
	map.set(key, value);
	while (map.size > MAX_IDS) map.delete(map.keys().next().value);
}

function defaultLoadMedia(file) {
	const { MessageMedia } = require('whatsapp-web.js');
	return MessageMedia.fromFilePath(file);
}

/** The bridge logic. `hub`, the client and `loadMedia` are injected, so the tests use fakes. */
function createBridge({ hub, logger = log, onRestart = async () => {}, loadMedia = defaultLoadMedia, home }) {
	const state = {
		client: null,
		ready: false,
		ids: new Set(),
		selfChat: '',
		sent: new Map(), // stanza id of a bot message -> true
		quotes: new Map(), // stanza id -> serialized id, to quote a message
		last: { state: 'starting' },
	};

	async function report(update) {
		state.last = update;
		try {
			await hub.state(update);
		} catch (err) {
			logger('hub state post failed:', err && err.name);
		}
	}

	async function onQr(qr, toDataURL) {
		state.ready = false;
		let image = '';
		try {
			image = await toDataURL(qr);
		} catch (err) {
			logger('qr image failed:', err && err.name);
		}
		logger('waiting for the QR scan');
		await report({ state: 'qr', qr: image });
	}

	async function onReady() {
		const client = state.client;
		const wid = serialized(client.info && client.info.wid);
		const extra = [];
		try {
			const [row] = await client.getContactLidAndPhone([wid]);
			if (row) extra.push(row.lid, row.pn);
		} catch (err) {
			logger('own LID lookup failed:', err && err.name);
		}
		let chat = null;
		try {
			chat = await client.getChatById(wid);
			if (chat && chat.isGroup === false) extra.push(chat.id);
		} catch (err) {
			logger('own chat lookup failed:', err && err.name);
		}
		state.ids = ownIds(client.info, ...extra);
		state.selfChat = normalizedId(chat && chat.isGroup === false && chat.id) || wid;
		state.ready = Boolean(wid);
		const kinds = [...state.ids].map((id) => id.slice(id.lastIndexOf('@') + 1)).sort().join(',');
		logger('connected; own ids:', state.ids.size, `(${kinds}); self-chat kind:`, state.selfChat.slice(state.selfChat.lastIndexOf('@') + 1));
		await report({ state: 'connected', me: maskNumber(client.info && client.info.wid && client.info.wid.user) });
		await probe(chat);
	}

	/** One log line and one hub event for an own message that the filter drops. No text, no number, no id. */
	async function dropped(check) {
		const line = `dropped_own: ${check.reason} ${check.kinds}`;
		logger(line);
		try {
			await hub.event({ kind: 'dropped_own', detail: line.slice('dropped_own: '.length) });
		} catch (err) {
			if (!/^HTTP404$/.test(String(err && err.name))) logger('hub event post failed:', err && err.name);
		}
	}

	/**
	 * The self-chat rule for one message. The chat object is read only for an own message (fromMe) that
	 * failed on the chat id, and only its id and isGroup are used: an own self-chat can carry a LID id.
	 */
	async function check(msg) {
		let result = checkSelfChat(msg, state.ids);
		if (result.ok || result.reason !== 'chat_not_own' || typeof msg.getChat !== 'function') return { result, chatId: '' };
		let chatId = '';
		try {
			const chat = await msg.getChat();
			if (chat && chat.isGroup === false) chatId = normalizedId(chat.id);
		} catch (err) {
			logger('chat lookup failed:', err && err.name);
		}
		if (chatId) result = checkSelfChat(msg, state.ids, chatId);
		return { result, chatId };
	}

	/** At ready: the filter result for the last own messages of the self-chat. Log lines only, nothing is forwarded. */
	async function probe(chat) {
		if (!chat || chat.isGroup !== false || typeof chat.fetchMessages !== 'function') return;
		try {
			const messages = await chat.fetchMessages({ limit: 5, fromMe: true });
			for (const msg of messages || []) {
				if (msg.fromMe !== true) continue;
				const { result } = await check(msg);
				logger(`probe: ${result.reason} ${result.kinds}`);
			}
		} catch (err) {
			logger('self-chat probe failed:', err && err.name);
		}
	}

	/** Returns what happened, for the tests. Other chats return before any read of their content. */
	async function onMessage(msg) {
		if (!state.ready || !msg || msg.fromMe !== true) return 'ignored';
		const { result, chatId } = await check(msg);
		if (!result.ok) {
			await dropped(result);
			return 'ignored';
		}
		if (isBotOutput(msg, state.sent)) return 'own_output';
		// Answers go to the chat that the owner writes in (the c.us or the LID form of the self-chat).
		const resolved = chatId || normalizedId(msg.id && msg.id.remote);
		if (resolved && state.ids.has(resolved)) state.selfChat = resolved;
		remember(state.quotes, String(msg.id.id), serialized(msg.id));
		try {
			await hub.inbound(toInbound(msg));
			return 'forwarded';
		} catch (err) {
			logger('hub inbound post failed:', err && err.name);
			return 'failed';
		}
	}

	async function send(item) {
		const options = {};
		if (item.quote && state.quotes.has(item.quote)) options.quotedMessageId = state.quotes.get(item.quote);
		const text = String(item.text || '');
		if (!text.startsWith(PREFIX)) throw new Error('a bot message must start with the bot mark');
		let sent;
		if (item.media) {
			// A media message: the text is its caption. Only a file that passes the path check goes out.
			const file = allowedMediaPath(String(item.media.path || ''), home);
			if (!file) {
				const err = new Error('media path refused');
				err.name = 'MediaRefused';
				throw err;
			}
			const media = await loadMedia(file);
			options.caption = text;
			sent = await state.client.sendMessage(state.selfChat, media, options);
		} else {
			sent = await state.client.sendMessage(state.selfChat, text, options);
		}
		const stanza = String(sent && sent.id && sent.id.id || '');
		if (stanza) {
			remember(state.sent, stanza, true);
			remember(state.quotes, stanza, serialized(sent.id));
		}
		return stanza;
	}

	async function deliver(batch, gapMs = 800) {
		for (const item of (batch && batch.messages) || []) {
			try {
				if (!state.ready) throw new Error('not connected');
				const stanza = await send(item);
				await hub.sent({ id: item.id, wa_id: stanza });
			} catch (err) {
				logger('send failed:', err && err.name);
				await hub.sent({ id: item.id, error: (err && err.name) || 'Error' }).catch(() => {});
			}
			if (gapMs) await new Promise((resolve) => setTimeout(resolve, gapMs));
		}
		for (const command of (batch && batch.commands) || []) {
			if (command.op === 'logout') await logout();
		}
	}

	async function logout() {
		logger('log out');
		state.ready = false;
		try {
			await state.client.logout();
		} catch (err) {
			logger('logout failed:', err && err.name);
		}
		await report({ state: 'logged_out' });
		await onRestart();
	}

	async function onDisconnected(reason) {
		state.ready = false;
		logger('disconnected:', typeof reason === 'string' ? reason.slice(0, 40) : 'unknown');
		await report({ state: 'disconnected' });
		await onRestart();
	}

	function attach(client, toDataURL) {
		state.client = client;
		state.ready = false;
		client.on('qr', (qr) => onQr(qr, toDataURL));
		client.on('ready', () => onReady());
		client.on('message_create', (msg) => onMessage(msg));
		client.on('disconnected', (reason) => onDisconnected(reason));
		client.on('auth_failure', () => report({ state: 'auth_failure' }));
	}

	return { state, attach, onQr, onReady, onMessage, deliver, logout, report, probe };
}

/** The hub routes of the sidecar (whatsapp_bridge.py). */
function hubClient(base, token) {
	async function call(method, route, body, timeoutMs = 30000) {
		const response = await fetch(base + route, {
			method,
			headers: { 'content-type': 'application/json', 'x-bridge-token': token },
			body: body === undefined ? undefined : JSON.stringify(body),
			signal: AbortSignal.timeout(timeoutMs),
		});
		if (!response.ok) {
			const err = new Error(`HTTP ${response.status}`);
			err.name = `HTTP${response.status}`;
			throw err;
		}
		return response.json();
	}
	return {
		state: (update) => call('POST', '/hub-api/whatsapp/bridge/state', update),
		inbound: (payload) => call('POST', '/hub-api/whatsapp/bridge/inbound', payload),
		sent: (result) => call('POST', '/hub-api/whatsapp/bridge/sent', result),
		event: (item) => call('POST', '/hub-api/whatsapp/bridge/event', item),
		outbox: (wait) => call('GET', `/hub-api/whatsapp/bridge/outbox?wait=${wait}`, undefined, (wait + 15) * 1000),
	};
}

function privateDir(dir) {
	fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
	fs.chmodSync(dir, 0o700);
	return dir;
}

function chromePath() {
	const candidates = [process.env.WHATSAPP_CHROME, '/usr/bin/chromium', '/usr/bin/google-chrome-stable'];
	return candidates.find((p) => p && fs.existsSync(p));
}

async function readToken(file) {
	for (;;) {
		try {
			const value = fs.readFileSync(file, 'utf8').trim();
			if (value.length >= 32) return value;
		} catch {
			// The hub makes the token when it starts.
		}
		log('waiting for the hub bridge token');
		await new Promise((resolve) => setTimeout(resolve, 10000));
	}
}

async function main() {
	const { Client, LocalAuth } = require('whatsapp-web.js');
	const QRCode = require('qrcode');
	const config = path.join(process.env.AGENTSCOPE_HUB_CONFIG || path.join(os.homedir(), '.config', 'agentscope-hub'), 'whatsapp');
	const base = (process.env.AGENTSCOPE_HUB_URL || 'http://127.0.0.1:8765').replace(/\/+$/, '');
	if (!/^http:\/\/(127\.0\.0\.1|localhost)(:\d+)?$/.test(base)) throw new Error('AGENTSCOPE_HUB_URL must be a local address');
	privateDir(config);
	const authDir = privateDir(path.join(config, 'auth'));
	const hub = hubClient(base, await readToken(path.join(config, 'bridge-token')));
	let client = null;
	let restarting = false;

	async function start() {
		client = new Client({
			authStrategy: new LocalAuth({ dataPath: authDir }),
			webVersion: '2.3000.1056942037',
			puppeteer: { headless: true, executablePath: chromePath() },
		});
		bridge.attach(client, (qr) => QRCode.toDataURL(qr, { margin: 1, width: 320 }));
		await bridge.report({ state: 'starting' });
		await client.initialize();
	}

	async function restart() {
		if (restarting) return;
		restarting = true;
		try {
			await client.destroy();
		} catch {
			// The browser is already closed after a logout.
		}
		setTimeout(() => {
			restarting = false;
			start().catch((err) => log('start failed:', err && err.name));
		}, 5000);
	}

	const bridge = createBridge({ hub, onRestart: restart });
	setInterval(() => bridge.report(bridge.state.last), 30000).unref();
	for (const signal of ['SIGTERM', 'SIGINT']) {
		process.on(signal, async () => {
			try {
				await client.destroy();
			} finally {
				process.exit(0);
			}
		});
	}
	await start();
	for (;;) {
		if (!bridge.state.ready) {
			await new Promise((resolve) => setTimeout(resolve, 2000));
			continue;
		}
		try {
			await bridge.deliver(await hub.outbox(10)); // short: uvicorn waits for open requests at a hub stop
		} catch (err) {
			log('outbox poll failed:', err && err.name);
			await new Promise((resolve) => setTimeout(resolve, 5000));
		}
	}
}

if (require.main === module) {
	main().catch((err) => {
		log('stopped:', err && err.name, err && err.message ? String(err.message).slice(0, 200) : '');
		process.exit(1);
	});
}

module.exports = { createBridge, hubClient };
