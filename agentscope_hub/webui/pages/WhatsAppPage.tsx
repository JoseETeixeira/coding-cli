// The WhatsApp page (webui/build.py patch 13): the state of the self-chat
// bridge, its notice switches, the self-chat commands and the last bridge
// events. It is a page of the web UI, inside the app layout with the sidebar.
// The hub routes are `hub-api/whatsapp/*` (agentscope_hub/whatsapp_bridge.py).
import { useCallback, useEffect, useRef, useState } from 'react';
import { toast } from 'sonner';

import { hubCall, TONE_CLASS, type Tone, when } from './hub';
import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import { cn } from '@/lib/utils';

const API = 'hub-api/whatsapp';

interface Settings {
	enabled?: boolean;
	media?: boolean;
	agent?: string;
	kinds: Record<string, boolean>;
	labels: Record<string, string>;
}

interface State {
	bridge?: { state?: string; me?: string; qr?: string };
	settings?: Settings;
	events?: { at: number; kind: string; detail?: string }[];
}

const STATES: Record<string, [string, Tone, string]> = {
	not_connected: ['Not connected', 'off', 'The sidecar did not call the hub. Start the unit agentscope-whatsapp.service.'],
	sidecar_offline: [
		'Sidecar offline',
		'bad',
		'The sidecar stopped calling the hub. Examine: journalctl --user -u agentscope-whatsapp',
	],
	starting: ['Starting', 'warn', 'The browser starts.'],
	qr: ['Scan the QR code', 'warn', ''],
	connected: ['Connected', 'ok', ''],
	disconnected: ['Disconnected', 'bad', 'The sidecar connects again in a few seconds.'],
	auth_failure: ['Sign-in failed', 'bad', 'Log out, then scan a new QR code.'],
	logged_out: ['Logged out', 'off', 'A new QR code comes in a few seconds.'],
};

function Section({ title, children }: { title: string; children: React.ReactNode }) {
	return (
		<section className="flex flex-col gap-y-2">
			<h2 className="text-sm font-medium text-foreground">{title}</h2>
			<div className="rounded-lg border bg-card px-3.5 py-3 text-sm">{children}</div>
		</section>
	);
}

