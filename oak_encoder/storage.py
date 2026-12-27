"""Crash-safe, same-directory publication. Never open a media file for writing."""
import json
import os
from pathlib import Path
import re
import shutil
import stat


class Conflict(Exception):
    pass


def fingerprint(p):
    s = p.lstat()
    if not stat.S_ISREG(s.st_mode):
        raise Conflict("Not a regular file")
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns]


def valid(p, roots):
    return (p.is_absolute() and any(r in p.parents for r in roots) and
            not any(x.startswith('.') for x in p.parts) and
            p.resolve() == p and p.suffix.lower() in ('.mkv', '.mp4'))


def renamed(source, downscale):
    # Edit quality annotations only, after the title.
    name = source.stem
    match = re.search(r'(?i)(?:bluray|webdl|webrip|hdtv|remux|web-dl)[ ._-](?:2160|1080|720)p\b', name)
    if not match:
        if downscale:
            raise Conflict("Unrecognized resolution label")
        return source
    prefix, suffix = name[:match.start()], name[match.start():]
    if downscale:
        suffix = re.sub(r'(?i)\b2160p\b', '1080p', suffix)
        suffix = re.sub(r'(?i)\b(?:4K|UHD|HDR10|HDR|DoVi|DV)\b\+?', '', suffix)
    suffix = re.sub(r'(?i)^remux-', 'Bluray-', suffix)
    suffix = re.sub(r'(?i)\bremux\b', '', suffix)
    suffix = re.sub(r'(?i)\b(?:h\.?264|x264|AVC)\b', 'HEVC', suffix)
    return source.with_name(prefix + re.sub(' +', ' ', suffix).strip() + source.suffix)


def sidecars(source, target):
    if source == target:
        return []
    result = []
    for p in source.parent.iterdir():
        if p == source or not p.name.startswith(source.stem + '.'):
            continue
        if p.suffix.lower() not in ('.srt','.idx','.sub','.ass','.ssa','.vtt','.sup',
                                    '.smi','.nfo','.jpg','.jpeg','.xml','.png','.lrc','.mks','.mka','.webp'):
            raise Conflict("Unexpected adjacent file")
        dest = target.with_name(target.stem + p.name[len(source.stem):])
        if os.path.lexists(dest):
            raise Conflict("Sidecar already exists")
        result.append([str(p), str(dest), fingerprint(p)])
    return sorted(result)


def ensure_unchanged(source, expected):
    # A download can gain or lose another name while we encode. Only the
    # library entry is replaced, and its inode and contents must stay stable.
    if fingerprint(source) != expected:
        raise Conflict("Source changed")


def prepare(source, temp, target, expected, adjacent):
    ensure_unchanged(source, expected)
    # Metadata writes below must never touch the source or any shared inode.
    staged = fingerprint(temp)
    if (temp.parent != source.parent or target.parent != source.parent or
            staged[:2] == expected[:2] or temp.lstat().st_nlink != 1):
        raise Conflict("Unsafe staging file")
    if target != source and os.path.lexists(target):
        raise Conflict("Destination already exists")
    if adjacent != sidecars(source, target):
        raise Conflict("Sidecars changed")
    original = source.stat()
    if temp.stat().st_gid != original.st_gid:
        os.chown(temp, -1, original.st_gid)
    shutil.copystat(source, temp)
    new = temp.stat()
    if (original.st_uid,original.st_gid,original.st_mode) != (new.st_uid,new.st_gid,new.st_mode):
        raise Conflict("Ownership or permission mismatch")
    for key in os.listxattr(source):
        if os.getxattr(source,key) != os.getxattr(temp,key):
            raise Conflict("Extended attribute mismatch")
    sync(temp)
    sync(source.parent)
    return json.dumps(dict(source=str(source), target=str(target), temp=str(temp),
                           original=expected, encoded=fingerprint(temp), sides=adjacent))


def sync(p):
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def finish(journal):
    """Replay only a committed replacement intent, even after an interrupted rename."""
    j = json.loads(journal)
    src, dst, tmp = (Path(j[key]) for key in ('source','target','temp'))
    if src.parent.resolve() != src.parent:
        raise Conflict("Media directory moved")
    if src == dst:
        if fingerprint(src) != j['encoded']:
            ensure_unchanged(src, j['original'])
            if fingerprint(tmp) != j['encoded']:
                raise Conflict("Temporary file changed")
            os.replace(tmp,src)
    else:
        if os.path.lexists(src):
            ensure_unchanged(src, j['original'])
        pairs = [(Path(a),Path(b),stamp) for a,b,stamp in j['sides']]
        for old,new,stamp in pairs + [(tmp,dst,j['encoded'])]:
            if os.path.lexists(new):
                if fingerprint(new) != stamp:
                    raise Conflict("Destination changed")
            else:
                if fingerprint(old) != stamp:
                    raise Conflict("Source changed during commit")
                os.link(old, new, follow_symlinks=False)
        sync(src.parent)
        if os.path.lexists(src):
            ensure_unchanged(src,j['original'])
            src.unlink()
        for old,new,stamp in pairs + [(tmp,dst,j['encoded'])]:
            if os.path.lexists(old):
                if fingerprint(old) != stamp or fingerprint(new) != stamp:
                    raise Conflict("Linked file changed during commit")
                old.unlink()
    sync(src.parent)
