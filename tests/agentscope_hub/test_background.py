"""Background task detection for the session list marker (background.py)."""
import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from agentscope_hub import background
from agentscope_hub.background import Scanner, document, parse_line, Transcript

NATIVE = '7a7318ef-0082-465d-9020-1af3f1a7ebcb'
HZ = os.sysconf('SC_CLK_TCK')


class FakeProc:
    """A /proc tree in a temporary folder. Start times are seconds after boot."""

    def __init__(self, root: Path, boot: float):
        self.root, self.boot = root, boot
        root.mkdir(parents=True, exist_ok=True)
        (root / 'stat').write_text(f'cpu 0 0 0\nbtime {int(boot)}\n')

    def add(self, pid, ppid, argv, marker='', started=0.0, output=None, state='S'):
        folder = self.root / str(pid)
        (folder / 'fd').mkdir(parents=True)
        fields = [state, str(ppid)] + ['0'] * 17 + [str(int(started * HZ))] + ['0'] * 5
        (folder / 'stat').write_text(f'{pid} (x) ' + ' '.join(fields))
        env = [b'HOME=/home/x'] + ([f'AGENTSCOPE_SESSION={marker}'.encode()] if marker else [])
        (folder / 'environ').write_bytes(b'\0'.join(env) + b'\0')
        (folder / 'cmdline').write_bytes(b'\0'.join(a.encode() for a in argv) + b'\0')
        os.symlink(output or '/dev/null', folder / 'fd' / '1')

    def remove(self, pid):
        folder = self.root / str(pid)
        for path in sorted(folder.rglob('*'), reverse=True):
            path.unlink() if path.is_file() or path.is_symlink() else path.rmdir()
        folder.rmdir()


def task_file(task):
    return f'/tmp/claude-1000/-home-x/{NATIVE}/tasks/{task}.output'


def shell(command):
    return ['/usr/bin/bash', '-c', f"source snap.sh && eval '{command}' < /dev/null && pwd -P >| /tmp/cwd"]


def tool_use(uid, name, description, **extra):
    return json.dumps({'type': 'assistant', 'message': {'content': [
        {'type': 'tool_use', 'id': uid, 'name': name, 'input': {'description': description, **extra}}]}})


def tool_result(uid, result, stamp):
    return json.dumps({'type': 'user', 'timestamp': stamp, 'toolUseResult': result,
                       'message': {'content': [{'type': 'tool_result', 'tool_use_id': uid, 'content': 'x'}]}})


def notice(task, status='completed'):
    status_tag = f'<status>{status}</status>\n' if status else ''
    return json.dumps({'type': 'queue-operation', 'operation': 'enqueue',
                       'content': f'<task-notification>\n<task-id>{task}</task-id>\n{status_tag}'
                                  f'<summary>x</summary>\n</task-notification>'})


def iso(epoch):
    return time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(epoch))


class BackgroundTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.now = time.time()
        self.boot = self.now - 10000
        self.proc = FakeProc(self.base / 'proc', self.boot)
        self.state = self.base / 'state'
        self.home = self.base / 'claude'
        self.leases = self.base / 'leases'
        self.leases.mkdir()
        self.transcript = self.home / 'projects' / '-home-x' / f'{NATIVE}.jsonl'
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_text('')
        # The hub, its Claude CLI and the permanent MCP children of the CLI.
        self.marker = 'sess1:render'
        self.proc.add(100, 1, ['/venv/bin/python', '-m', 'agentscope_hub.service', '--port', '8765'])
        self.proc.add(200, 100, ['claude', '-p', '--resume', NATIVE], self.marker, started=5000)
        self.proc.add(201, 200, ['/venv/bin/python', '/hub/bridge.py', '--socket', 's'], self.marker, started=5000)
        self.proc.add(202, 200, ['node', '/bin/rea', 'mcp'], self.marker, started=5000)
        self.proc.add(203, 200, ['/v/bin/python', '-m', 'autopilot', 'mcp'], self.marker, started=5000)
        self.scanner = Scanner(self.state, self.base / 'proc', self.leases, self.home)

    def tearDown(self):
        self.temp.cleanup()

    def append(self, *lines):
        with self.transcript.open('a') as stream:
            for line in lines:
                stream.write(line + '\n')

    def scan(self):
        return self.scanner.scan(self.now)

    def test_permanent_children_and_cli_do_not_count(self):
        self.assertEqual(self.scan(), {})

    def test_foreground_bash_does_not_count_but_background_bash_does(self):
        self.proc.add(300, 200, shell('make test'), self.marker, started=9990, output=task_file('bfore'))
        self.assertEqual(self.scan(), {})
        self.proc.add(301, 200, shell('sleep 600'), self.marker, started=9900, output=task_file('bback'))
        self.proc.add(302, 301, ['sleep', '600'], self.marker, started=9900, output=task_file('bback'))
        self.append(tool_use('u1', 'Bash', 'Wait for the run', run_in_background=True),
                    tool_result('u1', {'backgroundTaskId': 'bback'}, iso(self.now - 100)))
        tasks = self.scan()['sess1']
        self.assertEqual([(t['kind'], t['id'], t['label']) for t in tasks], [('bash', 'bback', 'Wait for the run')])
        self.assertAlmostEqual(tasks[0]['started'], self.boot + 9900, delta=1)

    def test_finished_task_disappears(self):
        self.proc.add(301, 200, shell('sleep 600'), self.marker, started=9900, output=task_file('bback'))
        self.append(tool_use('u1', 'Bash', 'Wait', run_in_background=True),
                    tool_result('u1', {'backgroundTaskId': 'bback'}, iso(self.now - 100)))
        self.assertEqual(len(self.scan()['sess1']), 1)
        self.proc.remove(301)
        self.assertEqual(self.scan(), {})

    def test_shell_that_lost_its_cli_counts(self):
        self.proc.remove(200)
        self.proc.add(400, 944, shell('python3 run.py'), self.marker, started=9000, output=task_file('borph'))
        tasks = self.scan()['sess1']
        self.assertEqual([(t['kind'], t['id'], t['label']) for t in tasks], [('bash', 'borph', 'python3 run.py')])

    def test_detached_process_counts_and_permanent_orphan_does_not(self):
        self.proc.add(500, 944, ['/bin/sh', '/x/chain.sh'], self.marker, started=9000)
        self.proc.add(501, 500, ['sleep', '20'], self.marker, started=9999)
        self.proc.add(502, 944, ['timeout', '-s', 'INT', '600', 'python3', '/x/low_ab.py', 'seed'],
                      self.marker, started=9000)
        self.proc.add(503, 944, ['node', '/bin/rea', 'mcp'], self.marker, started=9000)
        self.proc.add(504, 944, ['/bin/sh', '/x/young.sh'], self.marker, started=9999.5)
        self.proc.add(505, 944, ['/bin/sh', '/x/zombie.sh'], self.marker, started=9000, state='Z')
        self.proc.add(506, 944, ['/bin/sh', '/x/owner.sh'], '', started=9000)
        labels = sorted(t['label'] for t in self.scan()['sess1'])
        self.assertEqual(labels, ['python3 low_ab.py', 'sh chain.sh'])

    def test_codex_child_commands_do_not_count(self):
        marker = 'sess2:worker'
        self.proc.add(600, 100, ['codex', 'exec', '--json'], marker, started=9000)
        self.proc.add(601, 600, ['bash', '-lc', 'cargo test'], marker, started=9990)
        self.assertNotIn('sess2', self.scan())

    def test_agent_and_monitor_in_process_tasks(self):
        started = self.boot + 5000
        self.append(tool_use('a1', 'Agent', 'Survey methods', run_in_background=True),
                    tool_result('a1', {'isAsync': True, 'agentId': 'agent1'}, iso(started + 60)),
                    tool_use('m1', 'Monitor', 'Watch the log', timeout_ms=1800000),
                    tool_result('m1', {'taskId': 'mon1', 'timeoutMs': 1800000, 'persistent': False},
                                iso(self.now - 60)),
                    notice('mon1', status=''))  # a Monitor event is not its end
        kinds = sorted((t['kind'], t['label']) for t in self.scan()['sess1'])
        self.assertEqual(kinds, [('agent', 'Survey methods'), ('monitor', 'Watch the log')])
        self.append(notice('agent1'), notice('mon1', 'killed'))
        self.assertEqual(self.scan(), {})

    def test_monitor_expires_and_old_cli_tasks_do_not_count(self):
        self.append(tool_use('m1', 'Monitor', 'Old watch', timeout_ms=60000),
                    tool_result('m1', {'taskId': 'mon1', 'timeoutMs': 60000}, iso(self.now - 600)),
                    tool_use('a1', 'Agent', 'Before restart', run_in_background=True),
                    tool_result('a1', {'isAsync': True, 'agentId': 'agent1'}, iso(self.boot + 4000)))
        self.assertEqual(self.scan(), {})

    def test_in_process_tasks_need_the_live_cli(self):
        self.append(tool_use('a1', 'Agent', 'Survey', run_in_background=True),
                    tool_result('a1', {'isAsync': True, 'agentId': 'agent1'}, iso(self.boot + 6000)))
        self.assertEqual(len(self.scan()['sess1']), 1)
        self.proc.remove(200)
        self.assertEqual(self.scan(), {})

    def test_native_id_from_the_session_map(self):
        self.proc.remove(200)
        marker = 'sess1:render'
        self.proc.add(200, 100, ['claude', '-p'], marker, started=5000)
        digest = hashlib.sha256(marker.encode()).hexdigest()[:16]
        (self.state / 'cli-sessions').mkdir(parents=True)
        (self.state / 'cli-sessions' / f'claude-{digest}.json').write_text(json.dumps({'native_id': NATIVE}))
        self.append(tool_use('a1', 'Agent', 'Survey', run_in_background=True),
                    tool_result('a1', {'isAsync': True, 'agentId': 'agent1'}, iso(self.boot + 6000)))
        self.assertEqual([t['kind'] for t in self.scan()['sess1']], ['agent'])

    def test_transcript_is_read_incrementally(self):
        self.append(tool_use('a1', 'Agent', 'One', run_in_background=True))
        self.scan()
        offset = self.scanner.transcripts[self.transcript].offset
        self.assertGreater(offset, 0)
        self.append(tool_result('a1', {'isAsync': True, 'agentId': 'agent1'}, iso(self.boot + 6000)))
        self.assertEqual([t['label'] for t in self.scan()['sess1']], ['One'])

    def test_engine_lease_gives_the_detail(self):
        self.proc.add(500, 944, ['/bin/sh', '/x/chain.sh'], self.marker, started=9000)
        self.proc.add(510, 500, ['python3', 'tools/engine_runs.py', 'run'], self.marker, started=9100)
        (self.leases / '510-x.json').write_text(json.dumps(
            {'pid': 510, 'start': int(9100 * HZ), 'kind': 'gate', 'state': 'waiting', 'purpose': 'High seed'}))
        (self.leases / 'bad.json').write_text('{')
        (self.leases / '999-y.json').write_text(json.dumps({'pid': 999, 'start': 1, 'kind': 'gate'}))
        tasks = self.scan()['sess1']
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]['detail'], 'engine gate waiting: High seed')

    def test_parse_line_ignores_bad_lines(self):
        state = Transcript()
        for line in ('', '{', '"tool_use"', json.dumps({'message': 'x', 'tool_use': 1})):
            parse_line(state, line)
        self.assertEqual(state.pending, {})

    def test_write_is_atomic_and_fails_soft(self):
        webui = self.base / 'webui'
        self.assertFalse(background.write(self.scanner, webui))
        self.assertFalse(webui.exists())
        webui.mkdir()
        (webui / 'index.html').write_text('<html>')
        self.proc.add(500, 944, ['/bin/sh', '/x/chain.sh'], self.marker, started=9000)
        self.assertTrue(background.write(self.scanner, webui))
        data = json.loads((webui / 'hub-status' / 'background.json').read_text())
        self.assertEqual(data['version'], 1)
        self.assertEqual(data['sessions']['sess1']['count'], 1)
        self.assertEqual(list((webui / 'hub-status').iterdir()), [webui / 'hub-status' / 'background.json'])

    def test_document_drops_empty_session_ids(self):
        self.assertEqual(document({'': [{}], 's': []}, 5)['sessions'], {'s': {'count': 0, 'tasks': []}})


