import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import json
import os

from oak_encoder import worker, storage, engine


class Jobs(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name).resolve()
        for name,value in dict(STATE=self.base,STATUS=self.base,SUBS=self.base/'empty',ROOTS=[self.base]).items():
            p=patch.object(worker,name,value)
            p.start()
            self.addCleanup(p.stop)
        self.p=self.base/'Example WEBDL-2160p.mkv'
        self.p.write_bytes(b'original')
        src=[dict(path=str(self.p),downscale=True,seconds=150,size=8,inode=self.p.stat().st_ino)]
        self.queue=self.base/'manifest.json'
        self.queue.write_text(json.dumps(src))
        self.db=worker.database(self.base/'db')
        self.addCleanup(self.db.close)
        worker.seed(self.db,self.queue)
        self.w=worker.Worker(self.db)

    @patch.dict(os.environ, THERMAL_CONTROL="off")
    @patch.object(os, 'sched_getaffinity', return_value=set(range(20)))
    @patch.object(os, 'cpu_count', return_value=28)
    @patch.object(worker,'headroom',return_value=10**12)
    def test_fixed_cpus(self,*_):
        w=worker.Worker(self.db)
        def encode(p,tmp,**kw):
            self.assertEqual(kw['config']['threads'],20)
            with patch.object(worker,'sensors',side_effect=[(95,66,1),(99,68,2),OSError()]), \
                 patch.object(worker.time,'sleep',side_effect=AssertionError("thermal pause")), \
                 patch.object(w.budget,'apply',side_effect=AssertionError("dynamic affinity")):
                for _ in range(3):
                    w.sensor_time=0
                    w.checkpoint(proc=unittest.mock.Mock())
                    w.emit('running')
                    s=json.loads((self.base/'status.json').read_text())
                    self.assertEqual((s['cpus'],s['available'],s['thermal_control']),(20,28,False))
            tmp.write_bytes(b'ok')
            return {'saved_bytes':6}
        with patch.object(engine,'encode',encode):
            w.loop()
        self.assertEqual(worker.summary(self.db)['counts'],{'done':1})

    @patch.dict(os.environ, THERMAL_CONTROL="off")
    def test_manual_pause_preserved(self):
        (self.base/'pause').touch()
        w=worker.Worker(self.db)
        with patch.object(worker.time,'sleep',side_effect=worker.Stop), self.assertRaises(worker.Stop):
            w.checkpoint()
        self.assertEqual(json.loads((self.base/'status.json').read_text())['reason'],'Paused by administrator')

    def test_eta(self):
        stats=dict(seconds=[200,100],rates=[1,None],counts={'running':1})
        d=worker.estimates(stats,dict(duration=100,phase='encode',percent=50),90,1)
        self.assertTrue(d['provisional'])
        self.assertEqual(d['current_eta'],110)
        self.assertEqual(d['queue_eta'],510)

    def test_interrupt(self):
        tmp=self.base/'.oak-stale.part'
        tmp.write_bytes(b'half')
        self.w.update(self.p,'running',temp=str(tmp))
        self.w.recover()
        self.assertFalse(tmp.exists())
        self.assertEqual(self.w.next()['path'],str(self.p))
        self.assertEqual(self.p.read_bytes(),b'original')

    def test_replay(self):
        sub=self.p.with_suffix('.en.srt')
        sub.write_bytes(b'text')
        tmp=self.base/'tmp'
        tmp.write_bytes(b'new')
        dst=storage.renamed(self.p,True)
        adj=storage.sidecars(self.p,dst)
        j=storage.prepare(self.p,tmp,dst,storage.fingerprint(self.p),adj)
        self.w.update(self.p,'committing',journal=j)
        os.link(sub,dst.with_suffix('.en.srt'))
        self.w.recover()
        storage.finish(j)
        self.assertFalse(self.p.exists())
        self.assertEqual(dst.read_bytes(),b'new')
        self.assertEqual(dst.with_suffix('.en.srt').read_bytes(),b'text')
        self.assertIsNone(self.w.next())

    def test_collisions(self):
        tmp=self.base/'tmp'
        tmp.write_bytes(b'new')
        dst=storage.renamed(self.p,True)
        j=storage.prepare(self.p,tmp,dst,storage.fingerprint(self.p),[])
        dst.write_bytes(b'unrelated')
        with self.assertRaises(storage.Conflict):
            storage.finish(j)
        self.assertEqual(dst.read_bytes(),b'unrelated')
        self.assertEqual(self.p.read_bytes(),b'original')

    def test_symlinks(self):
        alias=self.base/'alias.mkv'
        alias.symlink_to(self.p)
        self.assertFalse(storage.valid(alias,[self.base]))

    @patch.object(worker,'sensors',return_value=(45,40,0))
    @patch.object(worker,'headroom',return_value=10**12)
    def test_once(self,*_):
        def encode(p,tmp,**kw):
            tmp.write_bytes(b'ok')
            return {'saved_bytes':6}
        with patch.object(engine,'encode',encode):
            self.w.loop()
        worker.seed(self.db,self.queue)
        self.assertIsNone(self.w.next())
        self.assertEqual(worker.summary(self.db)['saved'],6)
        self.assertEqual(json.loads((self.base/'status.json').read_text())['state'],'complete')

    @patch.object(worker,'sensors',return_value=(45,40,0))
    @patch.object(worker,'headroom',return_value=10**12)
    def test_keep_on_failure(self,*_):
        with patch.object(engine,'encode',side_effect=engine.Skip('quality')):
            self.w.loop()
        self.assertEqual(worker.summary(self.db)['counts'],{'skipped':1})
        self.assertEqual(self.p.read_bytes(),b'original')
