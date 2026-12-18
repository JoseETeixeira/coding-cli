// The Accounts page (webui/build.py patch 13): the Claude account list, the
// usage of the other providers and of JEV (TypeSafe). It is a page of the
// web UI, inside the app layout with the sidebar. The hub routes are
// `hub-api/claude-accounts/*` (agentscope_hub/service.py, claude_accounts.py,
// provider_usage.py). No reply holds a token.
import { ArrowDown, ArrowUp, RefreshCw } from 'lucide-react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { toast } from 'sonner';

import { ago, hubCall, TONE_CLASS, type Tone, when } from './hub';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { cn } from '@/lib/utils';

const API = 'hub-api/claude-accounts';

interface UsageWindow {
	name?: string;
	utilization?: number;
	resetsAt?: number;
}

interface Usage {
	windows?: UsageWindow[];
	unifiedWindows?: Record<string, UsageWindow>;
	rateLimitType?: string;
	utilization?: number;
	resetsAt?: number;
}

interface Account {
	id: string;
	label: string;
	kind: 'login' | 'token' | 'api';
	status: string;
	enabled: boolean;
	limited_until?: number | null;
	identity?: { email?: string; subscriptionType?: string } | null;
	detail?: string | null;
	tested?: { ok: boolean; message?: string; at?: number } | null;
	sessions?: number;
	turns?: number;
	last_used?: number | null;
	usage_at?: number | null;
	usage?: Usage | null;
	last4?: string | null;
}

interface Login {
	id: string;
	state: string;
	label?: string;
	account_id?: string | null;
	url?: string | null;
	error?: string | null;
}

interface Listing {
	accounts: Account[];
	logins?: Login[];
	next?: string | null;
	api_keys?: boolean;
}

interface Provider {
	id: string;
	label?: string;
	model?: string;
	status: string;
	detail?: string;
	usage?: Usage | null;
	checked_at?: number | null;
	api?: { state: string; until?: number | null; turns?: number } | null;
}

interface Jev {
	status: string;
	label: string;
	key: boolean;
	models: string[];
	model?: string | null;
	detail?: string;
	usage?: { runs: number; calls: number; input: number; output: number; first?: number | null; last?: number | null } | null;
	usage_note?: string;
	console?: string;
	checked_at?: number | null;
}

const STATE_TEXT: Record<string, string> = {
	ready: 'Ready',
	limited: 'Limited',
	login: 'Sign in again',
	off: 'Off',
	unknown: 'Unknown',
	nokey: 'No API key',
	refused: 'Refused key',
};
const STATE_TONE: Record<string, Tone> = { ready: 'ok', limited: 'warn', login: 'bad', refused: 'bad' };
const API_TEXT: Record<string, string> = {
	available: 'Available',
	'in use': 'In use',
	exhausted: 'Exhausted',
	'no key': 'No API key',
};
const FLOW_TEXT: Record<string, string> = {
	starting: 'Starting the sign-in…',
	waiting: 'Waiting for the code',
	checking: 'Checking the code…',
	done: 'Signed in. The account is in the list.',
	failed: 'The sign-in failed',
	cancelled: 'Cancelled',
};
const FLOW_END = ['done', 'failed', 'cancelled'];
const WINDOW_NAMES: Record<string, string> = {
	five_hour: '5 h',
	seven_day: '7 days',
	seven_day_opus: '7 days Opus',
	seven_day_sonnet: '7 days Sonnet',
};

function Pill({ status, text }: { status: string; text?: string }) {
	return (
		<span
			className={cn(
				'rounded-full px-2 py-px text-xs font-semibold',
				TONE_CLASS[STATE_TONE[status] ?? 'off'],
			)}
		>
			{text ?? STATE_TEXT[status] ?? status}
		</span>
	);
}

function Tag({ children }: { children: React.ReactNode }) {
	return (
		<Badge variant="outline" className="font-mono text-[10.5px] font-normal text-muted-foreground">
			{children}
		</Badge>
	);
}

