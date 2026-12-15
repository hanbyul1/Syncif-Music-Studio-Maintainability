"""Title-based output layout; preserve every render and legacy record."""
import json, os, uuid, re, shutil
from pathlib import Path
from single_song_library import configured_root

def base_dir(project, name='single_song_records'):
    base=Path(project).resolve()/name; library=configured_root(project).resolve()
    if base.is_symlink() or base.resolve()==library or library in base.resolve().parents: raise ValueError('Unsafe output directory')
    base.mkdir(exist_ok=True); return base

def song_dir(project,title):
    if not title or title in ('.','..') or Path(title).name!=title: raise ValueError('Invalid title')
    base=base_dir(project); dest=base/title
    if dest.is_symlink(): raise ValueError('Unsafe song directory')
    dest.mkdir(exist_ok=True); return dest

def new_run(project,title,kind):
    dest=song_dir(project,title); run=dest/(kind+'-'+uuid.uuid4().hex); run.mkdir(); return run

def records(project,title):
    bases=[base_dir(project),base_dir(project,'single_song_outputs')]; paths=[p for base in bases for p in list(base.glob('*/production.json'))+list(base.glob('*/*/production.json'))]
    result=[]
    for p in paths:
        if p.is_symlink() or any(x.is_symlink() for x in p.parents): continue
        try:
            r=json.loads(p.read_text());
            if r['title']==title: result.append((p,r))
        except (OSError,ValueError,KeyError): continue
    return sorted(result,key=lambda x:x[0].stat().st_mtime,reverse=True)

def source_folder(project, title):
    if not title or title in ('.','..') or Path(title).name != title: raise ValueError('Invalid title')
    folder=configured_root(project).resolve()/title
    if folder.is_symlink() or not folder.is_dir(): raise ValueError('Invalid source folder')
    return folder

def video_filename(title,kind):
    if kind not in ('full','short'): raise ValueError('Invalid video kind')
    return 'Syncif - '+title+(' - Reel 30s.mp4' if kind=='short' else ' (Original Audio).mp4')

def record_kind(r):
    return r.get('kind') or ('full' if ' - YouTube' in output_path(r.get('output','')).name else None)

def save_record(p,r):
    t=p.with_name('production-'+uuid.uuid4().hex+'.tmp')
    t.write_text(json.dumps(r,ensure_ascii=False,indent=2)); os.replace(t,p)

def output_path(value):
    # Normalize parent aliases (macOS /var -> /private/var), not the leaf.
    p=Path(value)
    return p.parent.resolve()/p.name

def reconcile_outputs(project,title):
    """Preserve history; mark missing files and rename unambiguous verified outputs."""
    from single_song_video import digest
    folder=source_folder(project,title); issues=[]
    for p,r in records(project,title):
        if r.get('state') not in ('completed','missing'): continue
        out=output_path(r.get('output',''))
        if out.parent not in (folder,p.parent) or out.suffix.lower()!='.mp4' or out.is_symlink():
            issues.append('Unsafe output: '+str(out)); continue
        if not out.is_file():
            if r['state']!='missing': r['state']='missing'; save_record(p,r)
        elif r['state']=='missing':
            if digest(out)==r.get('sha256'): r['state']='completed'; save_record(p,r)
    for kind in ('full','short'):
        target=folder/video_filename(title,kind)
        group=[(p,r) for p,r in records(project,title) if r.get('state')=='completed' and record_kind(r)==kind and output_path(r.get('output','')).parent==folder and valid_output(project,title,p,output_path(r['output']))]
        if not group: continue
        if len(group)>1:
            issues.append('Multiple existing '+kind+' records; recreate or remove unwanted files before renaming.'); continue
        p,r=group[0]; out=output_path(r['output'])
        if out==target: continue
        if target.exists() or target.is_symlink(): issues.append('Target already exists: '+target.name); continue
        if digest(out)!=r.get('sha256'): issues.append('Checksum mismatch: '+out.name); continue
        # Exclusive link avoids overwriting an unrelated file; retain source until record saved.
        os.link(out,target)
        try:
            r.update(output=str(target),kind=kind); save_record(p,r)
        except BaseException:
            target.unlink(); raise
        out.unlink()
    return issues

def add_video(project,title,kind,source,checksum):
    return replace_video(project,title,kind,source,checksum)

