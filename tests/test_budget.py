import os
import subprocess
import unittest
from unittest.mock import patch

from oak_encoder import engine, governor


class BudgetTests(unittest.TestCase):
    def test_hybrid(self):
        with patch.object(governor, "group", lambda n: n // 2), patch.object(
                governor, "frequency", lambda n: 5 if n < 2 else 4):
            self.assertEqual(governor.spread(range(6)), [2,4,3,5,0,1])

    def test_cool_and_hot(self):
        budget = governor.Budget(range(28))
        budget.adjust(60, False, 0)
        self.assertEqual(budget.count, 28)
        budget.adjust(80, False, 1)
        self.assertEqual(budget.count, 14)
        budget.adjust(75, True, 2)
        self.assertEqual(budget.count, 2)
        budget.adjust(60, False, 3)
        budget.adjust(75, False, 6)
        self.assertEqual(budget.count, 2)
        for t in range(7, 60, 4):
            budget.adjust(60, False, t)
        self.assertEqual(budget.count, 28)

    def test_child_affinity(self):
        mask = os.sched_getaffinity(0)
        budget = governor.Budget(mask)
        with subprocess.Popen(['sleep','10']) as child:
            try:
                budget.adjust(84, False, 1)
                budget.apply(child)
                self.assertEqual(len(os.sched_getaffinity(child.pid)), min(2,len(mask)))
                self.assertEqual(os.sched_getaffinity(0), mask)
                budget.count = budget.total
                budget.apply(child)
                self.assertEqual(os.sched_getaffinity(child.pid), mask)
            finally:
                child.kill()

    def test_progress_without_muxer_time(self):
        def fake(args, check, on_line, **kwargs):
            for line in ('frame=240', 'out_time_us=N/A', 'progress=end'):
                on_line(line)
            return b'', ''
        events = []
        with patch.object(engine, '_run', fake):
            engine._media_pass([], None, events.append, 100, 'encode', 0, frame_rate=24)
        self.assertEqual(events[0]['percent'], 10)
