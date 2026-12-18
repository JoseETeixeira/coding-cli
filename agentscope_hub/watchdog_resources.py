"""Linux process and GPU samples scoped to the AgentScope user service."""
from __future__ import annotations

import asyncio
import os
import signal
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Process:
    pid: int
    start: int
    parent: int
    ticks: int
    io: int
    session: str
    complete: bool = True

    @property
    def identity(self) -> tuple[int, int]:
        return self.pid, self.start


@dataclass
class Sample:
    processes: dict[tuple[int, int], Process] = field(default_factory=dict)
    complete: bool = True
    gpu: str = "unknown"

    def rates(self, previous: Sample, seconds: float, hz: int) -> tuple[float, int]:
        ticks = io = 0
        for key, proc in self.processes.items():
            old = previous.processes.get(key)
            if old:
                ticks += max(0, proc.ticks - old.ticks)
                io += max(0, proc.io - old.io)
            else:
                # A new child can finish substantial work between samples.
                ticks += proc.ticks
                io += proc.io
        return ticks / hz / max(seconds, .001) * 100, io


class Resources:
    def __init__(self, proc: Path = Path('/proc'), service: str = 'agentscope-hub.service') -> None:
        self.proc = proc
        self.service = service
        self.hz = os.sysconf('SC_CLK_TCK')

    def owned(self, folder: Path) -> bool:
        group = folder.joinpath('cgroup').read_text()
        return any(self.service in line.split('/') for line in group.splitlines())

    def read(self, folder: Path) -> Process | None:
        if not self.owned(folder):
            return None
        stat = folder.joinpath('stat').read_text().rsplit(')', 1)[1].split()
        if stat[0] == 'Z':
            return None
        marker = next((x.split(b'=', 1)[1] for x in folder.joinpath('environ').read_bytes().split(b'\0')
                       if x.startswith(b'AGENTSCOPE_SESSION=')), b'').decode(errors='replace')
        session = marker.split(':', 1)[0]
        complete = True
        try:
            counters = dict(line.split(':', 1) for line in folder.joinpath('io').read_text().splitlines())
            io = sum(int(counters.get(k, 0)) for k in ('rchar', 'wchar', 'read_bytes', 'write_bytes'))
        except (OSError, ValueError):
            io = 0
            complete = False
        return Process(int(folder.name), int(stat[19]), int(stat[1]),
                       sum(int(stat[i]) for i in (11, 12, 13, 14)), io, session, complete)

    def scan(self) -> dict[str, Sample]:
        found: dict[int, Process] = {}
        complete = True
        for folder in self.proc.iterdir():
            if not folder.name.isdigit():
                continue
            try:
                proc = self.read(folder)
                if proc:
                    found[proc.pid] = proc
            except (OSError, ValueError, IndexError):
                # Do not treat an unreadable owned child as an idle child.
                try:
                    if folder.exists() and self.owned(folder):
                        complete = False
                except OSError:
                    if folder.exists() and folder.stat().st_uid == os.getuid():
                        complete = False
                continue
        result: dict[str, Sample] = {}
        for proc in found.values():
            owner = proc
            visited = set()
            while not owner.session and owner.parent in found and owner.parent not in visited:
                visited.add(owner.parent)
                owner = found[owner.parent]
            if owner.session:
                sample = result.setdefault(owner.session, Sample())
                sample.processes[proc.identity] = proc
                sample.complete &= proc.complete
        for sample in result.values():
            sample.complete &= complete
        return result

    def same(self, proc: Process) -> bool:
        try:
            now = self.read(self.proc / str(proc.pid))
            return now is not None and now.identity == proc.identity and now.session == proc.session
        except (OSError, ValueError, IndexError):
            return False

    def gone(self, proc: Process) -> bool:
        try:
            stat = (self.proc / str(proc.pid) / 'stat').read_text().rsplit(')', 1)[1].split()
            return stat[0] == 'Z' or int(stat[19]) != proc.start
        except FileNotFoundError:
            return True
        except (OSError, ValueError, IndexError):
            # Unknown is not proof of exit.
            return False

    def signal(self, proc: Process, sig: signal.Signals) -> bool:
        # A pidfd binds the signal to the kernel process, including across PID reuse.
        try:
            fd = os.pidfd_open(proc.pid)
        except ProcessLookupError:
            return False
        try:
            if not self.same(proc):
                return False
            signal.pidfd_send_signal(fd, sig)
            return True
        except ProcessLookupError:
            return False
        finally:
            os.close(fd)


def parse_gpu(text: str) -> dict[int, str]:
    states: dict[int, str] = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0].startswith('#'):
            continue
        if len(parts) < 6 or not parts[0].isdigit():
            raise ValueError('Unrecognized GPU sample')
        if parts[1] == '-':
            continue
        pid = int(parts[1])
        # SM, memory traffic and video engines. VRAM allocation is not utilization.
        values = parts[3:9]
        numeric = [int(v) for v in values if v != '-']
        state = 'busy' if any(numeric) else 'idle' if numeric else 'unknown'
        prior = states.get(pid, 'idle')
        states[pid] = 'busy' if 'busy' in (state, prior) else 'unknown' if 'unknown' in (state, prior) else 'idle'
    if not any(line.startswith('# gpu') for line in text.splitlines()):
        raise ValueError('GPU sample has no header')
    return states


async def gpu_usage() -> dict[int, str] | None:
    if not list(Path('/dev').glob('nvidia[0-9]*')) and not list(Path('/sys/class/drm').glob('card*/device')):
        return {}
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec('nvidia-smi', 'pmon', '-c', '1', '-s', 'um',
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), 8)
        return parse_gpu(out.decode()) if proc.returncode == 0 else None
    except (OSError, ValueError, asyncio.TimeoutError):
        return None
    finally:
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()


def apply_gpu(samples: dict[str, Sample], gpu: dict[int, str] | None) -> None:
    for sample in samples.values():
        values = [gpu.get(proc.pid, 'idle') for proc in sample.processes.values()] if gpu is not None else ['unknown']
        sample.gpu = 'busy' if 'busy' in values else 'unknown' if 'unknown' in values else 'idle'
