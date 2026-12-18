"""Build the AgentScope web UI for the coding-cli agent service.

    python -m agentscope_hub.webui.build [--source DIR]

It copies the upstream frontend (``examples/web_ui/frontend`` of the
AgentScope checkout), applies thirteen small patches and builds it into
``~/.local/share/agentscope/webui``:

1. Vite ``base: './'``: asset URLs are relative to the page's ``<base>``.
2. The router basename comes from ``window.__AGENTSCOPE__.prefix``, which
   the service writes into the page (``/apps/agents`` behind the dev panel).
3. The page icon has a relative URL.
4. API URLs: upstream builds them with ``new URL('/path', serverUrl)``. That
   refuses a relative server URL, and a leading ``/`` drops the path of the
   server URL (``/apps/agents/api``). ``apiUrl()`` appends the path instead.
5. A sidebar button below Credentials opens the Accounts page
   (``/accounts``, a page of this UI since patch 13).
6. The provider cascade lists Muse Glimmer.
7. A sidebar button below the Accounts button opens the WhatsApp page
   (``/whatsapp``, a page of this UI since patch 13; the routes are in
   ``whatsapp_bridge.py``).
8. A click on a team member shows the plan of that member: its own session
   plan, and first the leader plan tasks whose ``owner`` is the member name or
   agent id (ids ``L<id>``). The plan panel opens once for a member plan.
9. The owner sees the name "Agents": page title, page icon, sidebar mark.
10. The Hermes Agent look (Nous Research ``hermes-agent`` web dashboard):
    always dark, teal canvas, cream text, emerald accent, Oswald headings,
    Mona Sans body, JetBrains Mono tool-call lines. The build also copies
    the three fonts to ``fonts/<name>.woff2`` for the old service pages
    ``accounts.html`` and ``whatsapp.html``, which use the same palette.
11. The hub ``AskUser`` tool (``questions.py``) shows its question. Upstream
    has no renderer for it: the chat showed a closed "Call tool AskUser" row
    with only "Running" in it, inside the closed "Called N tools" group, so
    the owner did not see the question. The row now shows the question and
    its context and options at all times, a hint while it waits for an answer,
    and the answer when opened. An AskUser call is never inside a
    closed tool group: it shows below the group, in a framed box.
12. A sidebar button below Skill Hub opens the Memory page
    (``/memory``, ``src/pages/memory`` in the frontend source): search,
    session read and read-only SQL on the event log (``eventlog``), through
    the hub routes ``/memory/*`` (``memory_api.py``).
13. The Accounts page (Claude accounts, JEV (TypeSafe) and the other
    providers) and the WhatsApp page are React pages of this UI
    (``webui/pages/``), inside the app layout with the sidebar. The
    Channels page, the Knowledge Bases page and chat panel, the tour and
    the language button are gone; the UI is in English.

A rebuild keeps ``hub-status/`` and each old asset file for 7 days after the
build that retired it (``carry``, ``.retired-assets.json``).

The service also seeds the server URL and the user name, so the setup page
does not open.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

STATE = Path(os.environ.get("AGENTSCOPE_HUB_STATE", "~/.local/share/agentscope")).expanduser()
SOURCE = Path("~/Projects/agentscope-stack/agentscope/examples/web_ui/frontend").expanduser()


def patch(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    if new in text:
        return
    if old not in text:
        raise SystemExit(f"patch anchor not found in {path}: {old!r}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


API_URL = """
/** Appends `path` to the server URL; a relative server URL resolves against the page. */
export const apiUrl = (path: string, base: string = getBaseUrl()): URL =>
	new URL(base.replace(/\\/+$/, '') + (path.startsWith('/') ? path : `/${path}`), window.location.href);
