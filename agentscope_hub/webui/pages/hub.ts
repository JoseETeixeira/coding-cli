// The hub routes outside the AgentScope API (agentscope_hub/service.py,
// whatsapp_bridge.py). webui/build.py patch 13 copies this file into the
// frontend as src/pages/hub/hub.ts.
//
// The paths are relative: the page has <base href="<prefix>/">, so
// `hub-api/...` reaches the hub directly on :8765 and behind the dev panel
// (/apps/agents/hub-api/...).

export async function hubCall<T>(method: string, path: string, body?: unknown): Promise<T> {
	const response = await fetch(path, {
		method,
		headers: body !== undefined ? { 'Content-Type': 'application/json' } : {},
		body: body !== undefined ? JSON.stringify(body) : undefined,
	});
	let reply: unknown = undefined;
	try {
		reply = await response.json();
	} catch {
		/* not JSON: an old hub answers an unknown hub-api path with the UI page */
	}
	if (!response.ok) {
		const detail = (reply as { detail?: unknown } | undefined)?.detail;
		throw new Error(typeof detail === 'string' ? detail : `${response.status} ${response.statusText}`);
	}
	if (reply === undefined || reply === null || typeof reply !== 'object') {
		throw new Error('the hub has no such route yet (a hub restart loads it)');
	}
	return reply as T;
}

const ZONE = 'America/Sao_Paulo';

/** A time in GMT-3: "14:30" today, else "Dec 9 14:30". */
export function when(epoch?: number | null, seconds = false): string {
	if (!epoch) return '';
	const date = new Date(epoch * 1000);
	const time = date.toLocaleTimeString('en-GB', {
		hour: '2-digit',
		minute: '2-digit',
		...(seconds ? { second: '2-digit' } : {}),
		timeZone: ZONE,
	});
	const day = (d: Date) => d.toLocaleDateString('en-CA', { timeZone: ZONE });
	if (day(new Date()) === day(date)) return time;
	return `${date.toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: ZONE })} ${time}`;
}

/** "now", "5 min ago", "3 h ago", "2 d ago". */
export function ago(epoch?: number | null): string {
	if (!epoch) return '';
	const minutes = Math.round((Date.now() / 1000 - epoch) / 60);
	if (minutes < 1) return 'now';
	if (minutes < 60) return `${minutes} min ago`;
	const hours = Math.round(minutes / 60);
	return hours < 48 ? `${hours} h ago` : `${Math.round(hours / 24)} d ago`;
}

export type Tone = 'ok' | 'warn' | 'bad' | 'off';

/** The status pill classes, in the palette of the web UI (patch 10). */
export const TONE_CLASS: Record<Tone, string> = {
	ok: 'bg-emerald-500/15 text-emerald-400',
	warn: 'bg-amber-400/15 text-amber-300',
	bad: 'bg-destructive/20 text-rose-400',
	off: 'bg-muted text-muted-foreground',
};
