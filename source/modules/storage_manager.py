"""Verified media archive/restore. Production metadata stays local; no source-library writes."""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from contextlib import ExitStack
from datetime import datetime, timezone
import production_manager as manager
from youtube_auth import lock, atomic

ROOT = manager.ROOT
MOUNT = Path('/Volumes/Data')
ARCHIVE = MOUNT / 'Syncif Music Studio/Archive'
HISTORY = ROOT / 'database/storage_transfers'
BLOCK = 4 * 1024 * 1024
VERSION = '1.0.0'

def now(): return datetime.now(timezone.utc).isoformat()
def read(p): return json.loads(p.read_text(encoding='utf-8'))
def signature(p):
    s = p.stat(); return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)

def connection():
    # A directory under /Volumes alone is not evidence of a mounted network share.
    lines = subprocess.check_output(['/sbin/mount'], text=True).splitlines()
    matches = [s for s in lines if re.search(r' on /Volumes/Data \((?:afpfs|smbfs)(?:,|\))', s)]
    if len(matches)!=1 or 'time%20capsule' not in matches[0].casefold().replace(' ', '%20'):
        raise ValueError('Expected Time Capsule network share is not mounted at /Volumes/Data')
    if not ARCHIVE.is_dir() or ARCHIVE.resolve()!=ARCHIVE or ARCHIVE.stat().st_dev!=MOUNT.stat().st_dev:
        raise ValueError('Archive directory is unavailable or redirected')
    return (matches[0], MOUNT.stat().st_dev)

def guard(expected):
    if connection()!=expected: raise ValueError('Time Capsule mount changed during transfer')

def regular(p):
    if p.is_symlink() or not p.is_file() or p.resolve()!=p: raise ValueError('Missing or unsafe file: '+str(p))
    return p

def hash_file(p, callback=None):
    regular(p); before=signature(p); h=hashlib.sha256()
    with p.open('rb') as f:
        for chunk in iter(lambda:f.read(BLOCK), b''):
            h.update(chunk)
            if callback: callback(len(chunk))
    if signature(p)!=before: raise ValueError('File changed: '+str(p))
    return h.hexdigest()

def tracked_hash(p, phase, index, count, enabled=True):
    if not enabled: return hash_file(p)
    size=regular(p).stat().st_size; start=time.monotonic(); done=0; last=-1.0
    def emit(n):
        nonlocal done,last
        done+=n; elapsed=max(time.monotonic()-start,.001)
        if last<0 or elapsed-last>=1 or done==size:
            speed=done/elapsed; eta=(size-done)/speed if speed else 0
            print('HASH_PROGRESS '+json.dumps({'phase':phase,'file':p.name,'index':index,'count':count,'percent':100*done/max(size,1) if size else 100,'speed':speed/1024**2,'eta':max(0,eta)},ensure_ascii=False),flush=True); last=elapsed
    emit(0)
    result=hash_file(p,emit)
    return result

def bundle(pid):
    if not re.fullmatch('[0-9a-f]{32}',pid): raise ValueError('Invalid production ID')
    entry=manager.registry()[pid]; p=regular(Path(entry['publication']))
    base=p.parent.parent
    if base.parent!=(ROOT/'outputs').resolve() or p.parent.name!='publication' or base.is_symlink(): raise ValueError('Organized local production required')
    r=read(p); vpath=regular(Path(r['video_record_path'])); v=read(vpath); apath=regular(Path(v['audio_production_record'])); a=read(apath)
    if r['video_production_id']!=pid or v['production_id']!=pid or a['production_id']!=r['audio_production_id']: raise ValueError('Production ID mismatch')
    if hash_file(vpath)!=r['video_record_sha256'] or hash_file(apath)!=v['audio_production_record_sha256']: raise ValueError('Production record hash mismatch')
    media=[Path(r['video_path']),Path(a['master_path']),Path(a['mp3_path'])]
    if len(set(media))!=3 or any(x.parent!=base or x.is_symlink() for x in media) or {x.suffix.lower() for x in media}!={'.mp4','.wav','.mp3'}: raise ValueError('Unsafe media paths')
    meta=[p,vpath,apath]
    for name,info in r['files'].items():
        if Path(name).name!=name: raise ValueError('Unsafe publication filename')
        f=regular(p.parent/name)
        if hash_file(f)!=info['sha256']: raise ValueError('Publication hash mismatch: '+name)
        meta.append(f)
    if any(not x.is_relative_to(base) for x in meta): raise ValueError('Metadata outside bundle')
    return base, r, media, list(dict.fromkeys(meta))

