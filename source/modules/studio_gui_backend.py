"""Local GUI adapter; production manager remains the execution authority."""
import json, os, shutil, sqlite3, subprocess, sys, tempfile, uuid, fcntl
from pathlib import Path
import production_manager as manager
ROOT=manager.ROOT
DB=ROOT/'database/music_library.sqlite3'
RUNS=ROOT/'jobs/gui_runs'

def query(sql, args=()):
    with sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True) as c:
        c.row_factory=sqlite3.Row
        return [dict(r) for r in c.execute(sql,args)]

def command(args):
    return [sys.executable,'-u',str(ROOT/'modules/production_manager.py'),*map(str,args)]

def launch(args):
    RUNS.mkdir(parents=True,exist_ok=True)
    run=RUNS/uuid.uuid4().hex; run.mkdir()
    manager.save(run/'request.json',{'args':args,'created_at':manager.now()})
    with (run/'console.log').open('wb') as log:
        subprocess.Popen([sys.executable,str(Path(__file__).resolve()),'worker',str(run)],cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
    return run.name

def worker(run):
    args=manager.read(run/'request.json')['args']
    try:
        if args and args[0]=='comfort-approved':
            if len(args)!=2 or args[1] not in ('1','2'): raise ValueError('Invalid approved volume')
            code=subprocess.call([sys.executable,'-u',str(ROOT/'modules/comfort_flow_production.py'),'--volume',args[1]],cwd=ROOT)
        elif args and args[0]=='recommend-only':
            manager.JOBS.mkdir(parents=True,exist_ok=True)
            with (manager.JOBS/'.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                code=subprocess.call([sys.executable,'-u',str(ROOT/'modules/recommendation_engine_v3.py'),*args[1:]],cwd=ROOT)
        elif args and args[0]=='optimize-only':
            manager.JOBS.mkdir(parents=True,exist_ok=True)
            with (manager.JOBS/'.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                output=manager.run(run,'order','transition_optimizer.py',[args[1],'--reorder-manual'],'Optimized manifest')
                manager.save(run/'output.json',{'path':str(output),'sha256':manager.digest(output)})
                code=0
        else: code=subprocess.call(command(args),cwd=ROOT)
    except Exception as e: print(e,flush=True); code=1
    manager.save(run/'result.json',{'exit_code':code,'finished_at':manager.now()})

def archive(key, destination):
    """Verified copy only; preserve registry, original media and checkpoints."""
    entry=manager.registry()[key]; p=Path(entry['publication']).resolve()
    source=p.parent.parent
    if source.parent != (ROOT/'outputs').resolve(): raise ValueError('Not a local organized bundle')
    target_root=Path(destination).expanduser().resolve()
    if not target_root.is_dir() or not target_root.is_relative_to(Path('/Volumes')): raise ValueError('Select an existing mounted volume directory under /Volumes')
    target=target_root/source.name
    if target.exists(): raise FileExistsError(target)
    files=[x for x in source.rglob('*') if x.is_file() and x.name!='.DS_Store']
    if any(x.is_symlink() for x in source.rglob('*')): raise ValueError('Symlink in bundle')
    if shutil.disk_usage(target_root).free < sum(x.stat().st_size for x in files): raise ValueError('Insufficient archive space')
    temp=Path(tempfile.mkdtemp(prefix='.syncif-',dir=target_root))
    try:
        hashes={}
        for src in files:
            rel=src.relative_to(source); dst=temp/rel; dst.parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(src,dst); h=manager.digest(src)
            if manager.digest(dst)!=h: raise ValueError('Copy mismatch: '+str(rel))
            hashes[str(rel)]=h
        manager.save(temp/'archive_manifest.json',{'production_id':key,'source':str(source),'files':hashes,'created_at':manager.now()})
        if target.exists(): raise FileExistsError(target)
        temp.rename(target)
    finally:
        if temp.exists(): shutil.rmtree(temp)
    return target

def verify_archive(path):
    root=Path(path).resolve(); record=manager.read(root/'archive_manifest.json')
    for name,h in record['files'].items():
        p=(root/name).resolve()
        if not p.is_relative_to(root) or manager.digest(p)!=h: raise ValueError('Archive mismatch: '+name)
    return len(record['files'])

if __name__=='__main__':
    if len(sys.argv)==3 and sys.argv[1]=='worker': worker(Path(sys.argv[2]))