export function WhatsAppPage() {
	const [data, setData] = useState<State | null>(null);
	const [error, setError] = useState('');
	const saving = useRef(false);

	const refresh = useCallback(async () => {
		if (saving.current) return;
		try {
			setData(await hubCall<State>('GET', API));
			setError('');
		} catch (e) {
			setError((e as Error).message);
		}
	}, []);

	useEffect(() => {
		refresh();
		const timer = setInterval(refresh, 3000);
		return () => clearInterval(timer);
	}, [refresh]);

	const bridge = data?.bridge ?? {};
	const [label, tone, hint] = STATES[bridge.state ?? ''] ?? [bridge.state || '…', 'off' as Tone, ''];
	const settings: Settings = data?.settings ?? { kinds: {}, labels: {} };
	const rows: [string, string, boolean][] = [['enabled', 'Send notices (all kinds)', !!settings.enabled]];
	for (const [kind, text] of Object.entries(settings.labels ?? {})) rows.push([kind, text, !!settings.kinds?.[kind]]);
	rows.push(['media', 'Send media with notices: the final in-game stills and video of visual work', !!settings.media]);

	const save = async (kind: string, value: boolean) => {
		saving.current = true;
		try {
			const body = ['enabled', 'media'].includes(kind) ? { [kind]: value } : { kinds: { [kind]: value } };
			setData(await hubCall<State>('PUT', `${API}/settings`, body));
			toast.success('Saved.');
		} catch (e) {
			toast.error(`Not saved: ${(e as Error).message}`);
		} finally {
			saving.current = false;
		}
	};

	const logout = async () => {
		if (!window.confirm('Log out of WhatsApp on this computer? You must scan a new QR code after this.')) return;
		try {
			setData(await hubCall<State>('POST', `${API}/logout`));
			toast.success('Log out sent to the sidecar.');
		} catch (e) {
			toast.error(`Log out failed: ${(e as Error).message}`);
		}
	};

	return (
		<div className="flex h-full min-h-0 flex-col p-[18px]" data-whatsapp="page">
			<header className="flex flex-col gap-y-1 pb-3">
				<h1 className="text-lg font-medium tracking-[-0.015em] text-foreground">WhatsApp</h1>
				<p className="max-w-[80ch] text-sm text-muted-foreground">
					The bridge reads and sends only in your own <b className="font-semibold">Message yourself</b> chat. It
					ignores every other chat, group and contact. Each bot message starts with 🤖.
				</p>
			</header>
			<div className="min-h-0 flex-1 overflow-y-auto pr-1">
				<div className="flex max-w-[960px] flex-col gap-y-6 pb-10">
					<Section title="State">
						<div className="flex flex-wrap items-center gap-2">
							<span className={cn('rounded-full px-2 py-px text-xs font-semibold', TONE_CLASS[tone])}>{label}</span>
							{bridge.state === 'connected' && bridge.me && (
								<span className="text-muted-foreground">as {bridge.me}</span>
							)}
							<span className="ml-auto" />
							<Button
								variant="destructive"
								size="sm"
								disabled={!['connected', 'qr', 'auth_failure'].includes(bridge.state ?? '')}
								onClick={logout}
							>
								Log out
							</Button>
						</div>
						{(error || hint) && (
							<div className={cn('mt-2', error ? 'text-rose-400' : 'text-muted-foreground')}>
								{error ? `The hub does not answer: ${error}` : hint}
							</div>
						)}
						{bridge.state === 'qr' && bridge.qr && (
							<div className="mt-3 flex flex-col gap-2">
								<p>On the phone: WhatsApp → Settings → Linked devices → Link a device. Then scan this code.</p>
								<img
									src={bridge.qr}
									alt="WhatsApp QR code"
									className="size-64 rounded-md bg-white p-2"
								/>
							</div>
						)}
					</Section>

					<Section title="Notices">
						<div className="flex flex-col gap-2.5">
							{rows.map(([kind, text, value]) => (
								<label key={kind} className="flex cursor-pointer items-center gap-3">
									<Switch checked={value} onCheckedChange={(checked) => save(kind, checked)} />
									<span>{text}</span>
								</label>
							))}
						</div>
					</Section>

					<Section title="Commands in the self-chat">
						<ul className="flex list-disc flex-col gap-1.5 pl-5 [&_code]:font-mono [&_code]:text-xs">
							<li>
								<code>new: &lt;text&gt;</code> or <code>/new &lt;text&gt;</code> — start a new session of the{' '}
								{settings.agent || 'manager'} agent.
							</li>
							<li>
								<code>status</code> — active teams and running members. <code>help</code> — the commands and the
								active sessions.
							</li>
							<li>
								<code>#s3 &lt;text&gt;</code> — send text to session #s3 (its queue). <code>#q7 &lt;answer&gt;</code>{' '}
								— answer question #q7.
							</li>
							<li>
								Quote-reply a notice to send text to its session. Quote-reply a question to answer it. The first
								answer wins: the web UI chat can also answer.
							</li>
						</ul>
					</Section>

					<Section title="Last 20 bridge events">
						{(data?.events ?? []).length === 0 ? (
							<div className="text-muted-foreground">No events yet.</div>
						) : (
							<table className="w-full text-[13px]">
								<tbody>
									{(data?.events ?? []).map((row, index) => (
										<tr key={index} className="border-b border-border/50 last:border-0">
											<td className="whitespace-nowrap py-1 pr-3 font-mono text-xs text-muted-foreground">
												{when(row.at, true)}
											</td>
											<td className="whitespace-nowrap py-1 pr-3 font-mono text-xs">{row.kind}</td>
											<td className="w-full break-words py-1">{row.detail || ''}</td>
										</tr>
									))}
								</tbody>
							</table>
						)}
					</Section>
				</div>
			</div>
		</div>
	);
}
