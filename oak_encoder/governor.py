"""Limit only the media subprocess during heat spikes, never the supervisor."""
import os
from pathlib import Path


def frequency(cpu):
    path = Path(f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/cpuinfo_max_freq")
    try:
        return int(path.read_text())
    except (OSError, ValueError):
        return 0


class Budget:
    def __init__(self, available):
        # Prefer efficiency cores when shedding load on hybrid CPUs.
        self.order = sorted(sorted(available), key=frequency)
        self.total = self.count = len(self.order)
        self.minimum = min(2, self.total)
        self.cool_since = None

    def adjust(self, temp, throttled, now):
        if throttled or temp >= 84:
            self.count = self.minimum
        elif temp >= 79:
            self.count = max(self.minimum, self.count // 2)
        elif temp < 74 and self.count < self.total:
            if self.cool_since is None:
                self.cool_since = now
            if now - self.cool_since >= 15:
                self.count = min(self.total, self.count + max(2, self.count // 3))
                self.cool_since = now
            return
        self.cool_since = None

    def apply(self, proc):
        # Affinity is per thread. Codecs can start more threads mid-stream.
        mask = set(self.order[:self.count])
        try:
            for task in Path(f"/proc/{proc.pid}/task").iterdir():
                tid = int(task.name)
                try:
                    if os.sched_getaffinity(tid) != mask:
                        os.sched_setaffinity(tid, mask)
                except ProcessLookupError:
                    pass
        except FileNotFoundError:
            pass