/** The usage windows of a card: a name, a bar and a percentage each. */
function Windows({ usage }: { usage?: Usage | null }) {
	if (!usage) return null;
	const rows: [string | undefined, UsageWindow][] = Array.isArray(usage.windows)
		? usage.windows.map((w) => [w?.name, w])
		: usage.unifiedWindows && typeof usage.unifiedWindows === 'object'
			? Object.entries(usage.unifiedWindows)
			: usage.rateLimitType
				? [[usage.rateLimitType, usage]]
				: [];
	const items = rows.filter(([, w]) => w && typeof w.utilization === 'number');
	if (!items.length) return null;
	return (
		<div className="flex flex-wrap items-center gap-x-4 gap-y-1">
			{items.map(([name, w], index) => {
				const pct = Math.round((w.utilization ?? 0) * 100);
				const bar = pct >= 90 ? 'bg-rose-400' : pct >= 70 ? 'bg-amber-300' : 'bg-emerald-400';
				return (
					<span
						key={`${name}-${index}`}
						className="flex items-center gap-1.5 tabular-nums"
						title={w.resetsAt ? `Resets ${when(w.resetsAt)} GMT-3` : undefined}
					>
						{WINDOW_NAMES[name ?? ''] ?? (name ? String(name).replace(/_/g, ' ') : 'window')}
						<span className="h-1.5 w-20 overflow-hidden rounded-full bg-muted">
							<i className={cn('block h-full', bar)} style={{ width: `${Math.min(pct, 100)}%` }} />
						</span>
						{pct} %
					</span>
				);
			})}
		</div>
	);
}

function Section({ title, hint, children }: { title: string; hint?: React.ReactNode; children: React.ReactNode }) {
	return (
		<section className="flex flex-col gap-y-2">
			<h2 className="text-sm font-medium text-foreground">{title}</h2>
			{hint && <p className="text-xs text-muted-foreground">{hint}</p>}
			{children}
		</section>
	);
}

function Card({ className, children, ...props }: React.ComponentProps<'div'>) {
	return (
		<div className={cn('rounded-lg border bg-card px-3.5 py-3 text-sm', className)} {...props}>
			{children}
		</div>
	);
}