def archive_owner(path):
    if path.is_symlink() or not path.is_dir() or path.resolve()!=path:
        raise ValueError('Unsafe archive directory: '+str(path))
    manifest=path/'archive_manifest.json'
    if not manifest.exists(): return None
    return read(regular(manifest)).get('production_id')

def target_dir(pid, base, online=True, include_legacy=True):
    # Use the already collision-safe organized local directory name.
    named=ARCHIVE/base.name
    if not online: return named
    candidates=[named, ARCHIVE/(base.name+' ['+pid+']')]
    if include_legacy: candidates.append(ARCHIVE/pid)
    owned=[]; free=[]
    for path in dict.fromkeys(candidates):
        if path.exists() or path.is_symlink():
            if archive_owner(path)==pid: owned.append(path)
        else: free.append(path)
    if len(owned)>1: raise ValueError('Multiple archive folders for production; resolve manually')
    if owned: return owned[0]
    for path in free:
        if path!=ARCHIVE/pid: return path
    raise ValueError('Archive name collision; no safe destination')

def migrate_name(pid, dry_run=False):
    mount=connection(); base,r,media,meta=bundle(pid)
    old=ARCHIVE/pid
    if not old.exists() and not old.is_symlink():
        dest=target_dir(pid,base)
        if dest.exists() and archive_owner(dest)==pid:
            return {'production_id':pid,'state':'already_named','archive_path':str(dest)}
        raise ValueError('Legacy archive not found')
    if archive_owner(old)!=pid: raise ValueError('Legacy archive ownership mismatch')
    dest=target_dir(pid,base,include_legacy=False)
    if dest.exists() or dest.is_symlink(): raise ValueError('Migration destination already exists')
    known=read(regular(old/'archive_manifest.json'))
    if known.get('version')!=VERSION: raise ValueError('Archive manifest version mismatch')
    expected={str(x.relative_to(base)) for x in media+meta}
    if set(known['files'])!=expected: raise ValueError('Archive manifest file list mismatch')
    for rel,info in known['files'].items():
        guard(mount); f=regular(old/rel)
        if f.stat().st_size!=info['size'] or hash_file(f)!=info['sha256']:
            raise ValueError('Archive verification failed: '+rel)
    video=next(x for x in media if x.suffix.lower()=='.mp4')
    if known['files'][video.name]['sha256']!=r['video_sha256']: raise ValueError('MP4 hash mismatch')
    record={'production_id':pid,'title':r['title'],'action':'migrate-name','old_archive_path':str(old),'archive_path':str(dest),'state':'planned','started_at':now()}
    if dry_run: return record
    job=HISTORY/(uuid.uuid4().hex+'.json'); atomic(job,record)
    guard(mount)
    if dest.exists() or dest.is_symlink(): raise ValueError('Migration destination appeared')
    old.rename(dest)
    guard(mount)
    if archive_owner(dest)!=pid: raise ValueError('Migrated archive ownership mismatch')
    record.update(state='completed',finished_at=now()); atomic(job,record)
    print('ARCHIVE NAME MIGRATION COMPLETE:',dest,flush=True)
    return record

def inventory(pid):
    base,r,media,meta=bundle(pid)
    try: connection(); online=True
    except (OSError,ValueError,subprocess.SubprocessError): online=False
    dest=target_dir(pid,base,online)
    return {'production_id':pid,'title':r['title'],'local_path':str(base),'archive_path':str(dest),'archive_connected':online,
            'files':[{'name':p.name,'local_bytes':p.stat().st_size if p.is_file() else None,'archive_bytes':(dest/p.name).stat().st_size if online and (dest/p.name).is_file() else None} for p in media]}

