"""Background work of each AgentScope session, for the marker on the session list.

The watchdog calls ``write()`` after each sample. The file goes into the web UI
output (``webui/hub-status/background.json``), so the running hub serves it with
its static catch-all and the page polls it. No hub restart is necessary.

A task is one of these:

- ``bash``: a Claude Code ``run_in_background`` Bash task. Claude Code sends its
  output to ``/tmp/claude-<uid>/<project>/<native id>/tasks/<task id>.output``;
  the topmost process with that file on fd 1 is the task. It stays a task after
  its CLI process stopped.
- ``process``: a detached process of the session. It carries the session marker
  ``AGENTSCOPE_SESSION`` and its parent does not (``setsid``, ``nohup`` or a
  parent that stopped). The CLI process itself (its parent is the hub) and the
  MCP servers are not tasks. The children of a CLI are not tasks, because a
  foreground tool command has the same shape.
- ``agent`` and ``monitor``: a background Agent subagent or a Monitor task of a
  Claude Code process. They run inside that process, so the native transcript
  gives them: the launch result (``isAsync`` + ``agentId``, or ``taskId`` +
  ``timeoutMs``) without a later ``<task-notification>`` with a ``<status>``.
  They count only while the Claude process that launched them runs.
- An OpenMU engine run lease (``~/.cache/openmu-engine-runs/leases``) of a
  live process inside a task gives the ``detail`` of that task (kind, queue state, purpose).
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

STATE = Path.home() / '.local/share/agentscope'
LEASES = Path.home() / '.cache/openmu-engine-runs/leases'
TASK_OUTPUT = re.compile(r'/claude-\d+/[^/]+/(?P<native>[0-9a-f-]{36})/tasks/(?P<task>[\w-]+)\.output(?: \(deleted\))?$')
# Permanent children of a CLI. They never count, also when they outlive it.
PERMANENT = re.compile(r'(?:^|[/\s])(?:bridge\.py|mcp_server\.py|run_gpt_image_2_server\.py|[\w.-]*mcp[\w.-]*)(?:\s|$)')
MIN_AGE = 2  # seconds: skip a process in the middle of a double fork
LABEL = 80


@dataclass
class Proc:
    pid: int
    ppid: int
    start: int
    marker: str = ''
    argv: list[str] = field(default_factory=list)
    task: tuple[str, str] | None = None
    config: str = ''

    @property
    def session(self) -> str:
        return self.marker.split(':', 1)[0]


def read_procs(root: Path = Path('/proc')) -> dict[int, Proc]:
    uid = os.getuid()
    found: dict[int, Proc] = {}
    for folder in root.iterdir():
        if not folder.name.isdigit():
            continue
        try:
            if folder.stat().st_uid != uid:
                continue
            stat = folder.joinpath('stat').read_text().rsplit(')', 1)[1].split()
            if stat[0] in 'ZX':
                continue
            proc = Proc(int(folder.name), int(stat[1]), int(stat[19]))
            for item in folder.joinpath('environ').read_bytes().split(b'\0'):
                if item.startswith(b'AGENTSCOPE_SESSION='):
                    proc.marker = item.split(b'=', 1)[1].decode(errors='replace')
                elif item.startswith(b'CLAUDE_CONFIG_DIR='):
                    proc.config = item.split(b'=', 1)[1].decode(errors='replace')
            proc.argv = [a.decode(errors='replace') for a in folder.joinpath('cmdline').read_bytes().split(b'\0') if a]
            if proc.marker:
                try:
                    match = TASK_OUTPUT.search(os.readlink(folder / 'fd/1'))
                    proc.task = (match['native'], match['task']) if match else None
                except OSError:
                    pass
            found[proc.pid] = proc
        except (OSError, ValueError, IndexError):
            continue
    return found


def is_hub(proc: Proc | None) -> bool:
    return proc is not None and any('agentscope_hub.service' in a for a in proc.argv)


def _argv_text(argv: list[str]) -> str:
    return ' '.join(argv)


WRAPPERS = {'timeout', 'nohup', 'setsid', 'env', 'nice', 'ionice', 'stdbuf', 'exec'}


def _short(argv: list[str]) -> str:
    """``python3 run_chain.py``: the program and its first non-option argument.
    Wrappers (``timeout 600``, ``nohup``) are skipped, and ``sh -c CMD`` gives CMD."""
    argv = list(argv)
    while argv and os.path.basename(argv[0]) in WRAPPERS:
        argv.pop(0)
        while argv and (argv[0].startswith('-') or re.fullmatch(r'[\d.]+[smhd]?|[A-Z]+\d*|\w+=.*', argv[0])):
            argv.pop(0)
    if not argv:
        return '?'
    if len(argv) > 2 and os.path.basename(argv[0]) in ('sh', 'bash', 'dash', 'zsh') and argv[1] == '-c':
        return re.sub(r'\s+', ' ', argv[2]).strip()[:LABEL]
    words = [os.path.basename(argv[0])]
    for arg in argv[1:]:
        if not arg.startswith('-'):
            words.append(os.path.basename(arg) if '/' in arg and ' ' not in arg else arg)
            break
    return ' '.join(words)[:LABEL]


def _eval_text(argv: list[str]) -> str:
    """The user command of a Claude Code Bash shell (its ``eval '...'`` part)."""
    text = _argv_text(argv)
    match = re.search(r"eval '(.*)'(?:\s*<\s*/dev/null)?\s*&&\s*pwd -P", text, re.S)
    command = match.group(1).replace("'\"'\"'", "'") if match else text
    return re.sub(r'\s+', ' ', command).strip()[:LABEL]


@dataclass
class Transcript:
    offset: int = 0
    inode: int = 0
    tools: dict[str, tuple[str, str]] = field(default_factory=dict)  # tool_use id -> (name, description)
    labels: dict[str, str] = field(default_factory=dict)  # task id -> description
    pending: dict[str, dict] = field(default_factory=dict)  # in-process tasks


def _epoch(stamp: str | None) -> float:
    try:
        return datetime.fromisoformat(str(stamp).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return 0.0


NOTICE = re.compile(r'<task-notification>(.*?)</task-notification>', re.S)


def parse_line(state: Transcript, line: str) -> None:
    if '<task-notification>' in line:
        text = line.replace('\\n', '\n')
        for body in NOTICE.findall(text):
            if '<status>' in body:
                for task in re.findall(r'<task-id>([\w-]+)</task-id>', body):
                    state.pending.pop(task, None)
    if '"tool_use"' not in line and '"toolUseResult"' not in line:
        return
    try:
        entry = json.loads(line)
    except ValueError:
        return
    if not isinstance(entry, dict):
        return
    message = entry.get('message')
    content = message.get('content') if isinstance(message, dict) else None
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if block.get('type') == 'tool_use' and block.get('name') in ('Agent', 'Task', 'Monitor', 'Bash'):
            data = block.get('input') or {}
            state.tools[str(block.get('id'))] = (block['name'], str(data.get('description') or '')[:LABEL])
        elif block.get('type') == 'tool_result':
            name, label = state.tools.pop(str(block.get('tool_use_id')), ('', ''))
            result = entry.get('toolUseResult')
            if not name or not isinstance(result, dict):
                continue
            started = _epoch(entry.get('timestamp')) or time.time()
            if name == 'Bash' and result.get('backgroundTaskId'):
                state.labels[str(result['backgroundTaskId'])] = label
            elif name in ('Agent', 'Task') and result.get('isAsync') and result.get('agentId'):
                state.pending[str(result['agentId'])] = {'kind': 'agent', 'label': label or 'Agent', 'started': started}
            elif name == 'Monitor' and result.get('taskId'):
                timeout = result.get('timeoutMs')
                expires = None if result.get('persistent') or not isinstance(timeout, (int, float)) \
                    else started + timeout / 1000 + 60
                state.pending[str(result['taskId'])] = {'kind': 'monitor', 'label': label or 'Monitor',
                                                        'started': started, 'expires': expires}


class Scanner:
    """Keeps the transcript offsets between samples. One instance per watchdog."""

    def __init__(self, state: Path = STATE, proc: Path = Path('/proc'), leases: Path = LEASES,
                 claude_home: Path = Path.home() / '.claude'):
        self.state, self.proc, self.leases, self.claude_home = state, proc, leases, claude_home
        self.transcripts: dict[Path, Transcript] = {}
        self.hz = os.sysconf('SC_CLK_TCK')
        self.boot = self._boot()

    def _boot(self) -> float:
        try:
            for line in (self.proc / 'stat').read_text().splitlines():
                if line.startswith('btime '):
                    return float(line.split()[1])
        except (OSError, ValueError):
            pass
        return 0.0

    def started(self, proc: Proc) -> float:
        return self.boot + proc.start / self.hz

    def native_id(self, cli: Proc) -> str:
        for flag in ('--resume', '--session-id'):
            if flag in cli.argv[:-1]:
                return cli.argv[cli.argv.index(flag) + 1]
        digest = hashlib.sha256(cli.marker.encode()).hexdigest()[:16]
        try:
            return str(json.loads((self.state / 'cli-sessions' / f'claude-{digest}.json').read_text()).get('native_id') or '')
        except (OSError, ValueError, AttributeError):
            return ''

    def transcript(self, native: str, config: str = '') -> Transcript | None:
        home = Path(config) if config else self.claude_home
        paths = glob.glob(str(home / 'projects' / '*' / f'{glob.escape(native)}.jsonl'))
        if not native or not paths:
            return None
        path = Path(paths[0])
        state = self.transcripts.setdefault(path, Transcript())
        try:
            info = path.stat()
            if info.st_ino != state.inode or info.st_size < state.offset:
                state = self.transcripts[path] = Transcript(inode=info.st_ino)
            with path.open('rb') as stream:
                stream.seek(state.offset)
                data = stream.read()
            end = data.rfind(b'\n') + 1
            for line in data[:end].decode(errors='replace').splitlines():
                parse_line(state, line)
            state.offset += end
        except OSError:
            return None
        return state

    def scan(self, now: float | None = None) -> dict[str, list[dict]]:
        now = time.time() if now is None else now
        procs = read_procs(self.proc)
        tasks: dict[int, dict] = {}  # pid of the task root -> task
        clis: dict[str, Proc] = {}  # native Claude id -> live Claude CLI process
        for proc in procs.values():
            if not proc.marker:
                continue
            parent = procs.get(proc.ppid)
            same = parent is not None and parent.marker == proc.marker
            if proc.task and not (same and parent.task == proc.task):
                # Claude Code sends foreground output to a task file too. A
                # shell under its live CLI counts only when the transcript says
                # that it went to the background; a shell that lost its CLI counts.
                tasks[proc.pid] = {'pid': proc.pid, 'session': proc.session, 'kind': 'bash',
                                   'native': proc.task[0], 'id': proc.task[1], 'label': _eval_text(proc.argv),
                                   'started': self.started(proc), 'orphan': not same}
            elif same:
                continue
            elif is_hub(parent):
                if proc.argv and os.path.basename(proc.argv[0]) == 'claude':
                    native = self.native_id(proc)
                    if native:
                        clis[native] = proc
            elif not PERMANENT.search(_argv_text(proc.argv)) and now - self.started(proc) >= MIN_AGE:
                tasks[proc.pid] = {'pid': proc.pid, 'session': proc.session, 'kind': 'process',
                                   'id': str(proc.pid), 'label': _short(proc.argv), 'started': self.started(proc)}
        result: dict[str, list[dict]] = {}
        natives = {t['native'] for t in tasks.values() if t['kind'] == 'bash'} | set(clis)
        for native in natives:
            cli = clis.get(native)
            config = cli.config if cli else next((procs[t['pid']].config for t in tasks.values()
                                                   if t.get('native') == native), '')
            record = self.transcript(native, config)
            if record is None:
                continue
            for task in tasks.values():
                if task.get('native') == native and task['id'] in record.labels:
                    task['known'] = True
                    task['label'] = record.labels[task['id']] or task['label']
            if cli is None:
                continue
            launched = self.started(cli) - 5
            for task_id, item in record.pending.items():
                if item['started'] < launched or (item.get('expires') and now > item['expires']):
                    continue
                result.setdefault(cli.session, []).append(
                    {'kind': item['kind'], 'id': task_id, 'label': item['label'], 'started': item['started']})
        for pid in [pid for pid, t in tasks.items() if t['kind'] == 'bash' and not t['orphan'] and not t.get('known')]:
            del tasks[pid]
        for task in tasks.values():
            result.setdefault(task['session'], []).append(
                {k: task[k] for k in ('kind', 'id', 'label', 'started')})
        self.engine(result, procs, tasks)
        for items in result.values():
            items.sort(key=lambda t: t['started'])
        return result

    def engine(self, result: dict[str, list[dict]], procs: dict[int, Proc], tasks: dict[int, dict]) -> None:
        """An engine run lease names the purpose and the queue state of a task."""
        try:
            files = sorted(self.leases.glob('*.json'))
        except OSError:
            return
        for path in files:
            try:
                lease = json.loads(path.read_text())
                pid, start = int(lease['pid']), int(lease['start'])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            proc = procs.get(pid)
            if proc is None or proc.start != start or not proc.marker:
                continue
            owner, seen = proc, set()
            while owner.pid not in tasks and owner.ppid in procs and owner.pid not in seen:
                seen.add(owner.pid)
                owner = procs[owner.ppid]
            task = tasks.get(owner.pid)
            if task is None:  # a foreground run of a turn, or a permanent child
                continue
            text = f"engine {lease.get('kind', 'run')} {lease.get('state', '')}: {lease.get('purpose') or ''}"
            for item in result.get(task['session'], []):
                if item['kind'] == task['kind'] and item['id'] == task['id']:
                    item['detail'] = text.strip()[:LABEL]
                    break


def document(sessions: dict[str, list[dict]], now: float | None = None) -> dict:
    now = time.time() if now is None else now
    return {'version': 1, 'time': now,
            'sessions': {sid: {'count': len(items), 'tasks': items} for sid, items in sessions.items() if sid}}


def write(scanner: Scanner, webui: Path | None = None) -> bool:
    """Write the file atomically. False when the web UI output is missing."""
    webui = webui or scanner.state / 'webui'
    if not (webui / 'index.html').is_file():
        return False
    folder = webui / 'hub-status'
    try:
        folder.mkdir(exist_ok=True)
    except FileNotFoundError:
        return False
    data = json.dumps(document(scanner.scan()), separators=(',', ':'))
    temp = folder / 'background.json.tmp'
    temp.write_text(data)
    os.replace(temp, folder / 'background.json')
    return True
