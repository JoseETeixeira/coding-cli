'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { PREFIX, ownIds, isSelfChatMessage, checkSelfChat, normalizedId, isBotOutput, toInbound, maskNumber } = require('../filter');

const ME = '5511999990000@c.us';
const ME_LID = '123456789012345@lid';
const OTHER = '5511888880000@c.us';
const GROUP = '120363000000000000@g.us';
const ids = ownIds({ wid: { _serialized: ME, user: '5511999990000' } }, ME_LID);

function message(over = {}) {
	return {
		fromMe: true, isStatus: false, author: undefined, type: 'chat', body: 'status',
		from: ME, to: ME, id: { fromMe: true, remote: ME, id: 'ABC1', _serialized: `true_${ME}_ABC1` },
		_data: {}, ...over,
	};
}

test('an own message in the own self-chat passes', () => {
	assert.equal(isSelfChatMessage(message(), ids), true);
});

test('the self-chat under the LID id passes', () => {
	const msg = message({ from: ME_LID, to: ME_LID, id: { fromMe: true, remote: ME_LID, id: 'L1', _serialized: 'x' } });
	assert.equal(isSelfChatMessage(msg, ids), true);
});

test('someone else\'s message is dropped', () => {
	assert.equal(isSelfChatMessage(message({ fromMe: false, from: OTHER, to: ME, id: { remote: OTHER, id: 'X' } }), ids), false);
});

test('an own message in another chat is dropped', () => {
	assert.equal(isSelfChatMessage(message({ to: OTHER, id: { fromMe: true, remote: OTHER, id: 'X' } }), ids), false);
});

test('a group message is dropped, also an own one', () => {
	assert.equal(isSelfChatMessage(message({ to: GROUP, id: { fromMe: true, remote: GROUP, id: 'G' } }), ids), false);
	assert.equal(isSelfChatMessage(message({ from: GROUP, author: ME, id: { fromMe: true, remote: GROUP, id: 'G' } }), ids), false);
});

test('status, broadcast and media are dropped', () => {
	assert.equal(isSelfChatMessage(message({ isStatus: true }), ids), false);
	assert.equal(isSelfChatMessage(message({ to: 'status@broadcast', id: { remote: 'status@broadcast', id: 'S' } }), ids), false);
	assert.equal(isSelfChatMessage(message({ type: 'image' }), ids), false);
});

test('a message is dropped when the own ids are not known yet', () => {
	assert.equal(isSelfChatMessage(message(), new Set()), false);
});

test('bot output is found by the mark and by the sent id', () => {
	assert.equal(isBotOutput(message({ body: `${PREFIX} Status` }), new Map()), true);
	assert.equal(isBotOutput(message({ body: 'plain' }), new Map([['ABC1', true]])), true);
	assert.equal(isBotOutput(message({ body: 'new: do it' }), new Map()), false);
});

test('the inbound payload has the stanza id, the text and the quoted id only', () => {
	const payload = toInbound(message({ body: 'yes', _data: { quotedStanzaID: 'Q9' } }));
	assert.deepEqual(payload, { id: 'ABC1', text: 'yes', quoted_id: 'Q9', self_chat: true, from_me: true });
});

test('the number is masked', () => {
	assert.equal(maskNumber('5511999990000'), '+55 … 0000');
	assert.ok(!maskNumber('5511999990000').includes('99999'));
});

const OTHER_LID = '998877665544332@lid';
const lidMsg = (over = {}) => message({ from: ME_LID, to: ME_LID, id: { fromMe: true, remote: ME_LID, id: 'L2', _serialized: 'x' }, ...over });

test('a device part in an id does not stop the match', () => {
	assert.equal(normalizedId('5511999990000:12@c.us'), ME);
	assert.equal(isSelfChatMessage(message({ from: '5511999990000:12@c.us' }), ids), true);
	assert.equal(isSelfChatMessage(lidMsg({ from: '123456789012345:3@lid' }), ids), true);
});

test('a mixed c.us and LID self-chat passes', () => {
	assert.equal(isSelfChatMessage(lidMsg({ from: ME }), ids), true);
	assert.equal(isSelfChatMessage(message({ to: ME_LID }), ids), true);
	assert.equal(isSelfChatMessage(lidMsg({ from: ME, to: undefined }), ids), true);
});

test('an own author passes, a foreign author is dropped', () => {
	assert.equal(isSelfChatMessage(lidMsg({ author: ME_LID }), ids), true);
	assert.equal(checkSelfChat(lidMsg({ author: OTHER }), ids).reason, 'foreign_author');
});

test('the resolved chat id of getChat makes an unknown remote id pass', () => {
	const msg = message({ from: ME, to: '555@lid', id: { fromMe: true, remote: '555@lid', id: 'R' } });
	assert.equal(checkSelfChat(msg, ids).reason, 'chat_not_own');
	const known = new Set([...ids, '555@lid']);
	assert.equal(isSelfChatMessage(msg, known, '555@lid'), true);
	assert.equal(checkSelfChat(msg, ids, ME_LID).reason, 'to_not_own');
});

test('an own message in another person\'s LID chat is dropped', () => {
	const msg = message({ to: OTHER_LID, id: { fromMe: true, remote: OTHER_LID, id: 'O' } });
	assert.equal(checkSelfChat(msg, ids).reason, 'chat_not_own');
	assert.equal(checkSelfChat(msg, ids, OTHER_LID).reason, 'chat_not_own');
	const mixed = message({ from: ME_LID, to: OTHER_LID, id: { fromMe: true, remote: OTHER_LID, id: 'O2' } });
	assert.equal(isSelfChatMessage(mixed, ids), false);
});

test('the drop reason holds only id kinds, never an id or a number', () => {
	const result = checkSelfChat(message({ to: OTHER_LID, body: 'secret text', id: { fromMe: true, remote: OTHER_LID, id: 'O' } }), ids);
	assert.equal(result.ok, false);
	assert.equal(result.kinds, 'chat=lid/other resolved=none from=c.us/own to=lid/other author=none type=chat');
	assert.doesNotMatch(result.kinds, /\d{3}|secret/);
	assert.equal(checkSelfChat(message({ fromMe: false }), ids).kinds, '');
});