def replace_video(project,title,kind,source,checksum):
    """Install a verified render at its canonical path, retaining no old canonical MP4."""
    from single_song_video import digest
    import tempfile
    folder=source_folder(project,title)
    if kind not in ('full','short'): raise ValueError('Invalid video kind')
    target=folder/video_filename(title,kind)
    if source.is_symlink() or not source.is_file() or digest(source)!=checksum: raise ValueError('Source verification failed')
    if target.is_symlink() or (target.exists() and not target.is_file()): raise ValueError('Unsafe target')
    old=[(p,r) for p,r in records(project,title) if r.get('state')=='completed' and record_kind(r)==kind and output_path(r.get('output','')).parent==folder]
    for p,r in old:
        previous=output_path(r['output'])
        if previous.exists() and (not valid_output(project,title,p,previous) or digest(previous)!=r.get('sha256')): raise ValueError('Existing output not verified; retained: '+previous.name)
    if target.exists() and not any(r.get('sha256')==digest(target) for p,r in old): raise ValueError('Existing MP4 is not a verified Studio output; retained')
    fd,name=tempfile.mkstemp(prefix='.syncif-render-',suffix='.mp4',dir=folder)
    tmp=Path(name)
    try:
        with os.fdopen(fd,'wb') as f, source.open('rb') as src:
            shutil.copyfileobj(src,f); f.flush(); os.fsync(f.fileno())
        if digest(tmp)!=checksum: raise ValueError('Copy verification failed')
        os.replace(tmp,target)
    finally:
        tmp.unlink(missing_ok=True)
    for p,r in old:
        previous=output_path(r['output'])
        if previous!=target and previous.is_file():
            if digest(previous)!=r.get('sha256'): raise ValueError('Previous output changed; retained')
            previous.unlink()
        r['state']='superseded'; save_record(p,r)
    return target


def valid_output(project,title,p,out):
    out=output_path(out)
    return out.is_file() and not out.is_symlink() and (out.parent==p.parent or (out.parent==source_folder(project,title) and out.suffix=='.mp4'))

def migrate(project,title):
    from single_song_video import digest
    dest=source_folder(project,title); moved=[]
    for p,r in records(project,title):
        if r.get('state')!='completed': continue
        out=output_path(r['output'])
        if out.parent==dest: continue
        if out.parent!=p.parent or out.is_symlink() or not out.is_file() or digest(out)!=r.get('sha256'): raise ValueError('Legacy output verification failed')
        kind=record_kind(r) or 'full'
        target=dest/video_filename(title,kind)
        if target.exists() or target.is_symlink(): raise ValueError('Canonical output already exists; legacy retained')
        target=add_video(project,title,kind,out,r['sha256'])
        r.update(output=str(target),legacy_output=str(out))
        tmp=p.with_name('production-'+uuid.uuid4().hex+'.tmp')
        tmp.write_text(json.dumps(r,ensure_ascii=False,indent=2)); os.replace(tmp,p)
        moved.append(str(target))
    return moved


def cleanup(project,title):
    """Move legacy records, remove only verified redundant MP4s; preserve logs."""
    from single_song_video import digest
    legacy=base_dir(project,'single_song_outputs'); dest=source_folder(project,title)
    migrate(project,title)
    done=[]
    for p,r in records(project,title):
        if legacy not in p.parents or r.get('state')!='completed': continue
        out=output_path(r['output']); checksum=r.get('sha256')
        if out.parent!=dest or out.suffix.lower()!='.mp4' or out.is_symlink() or not out.is_file() or digest(out)!=checksum: raise ValueError('Final video verification failed')
        run=p.parent
        old=Path(r['legacy_output']) if r.get('legacy_output') else None
        if old is not None and (old.parent!=run or old.suffix.lower()!='.mp4' or old.is_symlink()): raise ValueError('Unsafe legacy video path')
        if old is not None and old.exists() and (not old.is_file() or digest(old)!=checksum): raise ValueError('Legacy video verification failed')
        target=song_dir(project,title)/(r.get('kind','full')+'-'+str(uuid.uuid4().hex))
        # Atomic directory move preserves all records and logs, including unknown files.
        os.rename(run,target)
        if old is not None and (target/old.name).exists():
            duplicate=target/old.name
            if digest(out)!=checksum or digest(duplicate)!=checksum: raise ValueError('Duplicate verification failed; retained')
            duplicate.unlink()
        if run.parent!=legacy:
            try: run.parent.rmdir()
            except OSError: pass
        done.append(str(target))
    return done