"""


def patch_api_urls(api: Path) -> None:
    """Patch 4: route every ``new URL(path, <server url>)`` through ``apiUrl``."""
    client = api / "client.ts"
    patch(client, "export const getBaseUrl = () => localStorage.getItem('server_url') ?? '';",
          "export const getBaseUrl = () => localStorage.getItem('server_url') ?? '';" + API_URL)
    patch(client, "const url = new URL(path, baseUrl ?? getBaseUrl());",
          "const url = apiUrl(path, baseUrl ?? getBaseUrl());")
    call = re.compile(r"new URL\(\s*([^;]+?),\s*getBaseUrl\(\),?\s*\)", re.S)
    for path in sorted(api.glob("*.ts")):
        if path.name == "client.ts":
            continue
        text = path.read_text(encoding="utf-8")
        new = call.sub(lambda m: f"apiUrl({m.group(1).strip()})", text)
        if new != text:
            new = new.replace("getBaseUrl, getUserId } from './client';", "getBaseUrl, getUserId, apiUrl } from './client';", 1)
            if "apiUrl } from './client'" not in new:
                raise SystemExit(f"cannot add the apiUrl import in {path}")
            if len(re.findall(r"\bgetBaseUrl\b", new)) == 1:
                new = new.replace("getBaseUrl, ", "", 1)
            path.write_text(new, encoding="utf-8")
    left = [str(p) for p in api.glob("*.ts") if re.search(r"new URL\([^)]*getBaseUrl", p.read_text(encoding="utf-8"))]
    if left:
        raise SystemExit(f"unpatched server URL joins in {left}")


ACCOUNTS_BUTTON = """
							<SidebarMenuItem>
								<SidebarMenuButton
									tooltip={{ children: 'Accounts', hidden: false }}
									// Patch 13: a page of this UI (src/pages/hub/AccountsPage.tsx).
									isActive={location.pathname === '/accounts'}
									onClick={() => navigate('/accounts')}
									className="justify-center"
								>
									<UsersRound />
								</SidebarMenuButton>
							</SidebarMenuItem>"""


def patch_sidebar(path: Path) -> None:
    """Patch 5: the Accounts button, after the Credentials button."""
    patch(path, "\tUserRound,\n} from 'lucide-react';", "\tUserRound,\n\tUsersRound,\n} from 'lucide-react';")
    text = path.read_text(encoding="utf-8")
    if "navigate('/accounts')" in text:
        return
    anchor = text.find("onClick={() => navigate('/credential')}")
    end = text.find("</SidebarMenuItem>", anchor) if anchor >= 0 else -1
    if end < 0:
        raise SystemExit(f"patch anchor not found in {path}: the Credentials button")
    end += len("</SidebarMenuItem>")
    path.write_text(text[:end] + ACCOUNTS_BUTTON + text[end:], encoding="utf-8")


WHATSAPP_BUTTON = """
							<SidebarMenuItem>
								<SidebarMenuButton
									tooltip={{ children: 'WhatsApp', hidden: false }}
									// Patch 13: a page of this UI (src/pages/hub/WhatsAppPage.tsx).
									isActive={location.pathname === '/whatsapp'}
									onClick={() => navigate('/whatsapp')}
									className="justify-center"
								>
									<MessageCircle />
								</SidebarMenuButton>
							</SidebarMenuItem>"""


def patch_whatsapp(path: Path) -> None:
    """Patch 7: the WhatsApp button, after the Accounts button (patch 5)."""
    patch(path, "\tUsersRound,\n} from 'lucide-react';", "\tUsersRound,\n\tMessageCircle,\n} from 'lucide-react';")
    text = path.read_text(encoding="utf-8")
    if "'WhatsApp'" in text:
        return
    anchor = text.find("navigate('/accounts')")
    end = text.find("</SidebarMenuItem>", anchor) if anchor >= 0 else -1
    if end < 0:
        raise SystemExit(f"patch anchor not found in {path}: the Accounts button")
    end += len("</SidebarMenuItem>")
    path.write_text(text[:end] + WHATSAPP_BUTTON + text[end:], encoding="utf-8")


MEMBER_PLAN_PAGE = """
	// Patch 8 (coding-cli): the leader plan tasks whose owner is the focused member.
	// `null` when no member has the focus (the leader view stays as upstream).
	const memberKeys = focusedMember
		? [focusedMember.agent.id, focusedMember.agent.data?.name]
				.filter((key): key is string => typeof key === 'string' && key.trim() !== '')
				.map((key) => key.trim().toLowerCase())
		: [];
	const leaderPlan =
		(currentView?.session.state as
			| { tasks_context?: { tasks?: import('@agentscope-ai/agentscope/state').Task[] } }
			| undefined)?.tasks_context?.tasks ?? [];
	const assignedTasks = focusedMember
		? leaderPlan.filter(
				(task) => !!task.owner && memberKeys.includes(task.owner.trim().toLowerCase()),
			)
		: null;
"""

MEMBER_PLAN_PROP = """
	/**
	 * Patch 8 (coding-cli): leader plan tasks with this member as owner.
	 * `null` in the leader view. The plan panel lists them first as `#L<id>`.
	 */
	assignedTasks?: import('@agentscope-ai/agentscope/state').Task[] | null;
	onStartFresh?: () => void;"""

MEMBER_PLAN_VIEW = """
	// Patch 8 (coding-cli): a member view also lists the leader plan tasks
	// that have the member as owner, with ids `L<id>`. The plan panel opens
	// once per member session that has a plan, as it does for a stream update.
	const shownTasksContext = useMemo<TaskContext | null>(() => {
		const assigned = (assignedTasks ?? []).map((task) => ({
			...task,
			id: `L${task.id}`,
			blocks: task.blocks.map((id) => `L${id}`),
			blocked_by: task.blocked_by.map((id) => `L${id}`),
		}));
		if (assigned.length === 0) return tasksContext;
		return { ...(tasksContext ?? {}), tasks: [...assigned, ...(tasksContext?.tasks ?? [])] };
	}, [tasksContext, assignedTasks]);
	const isMemberView = assignedTasks != null;
	const shownTaskCount = shownTasksContext?.tasks.length ?? 0;
	useEffect(() => {
		if (!isMemberView || !sessionId || shownTaskCount === 0) return;
		if (taskPanelOpenedForRef.current === sessionId) return;
		taskPanelOpenedForRef.current = sessionId;
		setPanelLayout((layout) => openPanelInLayout(layout, 'plan'));
	}, [isMemberView, sessionId, shownTaskCount]);

	// Build the panel descriptors with live data."""


def patch_member_plan(page: Path, viewport: Path) -> None:
    """Patch 8: a click on a team member shows the plan of that member.

    The member session has its own plan (``TaskCreate`` is on for each
    session). The panel also lists the leader plan tasks whose ``owner`` is
    the member name or agent id."""
    patch(page, "\t// Remember where the user was, so coming back to a bare `/chat` —",
          MEMBER_PLAN_PAGE.lstrip("\n") + "\n\t// Remember where the user was, so coming back to a bare `/chat` —")
    patch(page, "\t\t\t\t\tsessionId={effectiveSessionId}\n\t\t\t\t\tonSessionsChanged={refetchSessions}\n",
          "\t\t\t\t\tsessionId={effectiveSessionId}\n\t\t\t\t\tassignedTasks={assignedTasks}\n"
          "\t\t\t\t\tonSessionsChanged={refetchSessions}\n")
    patch(viewport, "\n\tonStartFresh?: () => void;", MEMBER_PLAN_PROP)
    patch(viewport, "export function ChatViewport({ agentId, sessionId, onSessionsChanged, onStartFresh }: ChatViewportProps) {",
          "export function ChatViewport({ agentId, sessionId, assignedTasks = null, onSessionsChanged, onStartFresh }: ChatViewportProps) {")
    patch(viewport, "\n\t// Build the panel descriptors with live data.", MEMBER_PLAN_VIEW)
    patch(viewport, "content: <TaskPanel tasksContext={tasksContext} />,",
          "content: <TaskPanel tasksContext={shownTasksContext} />,")
    patch(viewport, "\t\t[\n\t\t\tt,\n\t\t\ttasksContext,\n", "\t\t[\n\t\t\tt,\n\t\t\tshownTasksContext,\n")