def transfer(pid, action, dry_run=False, existing_only=False):
    if action not in ('copy-to-archive','move-to-archive','copy-to-local','move-to-local'): raise ValueError('Unknown action')
    outward=action.endswith('archive'); moving=action.startswith('move'); mount=connection()
    base,r,media,meta=bundle(pid); dest=target_dir(pid,base); manifest=dest/'archive_manifest.json'
    if dest.is_symlink() or (dest.exists() and (not dest.is_dir() or dest.resolve()!=dest)): raise ValueError('Unsafe archive directory')
    known=read(regular(manifest)) if manifest.exists() else None
    if known and (known.get('production_id')!=pid or known.get('version')!=VERSION): raise ValueError('Archive manifest mismatch')
    if not outward and not known: raise ValueError('No verified archive manifest')
    if dest.exists() and not known: raise ValueError('Unregistered archive directory; no overwrite')
    expected={}
    pairs=[]
    items=media+meta if outward else media
    for index,local in enumerate(items,1):
        rel=str(local.relative_to(base)); remote=dest/rel
        is_media=local in media
        if not outward and not is_media: continue
        src,dst=(local,remote) if outward else (remote,local)
        # A partially completed move can be retried only when its missing source
        # has a destination matching the previously recorded archive hash.
        absent=not src.exists() and not src.is_symlink()
        if absent:
            if not moving or not known or rel not in known['files'] or not dst.is_file():
                raise ValueError('Missing source: '+str(src))
            h=known['files'][rel]['sha256']; size=known['files'][rel]['size']
        else:
            regular(src)
            h=tracked_hash(src,"Checking source",index,len(items),not dry_run); size=src.stat().st_size
        if is_media and local.suffix.lower()=='.mp4' and h!=r['video_sha256']: raise ValueError('MP4 hash mismatch')
        if known and known['files'].get(rel)!={'sha256':h,'size':size}: raise ValueError('Archive manifest hash mismatch: '+rel)
        expected[rel]={'sha256':h,'size':size}
        if dst.exists() or dst.is_symlink():
            if tracked_hash(dst,"Checking destination",index,len(items),not dry_run)!=h: raise ValueError('Destination conflict: '+str(dst))
            exists=True
        else: exists=False
        pairs.append((src,dst,h,size,is_media,exists))
    guard(mount)
    if existing_only and (action != 'move-to-archive' or not known or any(not exists for _,_,_,_,_,exists in pairs)):
        raise ValueError('Removal requires a complete existing verified archive; use Copy to Archive first')
    need=sum(size for _,_,_,size,_,exists in pairs if not exists)
    reserve=10*1024**3 if not outward else 0
    if shutil.disk_usage(ARCHIVE if outward else base).free < need+reserve: raise ValueError('Insufficient destination disk space')
    plan={'production_id':pid,'title':r['title'],'action':action,'bytes_to_copy':need,'media_bytes':sum(s for _,_,_,s,m,_ in pairs if m),'metadata_retained_locally':True,'archive_path':str(dest)}
    if dry_run: return plan
    job=HISTORY/(uuid.uuid4().hex+'.json'); record={**plan,'started_at':now(),'state':'copying','verified':[],'removed':[]}; atomic(job,record)
    start=time.monotonic(); copied=0; last=0
    def progress(n):
        nonlocal copied,last
        copied+=n; elapsed=max(time.monotonic()-start,.001)
        if elapsed-last>=1 or copied==need:
            speed=copied/elapsed; print(f'TRANSFER {100*copied/max(need,1):.1f}% | {speed/1024**2:.2f} MiB/s | ETA {(need-copied)/max(speed,1):.0f} s',flush=True); last=elapsed
    try:
        if outward and not dest.exists():
            guard(mount); dest.mkdir(); atomic(manifest,{'version':VERSION,'production_id':pid,'title':r['title'],'files':expected,'media':[x.name for x in media],'created_at':now()})
        for index,(src,dst,h,size,is_media,exists) in enumerate(pairs,1):
            guard(mount)
            if not exists:
                dst.parent.mkdir(parents=True,exist_ok=True)
                if dst.parent.resolve()!=dst.parent: raise ValueError('Unsafe destination parent')
                before=signature(src); fd,tmpname=tempfile.mkstemp(prefix='.syncif-transfer-',dir=dst.parent); tmp=Path(tmpname)
                try:
                    with os.fdopen(fd,'wb') as out,src.open('rb') as inp:
                        for chunk in iter(lambda:inp.read(BLOCK),b''):
                            out.write(chunk); progress(len(chunk))
                        out.flush(); os.fsync(out.fileno())
                    guard(mount)
                    if signature(src)!=before or tracked_hash(tmp,"Verifying copied file",index,len(pairs))!=h: raise ValueError('Copy verification failed')
                    if dst.exists() or dst.is_symlink(): raise ValueError('Destination appeared during copy')
                    tmp.rename(dst)
                finally:
                    # Never clean up a path on a different mount.
                    guard(mount)
                    if tmp.exists(): tmp.unlink()
            print('VERIFY:',dst.name,flush=True)
            if tracked_hash(dst,"Final destination verification",index,len(pairs))!=h or (src.exists() and tracked_hash(src,"Final source verification",index,len(pairs))!=h): raise ValueError('Final verification failed')
            record['verified'].append(str(dst)); atomic(job,record)
        record['state']='verified'; atomic(job,record)
        if moving:
            media_pairs=[pair for pair in pairs if pair[4]]
            for index,(src,dst,h,size,is_media,exists) in enumerate(media_pairs,1):
                guard(mount)
                if not src.exists():
                    if tracked_hash(dst,"Pre-removal destination check",index,len(media_pairs))!=h: raise ValueError('Missing source and invalid destination')
                    continue
                if tracked_hash(dst,"Pre-removal destination check",index,len(media_pairs))!=h or tracked_hash(src,"Pre-removal source check",index,len(media_pairs))!=h: raise ValueError('Pre-delete verification failed')
                guard(mount); record['pending_removal']=str(src); atomic(job,record)
                print(f'REMOVING: {src.name}',flush=True)
                src.unlink(); record['removed'].append(str(src)); record.pop('pending_removal'); atomic(job,record)
        record.update(state='completed',finished_at=now()); atomic(job,record)
        print('TRANSFER COMPLETE:',action,flush=True); print('Record:',job,flush=True)
        return record
    except BaseException:
        record.update(state='failed',finished_at=now()); atomic(job,record); raise