class BuildCarryTests(unittest.TestCase):
    def build(self, root, number, names):
        """One build: ``next`` gets the new files, then carry and swap like build.main."""
        from agentscope_hub.webui.build import carry
        final, out = root / 'webui', root / 'next'
        (out / 'assets').mkdir(parents=True)
        for name in names:
            (out / 'assets' / name).write_text(f'{name} {number}')
        if final.exists():
            carry(final, out)
            for path in sorted(final.rglob('*'), reverse=True):
                path.unlink() if path.is_file() else path.rmdir()
            final.rmdir()
        out.rename(final)
        return sorted(p.name for p in (final / 'assets').iterdir())

    def test_carry_keeps_status_and_retired_assets_for_seven_days(self):
        from agentscope_hub.webui import build
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.build(root, 1, ['index-1.js', 'shared.js'])
            (root / 'webui' / 'hub-status').mkdir()
            (root / 'webui' / 'hub-status' / 'background.json').write_text('{}')
            self.assertEqual(self.build(root, 2, ['index-2.js', 'shared.js']), ['index-1.js', 'index-2.js', 'shared.js'])
            self.assertEqual(self.build(root, 3, ['index-3.js', 'shared.js']),
                             ['index-1.js', 'index-2.js', 'index-3.js', 'shared.js'])
            self.assertEqual((root / 'webui' / 'hub-status' / 'background.json').read_text(), '{}')
            # A file retired more than 7 days ago goes at the next build.
            manifest = root / 'webui' / build.RETIRED
            data = json.loads(manifest.read_text())
            data['index-1.js'] -= build.KEEP_ASSETS_SECONDS + 1
            manifest.write_text(json.dumps(data))
            self.assertEqual(self.build(root, 4, ['index-4.js', 'shared.js']),
                             ['index-2.js', 'index-3.js', 'index-4.js', 'shared.js'])


if __name__ == '__main__':
    unittest.main()