function AccountCard({
	account,
	index,
	count,
	total,
	busy,
	apiKeys,
	onAct,
	onMove,
	onTest,
	onSignIn,
	onReplace,
}: {
	account: Account;
	index: number;
	count: number;
	total: number;
	busy: boolean;
	apiKeys: boolean;
	onAct: (id: string, fn: () => Promise<Listing | unknown>) => void;
	onMove: (index: number, step: number) => void;
	onTest: (account: Account) => void;
	onSignIn: (label: string, id: string) => void;
	onReplace: (account: Account) => void;
}) {
	const a = account;
	const [name, setName] = useState(a.label);
	const [removing, setRemoving] = useState(false);
	useEffect(() => setName(a.label), [a.label]);
	useEffect(() => {
		if (!removing) return;
		const timer = setTimeout(() => setRemoving(false), 4000);
		return () => clearTimeout(timer);
	}, [removing]);

	let pill = STATE_TEXT[a.status] ?? a.status;
	if (a.status === 'limited' && a.limited_until) pill = `Limited until ${when(a.limited_until)}`;
	if (a.kind === 'api') {
		if (a.status === 'ready') pill = a.sessions ? 'In use' : 'Available';
		if (a.status === 'limited') pill = a.limited_until ? `Exhausted until ${when(a.limited_until)}` : 'Exhausted';
	}
	const details: string[] = [];
	if (a.identity?.email) {
		details.push(`${a.identity.email}${a.identity.subscriptionType ? ` · ${a.identity.subscriptionType}` : ''}`);
	}
	if (a.detail && a.status !== 'off') details.push(a.detail);
	else if (a.tested && !a.tested.ok) details.push(`Last test: ${a.tested.message ?? ''}`);
	const used: string[] = [];
	if (a.sessions) used.push(`${a.sessions} live session${a.sessions === 1 ? '' : 's'}`);
	if (a.turns) used.push(`${a.turns} turn${a.turns === 1 ? '' : 's'}`);
	if (a.last_used) used.push(`last used ${ago(a.last_used)}`);
	if (a.tested?.ok) used.push(`test passed ${ago(a.tested.at)}`);
	if (a.usage_at) used.push(`usage from ${ago(a.usage_at)}`);
	const tag =
		a.kind === 'login' ? 'login in ~/.claude' : a.kind === 'api' ? (a.last4 ? `API key …${a.last4}` : 'API key') : 'token';
	const rename = () => {
		const label = name.trim();
		if (label && label !== a.label) onAct(a.id, () => hubCall('PATCH', `${API}/${a.id}`, { label }));
		else setName(a.label);
	};

	return (
		<Card className={cn('grid grid-cols-[28px_1fr_auto] items-start gap-x-3 gap-y-1', !a.enabled && 'opacity-70')}>
			<div className="pt-0.5 font-mono text-[13px] font-semibold text-muted-foreground">{index + 1}.</div>
			<div className="flex min-w-0 flex-wrap items-center gap-2">
				<input
					className="field-sizing-content -ml-1.5 min-w-0 max-w-full rounded-md border border-transparent bg-transparent px-1 py-px text-[15px] font-semibold text-foreground outline-none hover:border-border focus:border-ring focus:bg-background"
					value={name}
					maxLength={80}
					aria-label="Account name"
					size={Math.max(6, name.length)}
					onChange={(e) => setName(e.target.value)}
					onBlur={rename}
					onKeyDown={(e) => {
						if (e.key === 'Enter') e.currentTarget.blur();
						if (e.key === 'Escape') {
							setName(a.label);
							setTimeout(() => (e.target as HTMLInputElement).blur());
						}
					}}
				/>
				<Tag>{tag}</Tag>
				<Pill status={a.status} text={pill} />
			</div>
			<div className="row-span-2 flex max-w-[320px] flex-wrap justify-end gap-1.5">
				<Button
					variant="outline"
					size="icon-sm"
					title="Move up"
					disabled={index === 0 || index === count || busy}
					onClick={() => onMove(index, -1)}
				>
					<ArrowUp />
				</Button>
				<Button
					variant="outline"
					size="icon-sm"
					title="Move down"
					disabled={index === count - 1 || index === total - 1 || busy}
					onClick={() => onMove(index, 1)}
				>
					<ArrowDown />
				</Button>
				<Button
					variant="outline"
					size="sm"
					disabled={busy}
					onClick={() => onAct(a.id, () => hubCall('PATCH', `${API}/${a.id}`, { enabled: !a.enabled }))}
				>
					{a.enabled ? 'Turn off' : 'Turn on'}
				</Button>
				<Button
					variant="outline"
					size="sm"
					disabled={busy || a.status === 'off'}
					title="One short Haiku turn on this account"
					onClick={() => onTest(a)}
				>
					{busy ? 'Testing…' : 'Test'}
				</Button>
				{(a.status === 'limited' || a.status === 'login') && (
					<Button
						variant="outline"
						size="sm"
						disabled={busy}
						title="Try this account again on the next turn"
						onClick={() => onAct(a.id, () => hubCall('POST', `${API}/${a.id}/clear`))}
					>
						Clear
					</Button>
				)}
				{a.kind === 'api' && apiKeys && (
					<Button variant="outline" size="sm" disabled={busy} title="Give this row a new key" onClick={() => onReplace(a)}>
						Replace key
					</Button>
				)}
				{a.kind === 'token' && (
					<Button variant="outline" size="sm" disabled={busy} onClick={() => onSignIn(a.label, a.id)}>
						Sign in again
					</Button>
				)}
				{(a.kind === 'token' || (a.kind === 'api' && apiKeys)) && (
					<Button
						variant="destructive"
						size="sm"
						disabled={busy}
						onClick={() => {
							if (!removing) {
								setRemoving(true);
								return;
							}
							setRemoving(false);
							onAct(a.id, () => hubCall('DELETE', `${API}/${a.id}`));
						}}
					>
						{removing ? 'Click again to remove' : 'Remove'}
					</Button>
				)}
			</div>
			<div className="col-start-2 flex flex-col gap-1 text-[13px] text-muted-foreground">
				<Windows usage={a.usage} />
				{details.map((text, i) => (
					<div key={i} className="break-words">
						{text}
					</div>
				))}
				{a.kind === 'login' && a.status === 'login' && (
					<div>
						Sign in again in a terminal: <code className="font-mono text-xs">claude auth login</code>, then Clear.
					</div>
				)}
				{used.length > 0 && <div>{used.join(' · ')}</div>}
			</div>
		</Card>
	);
}

