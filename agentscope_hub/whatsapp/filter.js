'use strict';
// The self-chat rule of the bridge. Pure functions: the tests feed fake messages.
//
// The bridge reads ONLY the owner's own messages in the owner's own
// "Message yourself" chat. Every other chat, group, status, channel and
// contact is dropped before anything reads its content. Bot output (the
// PREFIX mark, or an id that the bridge sent) is dropped too.

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const PREFIX = '\u{1F916}'; // the robot face: the mark of every bot message

function serialized(id) {
	if (id == null) return '';
	if (typeof id === 'string') return id;
	if (typeof id === 'object') return String(id._serialized || id.$1 || '');
	return '';
}

/** An id without its device part: `123:5@c.us` -> `123@c.us`. */
function normalizedId(id) {
	const text = serialized(id);
	const match = text.match(/^([^@:]+)(?::\d+)?@(.+)$/);
	return match ? `${match[1]}@${match[2]}` : text;
}

/** The ids of the own account: the phone id (`<n>@c.us`), the LID (`<n>@lid`) and the self-chat ids. */
function ownIds(info, ...more) {
	const ids = new Set();
	for (const id of [info && info.wid, ...more]) {
		const value = normalizedId(id);
		if (value) ids.add(value);
	}
	return ids;
}

const OTHER_KINDS = /@(g\.us|broadcast|newsletter|call)$/;

/** `lid/own`, `c.us/other`, `none`: the kind of an id, never the id. */
function idKind(id, ids) {
	const value = normalizedId(id);
	if (!value) return 'none';
	const server = value.includes('@') ? value.slice(value.lastIndexOf('@') + 1) : '?';
	return `${server}/${ids && ids.has(value) ? 'own' : 'other'}`;
}

/**
 * The self-chat rule, with the reason of a drop. `chatId` is the id of `await msg.getChat()`, when known.
 * Rule: own message (fromMe), text, not status, no foreign author, and the chat is an own id (c.us or lid,
 * with or without a device part) that is not a group, broadcast, newsletter or call. `from` and `to`, when
 * present, are own ids too.
 */
function checkSelfChat(msg, ids, chatId) {
	if (!msg) return { ok: false, reason: 'no_message', kinds: '' };
	if (msg.fromMe !== true) return { ok: false, reason: 'not_from_me', kinds: '' };
	const remote = msg.id && msg.id.remote;
	const kinds = `chat=${idKind(remote, ids)} resolved=${chatId ? idKind(chatId, ids) : 'none'} ` +
		`from=${idKind(msg.from, ids)} to=${idKind(msg.to, ids)} author=${idKind(msg.author, ids)} type=${String(msg.type || 'none').slice(0, 20)}`;
	const drop = (reason) => ({ ok: false, reason, kinds });
	if (!ids || ids.size === 0) return drop('no_own_ids');
	if (msg.isStatus) return drop('status');
	if (msg.type !== 'chat') return drop('not_text');
	const all = [remote, chatId, msg.from, msg.to, msg.author].map(normalizedId).filter(Boolean);
	if (all.some((id) => OTHER_KINDS.test(id))) return drop('group_or_broadcast');
	if (msg.author && !ids.has(normalizedId(msg.author))) return drop('foreign_author');
	const chatOwn = ids.has(normalizedId(remote)) || Boolean(chatId && ids.has(normalizedId(chatId)));
	if (!chatOwn) return drop('chat_not_own');
	for (const [name, id] of [['from', msg.from], ['to', msg.to]]) {
		if (normalizedId(id) && !ids.has(normalizedId(id))) return drop(`${name}_not_own`);
	}
	return { ok: true, reason: 'ok', kinds };
}

/** True only for an own text message in the own self-chat. */
function isSelfChatMessage(msg, ids, chatId) {
	return checkSelfChat(msg, ids, chatId).ok;
}

/** True for a message that the bridge itself sent. */
function isBotOutput(msg, sentIds) {
	const body = typeof (msg && msg.body) === 'string' ? msg.body : '';
	if (body.trimStart().startsWith(PREFIX)) return true;
	const stanza = msg && msg.id ? String(msg.id.id || '') : '';
	return Boolean(stanza && sentIds && sentIds.has(stanza));
}

/** The payload for the hub. Only for a message that passed both filters. */
function toInbound(msg) {
	const data = msg._data || {};
	return {
		id: String(msg.id.id),
		text: String(msg.body || ''),
		quoted_id: data.quotedStanzaID ? String(data.quotedStanzaID) : null,
		self_chat: true,
		from_me: true,
	};
}

/** `+55 … 1234`: never the whole number. */
function maskNumber(user) {
	const digits = String(user || '').replace(/\D/g, '');
	if (digits.length < 6) return digits ? '…' + digits.slice(-2) : '';
	return `+${digits.slice(0, 2)} … ${digits.slice(-4)}`;
}

// The hub prepares media: stills as png/jpg (5 MB or less), videos as H.264 mp4 (16 MB or less).
const MEDIA_LIMITS = { '.png': 6 * 1024 * 1024, '.jpg': 6 * 1024 * 1024, '.jpeg': 6 * 1024 * 1024, '.mp4': 17 * 1024 * 1024 };
const HOME_REFUSED = ['.ssh', '.config', '.gnupg', '.aws', '.kube', '.docker', '.pki', '.password-store', '.mozilla',
	path.join('.local', 'share', 'keyrings'), '.claude', '.codex'];

/** The real path of a media file that the sidecar may send, or null. A second check after the hub. */
function allowedMediaPath(file, home = os.homedir()) {
	if (typeof file !== 'string' || !path.isAbsolute(file)) return null;
	let real;
	let homeReal;
	try {
		real = fs.realpathSync(file);
		homeReal = fs.realpathSync(home);
	} catch {
		return null;
	}
	const rel = path.relative(homeReal, real);
	if (!rel || rel.startsWith('..') || path.isAbsolute(rel)) return null;
	if (HOME_REFUSED.some((part) => rel === part || rel.startsWith(part + path.sep))) return null;
	const limit = MEDIA_LIMITS[path.extname(real).toLowerCase()];
	if (!limit) return null;
	let stat;
	try {
		stat = fs.statSync(real);
	} catch {
		return null;
	}
	return stat.isFile() && stat.size > 0 && stat.size <= limit ? real : null;
}

module.exports = { PREFIX, serialized, normalizedId, idKind, checkSelfChat, ownIds, isSelfChatMessage, isBotOutput, toInbound, maskNumber, allowedMediaPath };
