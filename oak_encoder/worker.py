"""One manifest, a persistent queue, and exactly one encoder process."""
import collections
import fcntl
import json
import math
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import time
import uuid

from . import engine, storage
from .governor import Budget

STATE = Path('/state')
STATUS = Path('/status')
SUBS = Path('/subs')
ROOTS = [Path('/mnt/PlexMedia')/x for x in ('movies','tv')]
STOP = False


def stopping(*args):
    global STOP
    STOP = True


class Stop(Exception):
    pass


class Reserve(Exception):
    pass


def rows(path):
    if path.exists():
        with path.open() as f:
            for line in f:
                if line.endswith('\n'):
                    yield json.loads(line)


def database(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute('pragma synchronous=FULL')
    db.execute("""CREATE TABLE IF NOT EXISTS jobs (
        path TEXT PRIMARY KEY, uhd INTEGER, duration REAL, size INTEGER,
        inode INTEGER, subs INTEGER, state TEXT DEFAULT 'queued', message TEXT,
        temp TEXT, journal TEXT, metrics TEXT, elapsed REAL, saved INTEGER DEFAULT 0,
        updated REAL DEFAULT 0)""")
    return db


def seed(db, manifest):
    if db.execute('select count(*) from jobs').fetchone()[0]:
        return
    entries = json.loads(manifest.read_text())
    with db:
        for x in entries:
            duration = float(x['seconds'])
            if not (0 < duration < 1e6 and math.isfinite(duration)):
                raise ValueError("Invalid media duration")
            db.execute('insert into jobs(path,uhd,duration,size,inode,subs) values(?,?,?,?,?,?)',
                       (x['path'],bool(x['downscale']),duration,x['size'],x.get('inode'),
                        bool(x.get('pending_subs'))))


def summary(db):
    counts = collections.Counter()
    seconds = [0., 0.]
    saves = 0
    for r in db.execute('select state,uhd,count(*) n,sum(duration) s,sum(saved) b from jobs group by state,uhd'):
        counts[r['state']] += r['n']
        if r['state'] == 'queued':
            seconds[r['uhd']] += r['s']
        saves += r['b']
    rates = []
    for uhd in (0,1):
        recent = db.execute("""select elapsed,duration from jobs where uhd=? and
            elapsed>0 and state in ('done','kept') order by updated desc limit 20""",(uhd,)).fetchall()
        rates.append(sum(a for a,_ in recent)/sum(b for _,b in recent) if recent else None)
    return dict(counts=dict(counts), total=sum(counts.values()), saved=saves,
                seconds=seconds, rates=rates)


def estimates(stats, event, elapsed, down):
    """Use wall time, including pauses. Keep estimates provisional on a cold queue."""
    rate = stats['rates'][down]
    phase = event.get('phase')
    fraction = event.get('percent',0)/100
    proportion = {'encode': fraction*.9, 'verify':.90,'ssim':.90+.02*fraction,
                  'decode':.92+.08*fraction}.get(phase,0)
    duration = event.get('duration',0)
    measured = elapsed/(duration*proportion) if duration and proportion and elapsed>=30 else None
    cost = measured or rate
    current = round(cost*duration*(1-proportion)) if cost and duration else None
    remaining = sum(stats['seconds'])
    total = None
    if current is not None:
        total = round(current+sum((stats['rates'][i] or cost)*v for i,v in enumerate(stats['seconds'])))
    elif not remaining and not duration and not stats['counts'].get('running'):
        total = 0
    return dict(current_eta=current, queue_eta=total, percent=round(proportion*100,2),
                provisional=any(v and not stats['rates'][i] for i,v in enumerate(stats['seconds'])))


def sensors():
    cpu,disks=[],[]
    for f in Path('/sys/class/hwmon').glob('*/name'):
        kind=f.read_text().strip()
        if kind=='coretemp':
            cpu.extend(int(t.read_text())//1000 for t in f.parent.glob('temp*_input'))
        elif kind=='drivetemp':
            disks.append(int((f.parent/'temp1_input').read_text())//1000)
    counter=Path('/sys/devices/system/cpu/cpu0/thermal_throttle/package_throttle_count')
    return max(cpu,default=None),max(disks,default=None),int(counter.read_text()) if counter.exists() else None


def headroom(root):
    usage=shutil.disk_usage(root)
    pending=0
    if (SUBS/'status.json').exists():
        sub=json.loads((SUBS/'status.json').read_text())
        if sub['state']!='finished':
            pending=max(0,sub['GB_identified']-sub['GB_done'])*1e9
    return usage.free - usage.total*.20 - pending - 15e9


class Worker:
    def __init__(self, db):
        self.db=db
        self.budget=Budget(os.sched_getaffinity(0))
        self.thermal_control=os.getenv("THERMAL_CONTROL", "on") != "off"
        self.stats=summary(db)
        self.event={}
        self.name=None
        self.down=0
        self.cpu=self.disk=self.counter=None
        self.cool_until=0
        self.start=self.last=0
        self.source=None

    def emit(self, state, reason=''):
        if self.name:
            timing=estimates(self.stats,self.event,time.monotonic()-self.start,self.down)
        else:
            timing={'current_eta':None,'queue_eta':0 if state=='complete' else None,
                    'provisional':False,'percent':0}
        payload=dict(updated=time.time(),state=state,reason=reason,name=self.name,**self.stats,
                     phase=self.event.get('phase'),cpu=self.cpu,disk=self.disk,
                     cpus=self.budget.count,available=os.cpu_count() or self.budget.total,
                     thermal_control=self.thermal_control,
                     speed=self.event.get('speed'),**timing)
        tmp=STATUS/'status.tmp'
        tmp.write_text(json.dumps(payload,allow_nan=False))
        os.replace(tmp,STATUS/'status.json')
        self.last=time.monotonic()

    def progress(self, update):
        if update['phase']!=self.event.get('phase'):
            self.event.pop('speed',None)
        self.event.update(update)
        self.emit('running')

    def checkpoint(self,proc=None):
        if STOP:
            raise Stop()
        if proc and time.monotonic()-getattr(self,'sensor_time',0)<1:
            return
        paused=False
        try:
            while True:
                if STOP:
                    raise Stop()
                now=self.sensor_time=time.monotonic()
                reason=''
                try:
                    self.cpu,self.disk,n=sensors()
                except (OSError,ValueError):
                    self.cpu=self.disk=n=None
                if self.thermal_control:
                    throttled=self.counter is not None and n is not None and n>self.counter
                    if self.cpu is not None:
                        self.budget.adjust(self.cpu,throttled,now)
                    if throttled:
                        self.cool_until=now+90
                    self.counter=n
                    if self.cpu is None or self.disk is None:
                        reason='Waiting for host temperature sensors'
                    elif self.cpu >= (75 if paused else 84) or now<self.cool_until:
                        reason='Cooling the CPU'
                    elif self.disk >= (57 if paused else 60):
                        reason='Cooling the drives'
                if (STATE/'pause').exists():
                    reason='Paused by administrator'
                if self.source and headroom(self.source.parent)<=0:
                    raise Reserve()
                if not reason:
                    if self.thermal_control and proc and proc.poll() is None:
                        self.budget.apply(proc)
                    if paused or now-self.last>=10:
                        self.emit('running')
                    return
                if not paused and proc and proc.poll() is None:
                    proc.send_signal(signal.SIGSTOP)
                paused=True
                self.emit('paused',reason)
                for _ in range(10):
                    if STOP:
                        raise Stop()
                    time.sleep(1)
        finally:
            if paused and proc and proc.poll() is None:
                proc.send_signal(signal.SIGCONT)

    def update(self,path,state,**cols):
        fields=','.join(k+'=?' for k in cols)
        with self.db:
            self.db.execute('update jobs set state=?,updated=?'+(',' if fields else '')+fields+' where path=?',
                            (state,time.time(),*cols.values(),str(path)))

    def recover(self):
        # Retry only the specific skip emitted by older releases. process()
        # still validates the manifest before opening a source.
        with self.db:
            self.db.execute("""update jobs set state='queued',message=NULL
                               where state='skipped' and message='Hardlinked file'""")
        for r in self.db.execute("select * from jobs where state in ('running','committing')").fetchall():
            p=Path(r['path'])
            if r['state']=='committing':
                storage.finish(r['journal'])
                self.update(p,'done')
            else:
                temp=Path(r['temp'])
                if (storage.valid(p,ROOTS) and temp.parent==p.parent
                        and temp.name.startswith('.oak-') and temp.suffix=='.part'):
                    temp.unlink(missing_ok=True)
                self.update(p,'queued',temp=None)

    def next(self):
        busy=set()
        status=SUBS/'status.json'
        if status.exists() and json.loads(status.read_text())['state']!='finished':
            done={j['p'] for j in rows(SUBS/'done.jsonl')}
            busy={j[0] for j in self.db.execute('select path from jobs where subs=1')}-done
        for r in self.db.execute("select * from jobs where state='queued' order by uhd desc, size/duration desc, path"):
            if r['path'] not in busy:
                return r
        return None

    def process(self,r):
        p=Path(r['path'])
        if not storage.valid(p,ROOTS) or not p.is_file():
            raise engine.Skip('Missing, moved or unsupported path')
        stamp=storage.fingerprint(p)
        if (not r['subs'] or not (SUBS/'done.jsonl').exists()) and (stamp[2]!=r['size'] or (r['inode'] and stamp[1]!=r['inode'])):
            # A fresh upgrade must not inherit the earlier file's queue entry.
            raise engine.Skip('File changed since inventory')
        if not r['uhd'] and stamp[2]/r['duration'] < (280000 if '720p' in p.name else 425000):
            raise engine.Skip('Already compact')
        if headroom(p.parent)<stamp[2]:
            raise Reserve()
        target=storage.renamed(p,r['uhd'])
        adjacent=storage.sidecars(p,target)
        temp=p.parent/('.oak-'+uuid.uuid4().hex+'.part')
        self.source=p
        self.name=p.name
        self.start=time.monotonic()
        self.down=r['uhd']
        self.event={'duration':r['duration'],'phase':'probe'}
        self.update(p,'running',temp=str(temp))
        self.stats=summary(self.db)
        self.emit('running')
        self.checkpoint()
        journal=None
        try:
            result=engine.encode(p,temp,downscale=bool(r['uhd']),
                                 config=dict(threads=self.budget.total,crf_hd=18,crf_uhd=20,preset='medium',min_savings=.1),
                                 checkpoint=self.checkpoint,progress=self.progress)
            self.checkpoint()
            journal=storage.prepare(p,temp,target,stamp,adjacent)
            # The original still consumes space until the last link is gone.
            shared = p.lstat().st_nlink > 1
            result['shared_source'] = shared
            self.update(p,'committing',journal=journal,metrics=json.dumps(result),
                        elapsed=time.monotonic()-self.start,saved=0 if shared else result['saved_bytes'])
        finally:
            if not journal:
                temp.unlink(missing_ok=True)
        # Leave a replayable transaction on any fault after commit starts.
        storage.finish(journal)
        self.update(p,'done')

    def loop(self):
        self.recover()
        errors=0
        while not STOP:
            self.source=self.name=None
            self.stats=summary(self.db)
            if errors>=3:
                self.emit('review','Three consecutive unexpected errors. Check the app log.')
                return
            if not self.stats['counts'].get('queued'):
                self.emit('complete')
                return
            r=self.next()
            if not r:
                self.emit('waiting','Waiting for subtitle cleanup')
                for _ in range(30):
                    if STOP:
                        return
                    time.sleep(1)
                continue
            try:
                self.process(r)
                errors=0
            except (Stop, Reserve) as exc:
                self.update(r['path'],'queued',temp=None)
                if isinstance(exc,Stop):
                    return
                self.emit('paused','Storage reserve reached. Waiting for free space.')
                for _ in range(120):
                    if STOP:
                        return
                    time.sleep(1)
            except Exception as exc:
                row=self.db.execute('select state from jobs where path=?',(r['path'],)).fetchone()
                if row[0]=='committing':
                    raise
                kind='skipped'
                elapsed=None
                if isinstance(exc,engine.Skip):
                    if str(exc).startswith('Insufficient savings'):
                        kind='kept'
                        elapsed=time.monotonic()-self.start
                    errors=0
                elif not isinstance(exc,storage.Conflict):
                    kind='failed'
                    errors+=1
                self.update(r['path'],kind,message=str(exc)[:600],elapsed=elapsed)
                print(kind,r['path'],str(exc)[:200])


def main():
    os.umask(0o027)
    os.nice(12)
    signal.signal(signal.SIGTERM,stopping)
    signal.signal(signal.SIGINT,stopping)
    with (STATE/'worker.lock').open('w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        db=database(STATE/'queue.sqlite')
        seed(db,STATE/'manifest.json')
        w=Worker(db)
        try:
            w.loop()
            # The one-shot stays idle after completion, even under a restart policy.
            while not STOP:
                time.sleep(2)
        except Exception:
            w.emit('review','Check the app log before resuming')
            raise
        finally:
            if STOP and w.stats['counts'].get('queued',0)+w.stats['counts'].get('running',0):
                w.emit('stopped')
            db.close()


if __name__=='__main__':
    main()