function ProviderCard({ row }: { row: Provider }) {
	return (
		<Card className="flex flex-col gap-1">
			<div className="flex min-w-0 flex-wrap items-center gap-2">
				<span className="text-[15px] font-semibold text-foreground">{row.label || row.id}</span>
				{row.model && <Tag>{row.model}</Tag>}
				<Pill status={STATE_TEXT[row.status] ? row.status : 'unknown'} />
			</div>
			<div className="flex flex-col gap-1 text-[13px] text-muted-foreground">
				<Windows usage={row.usage} />
				{row.detail && <div className="break-words">{row.detail}</div>}
				{row.api && (
					<div className="break-words">
						{`OpenAI API credits: ${API_TEXT[row.api.state] ?? row.api.state}`}
						{row.api.until ? ` until ${when(row.api.until)}` : ''}
						{row.api.turns ? ` · ${row.api.turns} turn${row.api.turns === 1 ? '' : 's'}` : ''}
					</div>
				)}
				{row.checked_at ? <div>usage from {ago(row.checked_at)}</div> : null}
			</div>
		</Card>
	);
}

const count = new Intl.NumberFormat('en-US');

/** JEV (TypeSafe): the key check, the models and the token counts that exist on this host. */
function JevCard({ jev, error }: { jev: Jev | null; error: string }) {
	if (!jev) {
		return <Card className="text-muted-foreground">{error ? `JEV usage is not available: ${error}` : 'Loading…'}</Card>;
	}
	const usage = jev.usage;
	return (
		<Card className="flex flex-col gap-1" data-accounts="jev">
			<div className="flex min-w-0 flex-wrap items-center gap-2">
				<span className="text-[15px] font-semibold text-foreground">{jev.label || 'JEV (TypeSafe)'}</span>
				{jev.model && <Tag>{jev.model}</Tag>}
				<Pill status={STATE_TEXT[jev.status] ? jev.status : 'unknown'} />
			</div>
			<div className="flex flex-col gap-1 text-[13px] text-muted-foreground">
				{usage && usage.calls > 0 ? (
					<div className="tabular-nums">
						{count.format(usage.calls)} call{usage.calls === 1 ? '' : 's'} in {usage.runs} Autopilot run
						{usage.runs === 1 ? '' : 's'} · {count.format(usage.input)} input tokens · {count.format(usage.output)}{' '}
						output tokens
						{usage.first ? ` · ${when(usage.first)} to ${when(usage.last)} GMT-3` : ''}
					</div>
				) : (
					<div>No JEV token count is recorded on this host.</div>
				)}
				{jev.usage_note && <div className="break-words">{jev.usage_note}</div>}
				{(jev.models ?? []).length > 0 && <div>Models of the key: {jev.models.join(', ')}</div>}
				{jev.detail && <div className="break-words">{jev.detail}</div>}
				<div>
					{jev.console && (
						<>
							Spend and balance:{' '}
							<a className="text-emerald-400 hover:underline" href={jev.console} target="_blank" rel="noopener noreferrer">
								{jev.console.replace(/^https:\/\//, '')}
							</a>
						</>
					)}
					{jev.checked_at ? ` · checked ${ago(jev.checked_at)}` : ''}
				</div>
			</div>
		</Card>
	);
}

function LoginFlow({
	flow,
	onClose,
	onCancel,
	onSubmit,
}: {
	flow: Login;
	onClose: () => void;
	onCancel: () => void;
	onSubmit: (code: string) => Promise<boolean>;
}) {
	const [code, setCode] = useState('');
	const open = !FLOW_END.includes(flow.state);
	const target = flow.account_id ? `the account “${flow.label}”` : flow.label ? `“${flow.label}”` : 'the new account';
	const safeUrl = /^https:\/\/([a-z0-9-]+\.)*(claude\.com|claude\.ai|anthropic\.com)\//i.test(flow.url || '')
		? flow.url!
		: '';
	const submit = async () => {
		if (!code.trim()) return;
		if (await onSubmit(code.trim())) setCode('');
	};
	return (
		<div className="mt-3 flex flex-col gap-2.5 border-t pt-3" data-accounts="flow">
			<div className="flex flex-wrap items-center gap-2">
				<span
					className={cn(
						'font-semibold',
						flow.state === 'failed' && 'text-rose-400',
						flow.state === 'done' && 'text-emerald-400',
					)}
				>
					Sign-in for {target}: {FLOW_TEXT[flow.state] ?? flow.state}
				</span>
				<Button variant="outline" size="sm" onClick={open ? onCancel : onClose}>
					{open ? 'Cancel' : 'Close'}
				</Button>
			</div>
			{flow.error && <div className="text-rose-400">{flow.error}</div>}
			{open && (
				<ol className="flex list-decimal flex-col gap-1.5 pl-5">
					<li>
						{safeUrl ? (
							<a className="text-emerald-400 hover:underline" href={safeUrl} target="_blank" rel="noopener noreferrer">
								Open the Claude sign-in page
							</a>
						) : (
							'Wait for the sign-in link…'
						)}
						<span className="text-muted-foreground">
							{' '}
							Sign in with the account that you add. If this browser is signed in to another Claude account, open the
							link in a private window.
						</span>
					</li>
					<li>Approve the access, then copy the code that the page shows.</li>
					<li>
						<div className="flex flex-wrap items-center gap-2">
							<Input
								className="flex-[1_1_220px]"
								placeholder="Paste the code from the Claude page"
								autoComplete="off"
								disabled={flow.state !== 'waiting'}
								value={code}
								onChange={(e) => setCode(e.target.value)}
								onKeyDown={(e) => e.key === 'Enter' && submit()}
							/>
							<Button disabled={flow.state !== 'waiting'} onClick={submit}>
								Submit code
							</Button>
						</div>
					</li>
				</ol>
			)}
		</div>
	);
}

export function AccountsPage() {
	const [data, setData] = useState<Listing | null>(null);
	const [error, setError] = useState('');
	const [providers, setProviders] = useState<Provider[] | null>(null);
	const [jev, setJev] = useState<Jev | null>(null);
	const [jevError, setJevError] = useState('');
	const [busy, setBusy] = useState<Set<string>>(new Set());
	const [hidden, setHidden] = useState<Set<string>>(new Set());
	const [newLabel, setNewLabel] = useState('');
	const [tokenLabel, setTokenLabel] = useState('');
	const [tokenValue, setTokenValue] = useState('');
	const [apiLabel, setApiLabel] = useState('');
	const [apiKey, setApiKey] = useState('');
	const [replacing, setReplacing] = useState<string | null>(null);
	const apiKeyRef = useRef<HTMLInputElement>(null);
	const providersAt = useRef(0);
	const jevAt = useRef(0);

	const refresh = useCallback(async () => {
		try {
			setData(await hubCall<Listing>('GET', API));
			setError('');
		} catch (e) {
			setError((e as Error).message);
		}
	}, []);

	const refreshProviders = useCallback(async (force = false) => {
		// The hub keeps the provider reads for 60 seconds; this page asks about once a minute.
		if (!force && Date.now() - providersAt.current < 60_000) return;
		providersAt.current = Date.now();
		try {
			const reply = await hubCall<{ providers: Provider[] }>('GET', `${API}/providers`);
			if (Array.isArray(reply.providers)) setProviders(reply.providers);
		} catch {
			setProviders((rows) => rows ?? []);
		}
	}, []);

	const refreshJev = useCallback(async (force = false) => {
		if (!force && Date.now() - jevAt.current < 60_000) return;
		jevAt.current = Date.now();
		try {
			setJev(await hubCall<Jev>('GET', `${API}/jev`));
			setJevError('');
		} catch (e) {
			setJevError((e as Error).message);
		}
	}, []);

	const flowsOpen = (data?.logins ?? []).some((f) => !FLOW_END.includes(f.state));
	useEffect(() => {
		refresh();
		refreshProviders(true);
		refreshJev(true);
	}, [refresh, refreshProviders, refreshJev]);
	useEffect(() => {
		// 1.5 seconds while a sign-in is open, else 5 seconds.
		const timer = setInterval(() => {
			refresh();
			refreshProviders();
			refreshJev();
		}, flowsOpen ? 1500 : 5000);
		return () => clearInterval(timer);
	}, [flowsOpen, refresh, refreshProviders, refreshJev]);

	const act = useCallback(async (id: string, fn: () => Promise<Listing | unknown>) => {
		setBusy((set) => new Set(set).add(id));
		try {
			const reply = (await fn()) as Listing | undefined;
			if (reply && Array.isArray(reply.accounts)) setData(reply);
		} catch (e) {
			toast.error((e as Error).message);
		} finally {
			setBusy((set) => {
				const next = new Set(set);
				next.delete(id);
				return next;
			});
		}
	}, []);

	const accounts = data?.accounts ?? [];
	const subscriptions = accounts.filter((a) => a.kind !== 'api').length;
	const next = accounts.find((a) => a.id === data?.next);
	const flows = (data?.logins ?? []).filter((f) => !hidden.has(f.id));
	const target = replacing ? accounts.find((a) => a.id === replacing) : undefined;

	const move = (index: number, step: number) => {
		const ids = accounts.map((a) => a.id);
		const [id] = ids.splice(index, 1);
		ids.splice(index + step, 0, id);
		act(id, () => hubCall('POST', `${API}/order`, { ids }));
	};

	const test = (account: Account) =>
		act(account.id, async () => {
			const reply = await hubCall<Listing & { result: { ok: boolean; message?: string } }>(
				'POST',
				`${API}/${account.id}/test`,
			);
			const text = `${account.label}: ${reply.result.ok ? 'Claude answered.' : reply.result.message}`;
			if (reply.result.ok) toast.success(text);
			else toast.error(text);
			return reply;
		});

	const signIn = async (label: string, accountId: string | null) => {
		try {
			await hubCall('POST', `${API}/logins`, { label, account_id: accountId });
			await refresh();
			return true;
		} catch (e) {
			toast.error((e as Error).message);
			return false;
		}
	};

	const submitCode = async (flow: Login, code: string) => {
		try {
			await hubCall('POST', `${API}/logins/${flow.id}/code`, { code });
			await refresh();
			return true;
		} catch (e) {
			toast.error((e as Error).message);
			return false;
		}
	};

	const cancelFlow = async (flow: Login) => {
		try {
			await hubCall('DELETE', `${API}/logins/${flow.id}`);
			await refresh();
		} catch (e) {
			toast.error((e as Error).message);
		}
	};

	const saveToken = async () => {
		try {
			setData(await hubCall<Listing>('POST', `${API}/token`, { label: tokenLabel.trim(), token: tokenValue.trim() }));
			setTokenLabel('');
			setTokenValue('');
			toast.success('The token is saved.');
		} catch (e) {
			toast.error((e as Error).message);
		}
	};

	const saveApiKey = async () => {
		const value = apiKey.trim();
		if (!value.startsWith('sk-ant-')) {
			toast.error('An Anthropic API key starts with sk-ant-.');
			apiKeyRef.current?.focus();
			return;
		}
		try {
			setData(
				await hubCall<Listing>('POST', `${API}/api-keys`, { label: apiLabel.trim(), key: value, account_id: replacing }),
			);
			toast.success(replacing ? 'The new key is saved.' : 'The key is saved.');
			setApiKey('');
			setApiLabel('');
			setReplacing(null);
		} catch (e) {
			toast.error((e as Error).message);
		}
	};

	return (
		<div className="flex h-full min-h-0 flex-col p-[18px]" data-accounts="page">
			<header className="flex flex-col gap-y-1 pb-3">
				<div className="flex items-center gap-x-2">
					<h1 className="text-lg font-medium tracking-[-0.015em] text-foreground">Accounts</h1>
					<Button
						variant="ghost"
						size="icon"
						className="size-6"
						title="Read the usage again"
						aria-label="Read the usage again"
						onClick={() => {
							refresh();
							refreshProviders(true);
							refreshJev(true);
						}}
					>
						<RefreshCw className="size-3" />
					</Button>
				</div>
				<p className="max-w-[80ch] text-sm text-muted-foreground">
					Each turn of a Claude Code agent uses the first ready account in this list. When an account reaches its usage
					limit, the turn continues on the next account. After the accounts, the turn uses the Anthropic API keys, in
					their order. When none of them is ready, the turn continues on Codex (its plan, then the OpenAI API credits),
					then Grok, then Antigravity.
				</p>
			</header>
			<div className="min-h-0 flex-1 overflow-y-auto pr-1">
				<div className="flex max-w-[960px] flex-col gap-y-6 pb-10">
					<Section title="Claude">
						<Card>
							{error ? (
								<span className="text-rose-400">The hub did not answer: {error}</span>
							) : !data ? (
								'Loading…'
							) : next ? (
								<span>
									The next turn uses <b className="font-semibold">{next.label}</b>.
								</span>
							) : (
								<span className="text-rose-400">
									No account is ready. Agents use the fallback model of their session.
								</span>
							)}
						</Card>
						<div className="flex flex-col gap-2.5">
							{accounts.map((a, index) => (
								<AccountCard
									key={a.id}
									account={a}
									index={index}
									count={subscriptions}
									total={accounts.length}
									busy={busy.has(a.id)}
									apiKeys={!!data?.api_keys}
									onAct={act}
									onMove={move}
									onTest={test}
									onSignIn={(label, id) => signIn(label, id)}
									onReplace={(account) => {
										setReplacing(account.id);
										setTimeout(() => apiKeyRef.current?.focus());
									}}
								/>
							))}
						</div>
					</Section>

					<Section
						title="JEV (TypeSafe)"
						hint="The Autopilot decision model. The hub examines the key and reads the token counts on this host about once a minute."
					>
						<JevCard jev={jev} error={jevError} />
					</Section>

					<Section
						title="Other providers"
						hint="The hub reads this usage about once a minute. These cards have no account actions."
					>
						<div className="flex flex-col gap-2.5">
							{providers === null ? (
								<Card className="text-muted-foreground">Loading…</Card>
							) : providers.length === 0 ? (
								<Card className="text-muted-foreground">Usage is not available.</Card>
							) : (
								providers.map((row) => <ProviderCard key={row.id} row={row} />)
							)}
						</div>
					</Section>

					{data?.api_keys && (
						<Section title="Add an Anthropic API key">
							<Card className="flex flex-col gap-2.5">
								<p className="text-xs text-muted-foreground">
									The hub keeps the key in a private file and never shows it again. The list shows only its last 4
									characters. In a terminal, you can also run{' '}
									<code className="font-mono">
										cd ~/coding-cli &amp;&amp; ~/.local/share/agentscope/venv/bin/python -m agentscope_hub.add_api_key
										--label NAME
									</code>
									.
								</p>
								<div className="flex flex-wrap items-center gap-2">
									<Input
										className="flex-[1_1_220px]"
										placeholder="Name, for example Team credits"
										maxLength={80}
										autoComplete="off"
										value={apiLabel}
										onChange={(e) => setApiLabel(e.target.value)}
									/>
									<Input
										ref={apiKeyRef}
										className="flex-[1_1_220px]"
										type="password"
										placeholder="sk-ant-api03-…"
										autoComplete="new-password"
										spellCheck={false}
										value={apiKey}
										onChange={(e) => setApiKey(e.target.value)}
										onKeyDown={(e) => e.key === 'Enter' && saveApiKey()}
									/>
									<Button onClick={saveApiKey}>
										{target ? `Replace the key of “${target.label}”` : 'Add API key'}
									</Button>
									{target && (
										<Button variant="outline" onClick={() => setReplacing(null)}>
											Cancel
										</Button>
									)}
								</div>
							</Card>
						</Section>
					)}

					<Section title="Add a Claude account">
						<Card>
							<div className="flex flex-wrap items-center gap-2">
								<Input
									className="flex-[1_1_220px]"
									placeholder="Name, for example Work or Personal"
									maxLength={80}
									value={newLabel}
									onChange={(e) => setNewLabel(e.target.value)}
									onKeyDown={async (e) => {
										if (e.key === 'Enter' && (await signIn(newLabel.trim(), null))) setNewLabel('');
									}}
								/>
								<Button
									onClick={async () => {
										if (await signIn(newLabel.trim(), null)) setNewLabel('');
									}}
								>
									Sign in
								</Button>
							</div>
							{flows.map((flow) => (
								<LoginFlow
									key={flow.id}
									flow={flow}
									onClose={() => setHidden((set) => new Set(set).add(flow.id))}
									onCancel={() => cancelFlow(flow)}
									onSubmit={(code) => submitCode(flow, code)}
								/>
							))}
							<details className="mt-3.5">
								<summary className="cursor-pointer text-muted-foreground">Paste a token instead</summary>
								<p className="mt-2 text-xs text-muted-foreground">
									Run <code className="font-mono">claude setup-token</code> in a terminal, sign in with the account,
									and paste the token that it prints. The hub keeps the token in a private file and never shows it
									again.
								</p>
								<div className="mt-2.5 flex flex-wrap items-center gap-2">
									<Input
										className="flex-[1_1_160px]"
										placeholder="Name"
										maxLength={80}
										value={tokenLabel}
										onChange={(e) => setTokenLabel(e.target.value)}
									/>
									<Input
										className="flex-[1_1_220px]"
										type="password"
										placeholder="sk-ant-oat01-…"
										autoComplete="off"
										value={tokenValue}
										onChange={(e) => setTokenValue(e.target.value)}
									/>
									<Button variant="outline" onClick={saveToken}>
										Save
									</Button>
								</div>
							</details>
						</Card>
					</Section>
				</div>
			</div>
		</div>
	);
}