def main():
    parser=argparse.ArgumentParser(); parser.add_argument('action',choices=['check','inventory','history','migrate-name','copy-to-archive','move-to-archive','copy-to-local','move-to-local']); parser.add_argument('--production-id'); parser.add_argument('--dry-run',action='store_true'); parser.add_argument('--confirm-move',action='store_true'); parser.add_argument('--existing-only',action='store_true'); args=parser.parse_args()
    if args.action=='check':
        connection(); print('STORAGE CONNECTION: PASSED'); print('Archive:',ARCHIVE); print('Free GiB:',round(shutil.disk_usage(ARCHIVE).free/1024**3,2)); return
    if args.action=='history':
        print(json.dumps([read(p) for p in sorted(HISTORY.glob('*.json'))],ensure_ascii=False,indent=2)); return
    if not args.production_id: parser.error('--production-id is required')
    if args.action=='inventory': print(json.dumps(inventory(args.production_id),ensure_ascii=False,indent=2)); return
    if args.action.startswith('move') and not (args.dry_run or args.confirm_move): parser.error('--confirm-move required for deletion')
    with ExitStack() as stack:
        for p in [ROOT/'jobs/.lock',ROOT/'database/youtube_uploads/.upload.lock',HISTORY/'.lock']: stack.enter_context(lock(p))
        result=migrate_name(args.production_id,args.dry_run) if args.action=='migrate-name' else transfer(args.production_id,args.action,args.dry_run,args.existing_only)
    print(json.dumps(result,ensure_ascii=False,indent=2))

if __name__=='__main__': main()