AGENTS_LOGO = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
<rect width="64" height="64" rx="12" fill="#041c1c"/>
<rect x="2" y="2" width="60" height="60" rx="10" fill="none" stroke="#ffe6cb" stroke-opacity=".28" stroke-width="2"/>
<path fill="#ffe6cb" fill-rule="evenodd" d="M32 12 50 52h-8l-3.6-9H25.6L22 52h-8Zm-3.8 24.5h7.6L32 26.8Z"/>
<circle cx="50" cy="14" r="4" fill="#34d399"/>
</svg>
"""

AGENTS_BRAND = """<div className="flex flex-col items-center gap-1 mt-2" title="Agents">
					{/* Patch 9 (coding-cli): the owner sees the name "Agents". */}
					<img src="agentscope.svg" alt="" className="size-8 rounded-md" />
					<span className="agents-wordmark">Agents</span>
				</div>"""


def patch_agents_name(work: Path) -> None:
    """Patch 9: the owner sees the name "Agents", not "AgentScope": the page
    title, the page icon, the sidebar mark and the setup error text. Code
    identifiers, paths and the API keep their names."""
    patch(work / "index.html", "<title>AgentScope</title>", "<title>Agents</title>")
    (work / "public/agentscope.svg").write_text(AGENTS_LOGO, encoding="utf-8")
    sidebar = work / "src/components/layout/AppSidebar.tsx"
    text = sidebar.read_text(encoding="utf-8")
    if "agents-wordmark" not in text:
        old = re.search(r'<div className="flex items-center justify-center size-8 mt-2 rounded-full bg-primary">\s*'
                        r'<AgentScope [^>]*/>\s*</div>', text)
        if not old:
            raise SystemExit(f"patch anchor not found in {sidebar}: the AgentScope logo")
        sidebar.write_text(text[:old.start()] + AGENTS_BRAND + text[old.end():], encoding="utf-8")
    patch(work / "src/i18n/locales/en.json", "it is not an AgentScope service", "it is not an Agents service")


# Patch 10: the Hermes Agent look (Nous Research hermes-agent web dashboard,
# MIT): the LENS_0 teal canvas, cream text, emerald accent, Oswald headings,
# Mona Sans body, JetBrains Mono for tool calls and code, 0.5rem corners.
HERMES_FONTS = {"@fontsource-variable/oswald": "^5.2.8", "@fontsource-variable/mona-sans": "^5.2.8",
                "@fontsource-variable/jetbrains-mono": "^5.2.8"}

HERMES_CSS = """
/* Patch 10 (coding-cli): the Hermes Agent look. The page is always dark. */
html.dark {
	--hermes-bg: #041c1c;
	--hermes-cream: #ffe6cb;
	--hermes-accent: #34d399;
	color-scheme: dark;
	--text: color-mix(in srgb, #ffe6cb 72%, transparent);
	--text-h: #ffe6cb;
	--bg: #041c1c;
	--background: color-mix(in srgb, #ffe6cb 4%, #041c1c);
	--foreground: #ffe6cb;
	--card: color-mix(in srgb, #ffe6cb 4%, #041c1c);
	--card-foreground: #ffe6cb;
	--popover: color-mix(in srgb, #ffe6cb 7%, #041c1c);
	--popover-foreground: #ffe6cb;
	--primary: #ffe6cb;
	--primary-foreground: #041c1c;
	--secondary: color-mix(in srgb, #ffe6cb 8%, #041c1c);
	--secondary-foreground: #ffe6cb;
	--muted: color-mix(in srgb, #ffe6cb 8%, #041c1c);
	--muted-foreground: color-mix(in srgb, #ffe6cb 62%, transparent);
	--accent: color-mix(in srgb, #ffe6cb 10%, #041c1c);
	--accent-foreground: #ffe6cb;
	--accent-bg: color-mix(in srgb, #34d399 12%, transparent);
	--accent-border: color-mix(in srgb, #34d399 50%, transparent);
	--destructive: #fb2c36;
	--border: color-mix(in srgb, #ffe6cb 15%, transparent);
	--input: color-mix(in srgb, #ffe6cb 15%, transparent);
	--ring: color-mix(in srgb, #ffe6cb 45%, transparent);
	--code-bg: color-mix(in srgb, #ffe6cb 6%, #041c1c);
	--chart-1: #ffe6cb;
	--chart-2: #34d399;
	--chart-3: #ffbd38;
	--chart-4: #5eead4;
	--chart-5: #fb7185;
	--radius: 0.5rem;
	--sidebar: transparent;
	--sidebar-foreground: #ffe6cb;
	--sidebar-primary: #34d399;
	--sidebar-primary-foreground: #041c1c;
	--sidebar-accent: color-mix(in srgb, #ffe6cb 9%, transparent);
	--sidebar-accent-foreground: #ffe6cb;
	--sidebar-border: transparent;
	--sidebar-ring: color-mix(in srgb, #ffe6cb 45%, transparent);
	--text-secondary: color-mix(in srgb, #ffe6cb 82%, transparent);
	--text-tertiary: color-mix(in srgb, #ffe6cb 50%, transparent);
	--text-data: color-mix(in srgb, #ffe6cb 60%, transparent);
	--surface-muted: color-mix(in srgb, #ffe6cb 7%, #041c1c);
	--row-hover: color-mix(in srgb, #ffe6cb 4%, transparent);
	--panel-shadow: 0 0 0 1px color-mix(in srgb, #ffe6cb 10%, transparent), 0 18px 40px -30px rgba(0, 0, 0, 0.8);
	--tab-shadow: 0 0 0 1px color-mix(in srgb, #ffe6cb 14%, transparent);
}

html.dark body {
	background-image: radial-gradient(ellipse 80% 50% at 50% -10%, rgba(52, 211, 153, 0.07), transparent 70%);
}

html.dark ::selection {
	background: color-mix(in srgb, #34d399 35%, transparent);
	color: #ffe6cb;
}

html.dark h1,
html.dark h2,
html.dark .agents-display {
	font-family: var(--font-heading);
	font-weight: 500;
	letter-spacing: 0.04em;
	text-transform: uppercase;
}

html.dark * {
	scrollbar-color: color-mix(in srgb, #ffe6cb 18%, transparent) transparent;
	scrollbar-width: thin;
}

.agents-wordmark {
	font-family: var(--font-heading);
	font-size: 10px;
	line-height: 1;
	letter-spacing: 0.12em;
	text-transform: uppercase;
	color: var(--foreground);
}
"""


def patch_hermes_look(work: Path) -> None:
    """Patch 10: the Hermes Agent look (``HERMES_CSS``). The fonts are npm
    packages in the bundle, so the page loads no font from the network."""
    package = work / "package.json"
    data = json.loads(package.read_text(encoding="utf-8"))
    data.setdefault("dependencies", {}).update(HERMES_FONTS)
    package.write_text(json.dumps(data, indent="\t") + "\n", encoding="utf-8")
    patch(work / "index.html", "document.documentElement.classList.toggle('dark', darkQuery.matches);",
          "document.documentElement.classList.add('dark'); // Patch 10: always dark (Hermes).")
    css = work / "src/index.css"
    patch(css, "@import '@fontsource-variable/geist-mono';",
          "@import '@fontsource-variable/geist-mono';\n@import '@fontsource-variable/oswald';\n"
          "@import '@fontsource-variable/mona-sans';\n@import '@fontsource-variable/jetbrains-mono';")
    patch(css, "--font-heading: var(--font-sans);", "--font-heading: 'Oswald Variable', var(--font-sans);")
    patch(css, "--font-sans: 'Geist Variable', sans-serif;",
          "--font-sans: 'Mona Sans Variable', 'Geist Variable', sans-serif;")
    patch(css, "--font-mono: 'Geist Mono Variable', ui-monospace, monospace;",
          "--font-mono: 'JetBrains Mono Variable', 'Geist Mono Variable', ui-monospace, monospace;")
    text = css.read_text(encoding="utf-8")
    if "Patch 10 (coding-cli)" not in text:
        css.write_text(text + HERMES_CSS, encoding="utf-8")
    patch(work / "src/components/chat/ChatContent.tsx",
          'className="text-center text-4xl font-light tracking-[-0.035em]',
          'className="agents-display text-center text-4xl font-light tracking-[-0.035em]')
    # Tool calls read as terminal lines, as in the Hermes chat.
    patch(work / "src/components/chat/tool-renderers/_shared.tsx",
          "'group flex flex-row gap-x-2 items-center w-full',",
          "'group flex flex-row gap-x-2 items-center w-full font-mono text-[0.8125rem]',")


# Patch 10: the service pages outside the bundle (accounts.html, whatsapp.html)
# load the Hermes fonts from these stable names, relative to the page's <base>.
STABLE_FONTS = {"oswald": "oswald-latin-wght-normal-", "mona-sans": "mona-sans-latin-wght-normal-",
                "jetbrains-mono": "jetbrains-mono-latin-wght-normal-"}


def stable_fonts(out: Path) -> None:
    """Copy the Latin face of each Hermes font to ``fonts/<name>.woff2``."""
    (out / "fonts").mkdir(exist_ok=True)
    for name, prefix in STABLE_FONTS.items():
        found = sorted((out / "assets").glob(prefix + "*.woff2"))
        if not found:
            raise SystemExit(f"font not found in the build: {prefix}*.woff2")
        shutil.copy2(found[0], out / "fonts" / f"{name}.woff2")


ASK_USER_RENDERER = """import { useEffect, useState } from 'react';

import { composerApi } from '@/api/composer';

import { getResultText, parseInput, toolLabelClass } from './_shared';
import type { ToolCallWithResult, ToolRenderer } from './types';

// The hub AskUser tool (agentscope_hub/questions.py, webui/build.py patch 11).
// The question and its options are on the row itself, not in the closed body.
function askInput(pair: ToolCallWithResult) {
	const input = parseInput(pair.call.input);
	const options = Array.isArray(input.options) ? input.options.map((o) => String(o)) : [];
	return {
		question: typeof input.question === 'string' ? input.question : '',
		context: typeof input.context === 'string' ? input.context : '',
		options,
	};
}

function waiting(pair: ToolCallWithResult): boolean {
	return !pair.result || pair.result.state === 'running';
}

// The chat viewport tells which agent and session it shows (patch 11).
// A click on an option goes through the same Send now route as a typed
// answer (agentscope_hub/composer.py): the hub gives it to the open question.
let askTarget: { agentId: string; sessionId: string } | null = null;
export function setAskTarget(agentId: string | null, sessionId: string | null) {
	askTarget = agentId && sessionId ? { agentId, sessionId } : null;
}

function AskOptions({ options, open }: { options: string[]; open: boolean }) {
	const [chosen, setChosen] = useState<string | null>(null);
	const [error, setError] = useState('');
	const live = open && chosen === null;

	const pick = (option: string) => {
		if (!live || !askTarget) return;
		setChosen(option);
		setError('');
		composerApi
			.steer(askTarget.sessionId, askTarget.agentId, [{ type: 'text', text: option }] as never, 'user')
			.catch((e: Error) => {
				setChosen(null);
				setError(e.message || 'The answer did not arrive');
			});
	};

	useEffect(() => {
		if (!live) return;
		const onKey = (event: KeyboardEvent) => {
			const target = event.target as HTMLElement | null;
			if (event.ctrlKey || event.metaKey || event.altKey) return;
			if (target && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName))) return;
			const index = /^[1-9]$/.test(event.key) ? Number(event.key) - 1 : -1;
			if (index >= 0 && index < options.length) {
				event.preventDefault();
				pick(options[index]);
			}
		};
		window.addEventListener('keydown', onKey);
		return () => window.removeEventListener('keydown', onKey);
	});

	return (
		<div className="flex w-full max-w-md flex-col gap-2" data-askuser-options>
			{options.map((option, index) => (
				<button
					key={index}
					type="button"
					disabled={!live}
					onClick={() => pick(option)}
					className={
						'flex min-h-8 w-full items-center gap-2 rounded border px-3 py-1.5 text-left text-xs leading-snug transition-colors ' +
						(chosen === option
							? 'border-emerald-500 bg-emerald-600/20 text-foreground'
							: live
								? 'border-emerald-600/60 hover:bg-emerald-600/20 cursor-pointer'
								: 'border-emerald-600/30 opacity-50 cursor-not-allowed')
					}
				>
					<span className="w-4 shrink-0 text-right tabular-nums text-muted-foreground">{index + 1}.</span>
					<span className="min-w-0 break-words">{option}</span>
				</button>
			))}
			{chosen !== null && <div className="text-xs text-emerald-500">You chose: {chosen}</div>}
			{error && <div className="text-xs text-red-500">{error}</div>}
		</div>
	);
}

export const AskUserRenderer: ToolRenderer = {
	getDisplayName: () => 'Question for you',

	renderHeader: (pair) => {
		const { question, context, options } = askInput(pair);
		const open = waiting(pair);
		return (
			<div
				data-askuser={open ? 'open' : 'closed'}
				className="min-w-0 flex-1 flex flex-col gap-3 text-foreground"
			>
				<div className={toolLabelClass + ' text-xs font-medium uppercase tracking-wide text-emerald-500'}>
					{open ? 'Question for you' : 'Question'}
				</div>
				<div className="whitespace-pre-wrap break-words font-[450] leading-snug">
					{question || '(the question arrives)'}
				</div>
				{context && (
					<div className="whitespace-pre-wrap break-words text-xs leading-snug text-muted-foreground">{context}</div>
				)}
				{options.length > 0 && (
					<AskOptions options={options} open={open} />
				)}
				{open && (
					<div className="text-xs leading-relaxed text-emerald-500">
						{options.length > 0
							? 'To answer, click an option (or press its number), or type in this chat and press Enter.'
							: 'To answer, type in this chat and press Enter.'}
					</div>
				)}
			</div>
		);
	},

	renderBody: (pair) => {
		const answer = waiting(pair) ? '' : getResultText(pair.result);
		if (!answer) return null;
		return (
			<div className="flex flex-col gap-2 border rounded-sm bg-background p-2 text-xs">
				{answer && <div className="whitespace-pre-wrap break-words">{answer}</div>}
			</div>
		);
	},
};
"""


ASK_USER_GROUP = """		case 'tool_call_group': {
			// Patch 11 (coding-cli): an AskUser question is never in a closed group.
			const questions = block.calls.filter((pair) => pair.call.name === 'AskUser');
			if (questions.length > 0) {
				const others = block.calls.filter((pair) => pair.call.name !== 'AskUser');
				return (
					<div className="flex flex-col w-full gap-y-2">
						{others.length > 0 && <ASBlock block={{ ...block, calls: others }} />}
						{questions.map((pair) => (
							<div
								key={pair.call.id}
								className="w-full rounded border border-emerald-600/60 bg-muted p-3 text-sm"
							>
								{renderToolCall(pair, t)}
							</div>
						))}
					</div>
				);
			}
			const { title, insertions, deletions } = summarizeToolGroup(block.calls, t);"""


def patch_ask_user(renderers: Path) -> None:
    """Patch 11: the AskUser renderer (``ASK_USER_RENDERER``), outside the
    closed tool group (``ASK_USER_GROUP``)."""
    patch(renderers.parent / "ASMessageBubble.tsx",
          "\t\tcase 'tool_call_group': {\n\t\t\tconst { title, insertions, deletions } = "
          "summarizeToolGroup(block.calls, t);", ASK_USER_GROUP)
    (renderers / "AskUserRenderer.tsx").write_text(ASK_USER_RENDERER, encoding="utf-8")
    viewport = renderers.parents[2] / "pages/chat/ChatViewport.tsx"
    if viewport.is_file() and "setAskTarget" not in viewport.read_text(encoding="utf-8"):
        patch(viewport, "\tconst { t } = useTranslation();\n\tconst { sessions, refetch: refetchSessions }",
              "\tconst { t } = useTranslation();\n\tuseEffect(() => {\n\t\tsetAskTarget(agentId, sessionId);\n"
              "\t\treturn () => setAskTarget(null, null);\n\t}, [agentId, sessionId]);\n"
              "\tconst { sessions, refetch: refetchSessions }")
        patch(viewport, "import { useCallback, useEffect, useMemo, useRef, useState } from 'react';",
              "import { useCallback, useEffect, useMemo, useRef, useState } from 'react';\n"
              "import { setAskTarget } from '@/components/chat/tool-renderers/AskUserRenderer';")
    index = renderers / "index.tsx"
    patch(index, "import { BashRenderer } from './BashRenderer';",
          "import { AskUserRenderer } from './AskUserRenderer';\nimport { BashRenderer } from './BashRenderer';")
    patch(index, "\tTaskCreate: TaskCreateRenderer,\n};",
          "\tTaskCreate: TaskCreateRenderer,\n\tAskUser: AskUserRenderer,\n};")


MEMORY_BUTTON = """
							<SidebarMenuItem>
								<SidebarMenuButton
									tooltip={{ children: t('common.memory'), hidden: false }}
									isActive={location.pathname === '/memory'}
									onClick={() => navigate('/memory')}
									className="justify-center"
								>
									<Brain />
								</SidebarMenuButton>
							</SidebarMenuItem>"""


def patch_memory(path: Path) -> None:
    """Patch 12: the Memory button, after the Skill Hub button (the place of
    the Knowledge Bases button, which patch 13 removes). The page and its
    route are in the frontend source; only the button is a patch, so that it
    stays when the upstream sidebar changes."""
    patch(path, "\tBookText,\n", "\tBookText,\n\tBrain,\n")
    text = path.read_text(encoding="utf-8")
    if "navigate('/memory')" in text:
        return
    anchor = text.find("onClick={() => navigate('/skill')}")
    end = text.find("</SidebarMenuItem>", anchor) if anchor >= 0 else -1
    if end < 0:
        raise SystemExit(f"patch anchor not found in {path}: the Skill Hub button")
    end += len("</SidebarMenuItem>")
    path.write_text(text[:end] + MEMORY_BUTTON + text[end:], encoding="utf-8")


# Patch 13: the hub pages (Accounts, WhatsApp) are pages of this UI, and the
# pages that the owner does not use are gone. The page sources are in
# webui/pages/ next to this file.
PAGES = Path(__file__).resolve().parent / "pages"
HUB_PAGES = ("hub.ts", "AccountsPage.tsx", "WhatsAppPage.tsx")

HUB_ROUTES = """					{ path: '/memory', element: <MemoryPage /> },
					// Patch 13 (coding-cli): the hub pages inside the app layout.
					{ path: '/accounts', element: <AccountsPage /> },
					{ path: '/whatsapp', element: <WhatsAppPage /> },
					// Old links of the removed pages and of the old accounts page.
					{ path: '/claude-accounts', element: <Navigate to="/accounts" replace /> },
					{ path: '/knowledge/*', element: <Navigate to="/chat" replace /> },
					{ path: '/channel', element: <Navigate to="/chat" replace /> },"""

APP_PROVIDERS = """			<UploadProvider>
				<RouterProvider router={router} />
			</UploadProvider>
			<Toaster richColors position="top-right" />"""


def _drop(text: str, old: str) -> str:
    """Remove ``old`` once; a second run finds it gone and changes nothing."""
    return text.replace(old, "", 1)


def _drop_menu_item(text: str, marker: str) -> str:
    """Remove the ``<SidebarMenuItem>`` that holds ``marker`` and its line."""
    at = text.find(marker)
    if at < 0:
        return text
    start = text.rfind("<SidebarMenuItem", 0, at)
    end = text.find("</SidebarMenuItem>", at)
    if start < 0 or end < 0:
        raise SystemExit(f"patch 13: no sidebar item around {marker!r}")
    return text[:text.rfind("\n", 0, start)] + text[end + len("</SidebarMenuItem>"):]


def _drop_block(text: str, start: str, end: str = "\n\t};\n") -> str:
    """Remove the block from the line ``start`` to the first ``end`` after it."""
    at = text.find(start)
    if at < 0:
        return text
    stop = text.find(end, at)
    if stop < 0:
        raise SystemExit(f"patch 13: no end of the block {start!r}")
    stop += len(end)
    if text[stop:stop + 1] == "\n":
        stop += 1
    return text[:at] + text[stop:]


def patch_hub_pages(work: Path) -> None:
    """Patch 13 (owner request, 2026-12-10).

    - Remove the Channels page ("Connectors", the cable icon), the Knowledge
      Bases page and its chat panel, the "Take a tour" button with its tour
      overlay, and the language button: routes, sidebar buttons, links. Old
      links of the removed pages open the chat.
    - The Accounts page (it was "Claude accounts") and the WhatsApp page are
      pages of this UI (``webui/pages/``), inside the app layout with the
      sidebar, with the components and the palette of the other pages.
      ``/claude-accounts`` opens ``/accounts``.
    """
    target = work / "src/pages/hub"
    target.mkdir(parents=True, exist_ok=True)
    for name in HUB_PAGES:
        shutil.copy2(PAGES / name, target / name)

    app = work / "src/App.tsx"
    text = app.read_text(encoding="utf-8")
    for old in ("import { Onborda, OnbordaProvider } from 'onborda';\n",
                "import { buildChatTour } from '@/components/tour/chatTourSteps';\n",
                "import { TourCard } from '@/components/tour/TourCard';\n",
                "import { useTranslation } from '@/i18n/useI18n';\n",
                "import { ChannelPage } from '@/pages/channel';\n",
                "import { KnowledgePage } from '@/pages/knowledge';\n",
                "\t\t\t\t\t{ path: '/channel', element: <ChannelPage /> },\n",
                "\t\t\t\t\t{ path: '/knowledge', element: <KnowledgePage /> },\n",
                "\t\t\t\t\t{ path: '/knowledge/:kbId', element: <KnowledgePage /> },\n",
                "\tconst { t } = useTranslation();\n",
                "\tconst tours = useMemo(() => [buildChatTour(t)], [t]);\n"):
        text = _drop(text, old)
    text = text.replace("import { useMemo, useState } from 'react';", "import { useState } from 'react';", 1)
    if "<AccountsPage />" not in text:
        text = text.replace("import { MemoryPage } from '@/pages/memory';",
                            "import { AccountsPage } from '@/pages/hub/AccountsPage';\n"
                            "import { WhatsAppPage } from '@/pages/hub/WhatsAppPage';\n"
                            "import { MemoryPage } from '@/pages/memory';", 1)
        old = "\t\t\t\t\t{ path: '/memory', element: <MemoryPage /> },"
        if old not in text:
            raise SystemExit(f"patch anchor not found in {app}: the Memory route")
        text = text.replace(old, HUB_ROUTES, 1)
    found = re.search(r"\t\t\t<OnbordaProvider>.*?</OnbordaProvider>", text, re.S)
    if found:
        text = text[:found.start()] + APP_PROVIDERS + text[found.end():]
    for left in ("Onborda", "KnowledgePage", "ChannelPage", "buildChatTour"):
        if left in text:
            raise SystemExit(f"patch 13: {left} is still in {app}")
    app.write_text(text, encoding="utf-8")

    sidebar = work / "src/components/layout/AppSidebar.tsx"
    text = sidebar.read_text(encoding="utf-8")
    for marker in ("onClick={() => navigate('/channel')}", "onClick={() => navigate('/knowledge')}",
                   "onClick={handleStartTour}", "onClick={handleToggleLanguage}"):
        text = _drop_menu_item(text, marker)
    text = _drop_block(text, "\tconst handleStartTour = () => {")
    text = _drop_block(text, "\tconst handleToggleLanguage = () => {")
    for old in ("import { useOnborda } from 'onborda';\n",
                "import { CHAT_TOUR_NAME } from '@/components/tour/chatTourSteps';\n",
                "import i18n from '@/i18n';\n", "\tconst { startOnborda } = useOnborda();\n",
                "\tCable,\n", "\tCompass,\n", "\tLanguages,\n", "\tLibraryBig,\n"):
        text = _drop(text, old)
    for left in ("navigate('/channel')", "navigate('/knowledge')", "Onborda", "handleToggleLanguage", "i18n."):
        if left in text:
            raise SystemExit(f"patch 13: {left} is still in {sidebar}")
    sidebar.write_text(text, encoding="utf-8")

    chat = work / "src/pages/chat/index.tsx"
    text = chat.read_text(encoding="utf-8")
    text = _drop(text, "import { ChatTourController } from '@/components/tour/ChatTourController';\n")
    text = re.sub(r"\n\t*<ChatTourController\b.*?\n\t*/>", "", text, count=1, flags=re.S)
    if "ChatTourController" in text:
        raise SystemExit(f"patch 13: ChatTourController is still in {chat}")
    if not re.search(r"\bsetOpen\(", text):  # only the tour opened the sidebar
        text = text.replace("const { isMobile, setOpen, setOpenMobile } = useSidebar();",
                            "const { isMobile, setOpenMobile } = useSidebar();", 1)
    chat.write_text(text, encoding="utf-8")

    # The knowledge panel of the chat and its menu item go with the page.
    patch(work / "src/pages/chat/ChatViewport.tsx", "\tconst kbRetired = useKbRetired();",
          "\tconst kbRetired = useKbRetired() || true; // Patch 13: no knowledge bases in this UI.")
    # No language button: the UI is in English.
    patch(work / "src/i18n/index.ts", "\t\tfallbackLng: 'en',", "\t\tlng: 'en',\n\t\tfallbackLng: 'en',")


GMT3_ZONE = "America/Sao_Paulo"


# A default time zone for the browser date formatters that name no zone of their own.
GMT3_SCRIPT = (
    "<script>(function(){var Z='America/Sao_Paulo',D=Intl.DateTimeFormat;"
    "function F(l,o){return new D(l,Object.assign({timeZone:Z},o||{}));}"
    "F.prototype=D.prototype;F.supportedLocalesOf=D.supportedLocalesOf;Intl.DateTimeFormat=F;"
    "['toLocaleString','toLocaleDateString','toLocaleTimeString'].forEach(function(n){"
    "var f=Date.prototype[n];Date.prototype[n]=function(l,o){"
    "return f.call(this,l,Object.assign({timeZone:Z},o||{}));};});})();</script>")


def patch_gmt3(work: Path) -> None:
    """Show every time to the owner in GMT-3 (America/Sao_Paulo, -03:00)."""
    patch(work / "index.html", "<head>", "<head>" + GMT3_SCRIPT)
    chat = work / "src/pages/chat/index.tsx"
    text = chat.read_text(encoding="utf-8")
    if "gmt3Stamp" not in text:
        text, count = re.subn(
            r"format\(\s*new Date\(\s*view\.session\.created_at,?\s*\),\s*'(HH:mm|MMM dd)',?\s*\)",
            r"gmt3Stamp(new Date(view.session.created_at), '\1')", text)
        if count != 2:
            raise SystemExit(f"gmt3: expected 2 session stamps in {chat}, found {count}")
        helper = (
            "\nconst gmt3Stamp = (at: Date, pattern: 'HH:mm' | 'MMM dd'): string =>\n"
            "\tpattern === 'HH:mm'\n"
            f"\t\t? new Intl.DateTimeFormat('en-GB', {{ timeZone: '{GMT3_ZONE}', hour: '2-digit', minute: '2-digit', hour12: false }}).format(at)\n"
            f"\t\t: new Intl.DateTimeFormat('en-US', {{ timeZone: '{GMT3_ZONE}', month: 'short', day: '2-digit' }}).format(at);\n")
        last = list(re.finditer(r"^import .*?;\s*$", text, re.M | re.S))[-1]
        text = text[:last.end()] + "\n" + helper + text[last.end():]
        chat.write_text(text, encoding="utf-8")
    memory = work / "src/pages/memory/format.ts"
    text = memory.read_text(encoding="utf-8")
    new = (
        f"\tconst parts = new Intl.DateTimeFormat('sv-SE', {{ timeZone: '{GMT3_ZONE}', year: 'numeric', month: '2-digit', day: '2-digit', "
        "hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false }).format(date);\n"
        "\treturn `${parts} GMT-3`;\n")
    # the old body ends with ");" after the template
    end = text.index(");", text.index("getSeconds()", text.index("\tconst pad =")))
    text = text[:text.index("\tconst pad =")] + new + text[end + 2:].lstrip("\n")
    memory.write_text(text, encoding="utf-8")


def patch_cascade(path: Path) -> None:
    """Patch 6: Muse Glimmer is a provider in the cascade dialog."""
    patch(path, "\t'agy_cli_credential',\n];",
          "\t'agy_cli_credential',\n\t'muse_glimmer_credential',\n];")
    patch(path, "\tagy_cli_credential: 'Antigravity',\n};",
          "\tagy_cli_credential: 'Antigravity',\n\tmuse_glimmer_credential: 'Muse Glimmer',\n};")
    patch(path, "Empty effort uses the CLI default.", "Empty effort uses the provider default.")


# Old asset files stay this long after the build that retired them.
KEEP_ASSETS_SECONDS = 7 * 86400
RETIRED = ".retired-assets.json"  # asset name -> time that a build retired it


def carry(final: Path, out: Path) -> None:
    """Keep what the new build does not make. ``hub-status/`` is the file that
    the watchdog writes (``background.py``). An open page with the old bundle
    still loads its lazy chunks: an old asset file stays for 7 days after the
    build that retired it."""
    status = final / "hub-status"
    if status.is_dir():
        shutil.copytree(status, out / "hub-status", dirs_exist_ok=True)
    try:
        retired = json.loads((final / RETIRED).read_text())
        retired = retired if isinstance(retired, dict) else {}
    except (OSError, ValueError):
        retired = {}
    now, keep = time.time(), {}
    for asset in sorted((final / "assets").glob("*")) if (final / "assets").is_dir() else []:
        target = out / "assets" / asset.name
        if not asset.is_file() or target.exists():
            continue
        when = retired.get(asset.name, now)  # a file of the last build retires now
        if not isinstance(when, (int, float)) or now - when > KEEP_ASSETS_SECONDS:
            continue
        shutil.copy2(asset, target)
        keep[asset.name] = when
    (out / RETIRED).write_text(json.dumps(keep, indent=0, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, default=SOURCE)
    args = parser.parse_args()
    work = STATE / "webui-src"
    work.mkdir(parents=True, exist_ok=True)
    # A fresh copy of the source; node_modules stays for a fast rebuild.
    for entry in work.iterdir():
        if entry.name != "node_modules":
            shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
    shutil.copytree(args.source, work, dirs_exist_ok=True, ignore=shutil.ignore_patterns("node_modules", "dist"))
    patch(work / "vite.config.ts", "export default defineConfig({", "export default defineConfig({\n\tbase: './',")
    patch(work / "src/App.tsx", "const router = createBrowserRouter([",
          "const routerBase = (window as unknown as { __AGENTSCOPE__?: { prefix?: string } }).__AGENTSCOPE__?.prefix || undefined;\n"
          "const router = createBrowserRouter([")
    app = (work / "src/App.tsx").read_text(encoding="utf-8")
    start = app.index("const router = createBrowserRouter([")
    end = app.index("\n]);", start)
    if "basename: routerBase" not in app:
        app = app[:end] + "\n], { basename: routerBase });" + app[end + len("\n]);"):]
        (work / "src/App.tsx").write_text(app, encoding="utf-8")
    patch(work / "index.html", 'href="/agentscope.svg"', 'href="agentscope.svg"')
    patch_api_urls(work / "src/api")
    patch_sidebar(work / "src/components/layout/AppSidebar.tsx")
    patch_whatsapp(work / "src/components/layout/AppSidebar.tsx")
    patch_cascade(work / "src/components/dialog/ProviderCascadeDialog.tsx")
    patch_member_plan(work / "src/pages/chat/index.tsx", work / "src/pages/chat/ChatViewport.tsx")
    patch_agents_name(work)
    patch_hermes_look(work)
    patch_ask_user(work / "src/components/chat/tool-renderers")
    patch_memory(work / "src/components/layout/AppSidebar.tsx")
    patch_hub_pages(work)
    patch_gmt3(work)
    subprocess.run(["npm", "install", "--no-audit", "--no-fund", "--loglevel=error"], cwd=work, check=True)
    out = STATE / "webui-next"
    shutil.rmtree(out, ignore_errors=True)
    subprocess.run(["npx", "vite", "build", "--outDir", str(out), "--emptyOutDir"], cwd=work, check=True)
    final = STATE / "webui"
    old = STATE / "webui-old"
    shutil.rmtree(old, ignore_errors=True)
    stable_fonts(out)
    carry(final, out)
    if final.exists():
        final.rename(old)
    out.rename(final)
    shutil.rmtree(old, ignore_errors=True)
    print(f"web UI built into {final}")


if __name__ == "__main__":
    main()
