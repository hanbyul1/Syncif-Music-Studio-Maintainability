"""Sequential, checkpointed SYNCIF production orchestration."""
import argparse
import output_organizer
import fcntl
import hashlib
import json
import math
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JOBS = ROOT / 'jobs'
REGISTRY = ROOT / 'database/production_registry.json'
REVISION = '365dea6ef167def6676140ed93bbc43f84dabb28'
UPDATE = ['scan', 'metadata', 'acoustic', 'clap', 'match', 'similarity']
PRODUCE = ['recommend', 'playlist', 'order', 'adaptive', 'audio', 'video', 'publication', 'register']

def now(): return datetime.now(timezone.utc).isoformat()
def read(p): return json.loads(Path(p).read_text(encoding='utf-8'))
def save(p, data):
    p = Path(p); p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + '.tmp')
    with tmp.open('w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, p)

def digest(p):
    h = hashlib.sha256()
    with Path(p).open('rb') as f:
        for b in iter(lambda: f.read(1024*1024), b''): h.update(b)
    return h.hexdigest()

def registry(): return read(REGISTRY) if REGISTRY.exists() else {}

def register(path):
    p = Path(path).resolve(); r = read(p)
    v = Path(r['video_record_path']); video = Path(r['video_path'])
    if digest(v) != r['video_record_sha256'] or digest(video) != r['video_sha256']:
        raise ValueError('Publication source hash mismatch')
    for name, info in r['files'].items():
        if Path(name).name != name or digest(p.parent/name) != info['sha256']:
            raise ValueError('Publication file hash mismatch: '+name)
    vr = read(v); ar = Path(vr['audio_production_record'])
    if digest(ar) != vr['audio_production_record_sha256']: raise ValueError('Audio record changed')
    a = read(ar); m = Path(a['manifest_path'])
    if digest(m) != a['manifest_sha256']: raise ValueError('Manifest changed')
    manifest = read(m); ids = [t['song_id'] for t in manifest['tracks']]
    if ids != [t['song_id'] for t in r['tracks']]: raise ValueError('Track mismatch')
    db = registry(); key = r['video_production_id']
    db[key] = dict(title=r['title'], playlist_id=manifest['reference_playlist_id'], playlist=manifest['reference_playlist_name'], song_ids=ids, publication=str(p), registered_at=now())
    save(REGISTRY, db); return key

def previous_ids(playlist):
    return sorted({s for r in registry().values() if r['playlist'].casefold()==playlist.casefold() for s in r['song_ids']})

def run(job, stage, module, args, label=None):
    log = job/'logs'/f'{stage}.log'; log.parent.mkdir(exist_ok=True)
    cmd = [sys.executable, str(ROOT/'modules'/module), *map(str,args)]
    print('\n>>>', stage, flush=True)
    with log.open('w', encoding='utf-8') as f:
        proc = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        try:
            for line in proc.stdout:
                print(line, end='', flush=True); f.write(line); f.flush()
            if proc.wait(): raise RuntimeError(f'{stage} failed; see {log}')
        except BaseException:
            if proc.poll() is None:
                proc.terminate()
                try: proc.wait(timeout=10)
                except subprocess.TimeoutExpired: proc.kill(); proc.wait()
            raise
        finally:
            proc.stdout.close()
    if label:
        matches = [x.split(':',1)[1].strip() for x in log.read_text().splitlines() if x.startswith(label+':')]
        if len(matches)!=1: raise ValueError(f'Ambiguous output {label}: {matches}')
        p = Path(matches[0]); p = (ROOT/p).resolve()
        if not p.is_file(): raise ValueError(f'Missing output {p}')
        return p

def check_report(name, predicate):
    p = ROOT/'logs'/name
    if not predicate(read(p)): raise ValueError('Incomplete analysis: '+name)
    return p

def execute_stage(job, stage, c, outputs):
    def call(module,args=(),label=None): return run(job,stage,module,args,label)
    def out(s): return Path(outputs[s]['path'])
    if stage=='locked':
        from gui_playlist_builder import validate_locked
        p=Path(c['manifest']).resolve()
        if digest(p)!=c['sha256']: raise ValueError('Locked snapshot changed')
        r=read(p); validate_locked(r)
        target=job/'locked_manifest.json'; save(target,r); return target
    if stage=='scan': call('library_scanner.py'); return None
    if stage=='metadata':
        call('metadata_parser.py'); check_report('metadata_parse.json',lambda r:r['summary']['errors']==0); return None
    if stage=='acoustic':
        call('audio_analyzer.py'); check_report('audio_analysis.json',lambda r:r['failed']==0 and r['completed']==r['scheduled']); return None
    if stage=='clap':
        call('clap_analyzer.py',['--revision',REVISION]); check_report('clap_analysis.json',lambda r:not r['interrupted'] and r['failed_this_run']==0 and r['completed_this_run']==r['pending_this_run']); return None
    if stage=='match':
        call('playlist_matcher.py'); check_report('playlist_matching.json',lambda r:r['review']==r['unmatched']==0); return None
    if stage=='similarity': call('similarity_engine_v2.py',['--playlist',c['playlist']]); return None
    if stage=='recommend':
        return call('recommendation_engine_v3.py',['--playlist',c['playlist'],'--mode',c['mode'],'--include-references','--ready-only'],'JSON')
    if stage=='playlist':
        args=['--playlist',c['playlist'],'--title',c['title'],'--mode',c['mode'],'--selection',c['selection'],'--minutes',c['minutes'],'--reference-ratio',c['reference_ratio'],'--seed',c['seed'],'--language',c['language'],'--run-id',read(out('recommend'))['summary']['run_id']]
        for song in c['song']: args+=['--song',song]
        if c['duplicates']=='exclude':
            p=job/'excluded_ids.json'; save(p,previous_ids(c['playlist'])); args+=['--exclude-ids-file',p]
        p=call('playlist_generator.py',args,'JSON')
        if read(p)['recommendation_run_id']!=read(out('recommend'))['summary']['run_id']: raise ValueError('Wrong recommendation run')
        return p
    if stage=='order':
        if c['selection']=='manual': return out('playlist')
        p=call('transition_optimizer.py',[out('playlist'),'--seed',c['seed']],'Optimized manifest')
        if read(p)['generation_id']!=read(out('playlist'))['generation_id']: raise ValueError('Wrong generation')
        return p
    if stage=='adaptive':
        p=call('analyze_transitions.py',[out('locked' if 'locked' in outputs else 'order')],'Report')
        if read(p)['source_manifest_sha256']!=digest(out('locked' if 'locked' in outputs else 'order')): raise ValueError('Wrong adaptive source')
        return p
    if stage=='audio':
        p=call('audio_mixer_v2.py',[out('adaptive'),'--method',c['method']],'Record')
        if read(p)['adaptive_report_sha256']!=digest(out('adaptive')): raise ValueError('Wrong audio source')
        return p
    if stage=='video':
        p=call('video_renderer.py',[out('audio'),'--encoder',c['encoder'],'--dissolve',c['dissolve']],'Record')
        if read(p)['audio_production_record_sha256']!=digest(out('audio')): raise ValueError('Wrong video source')
        return p
    if stage=='publication':
        p=out('video').parent/'publication/publication_record.json'
        if not p.exists(): call('publication_generator.py',[out('video'),'--category',c['category']])
        if read(p)['video_record_sha256']!=digest(out('video')): raise ValueError('Wrong publication source')
        return p
    if stage=='register': return output_organizer.organize(sys.modules[__name__], out('publication'))
    raise ValueError(stage)

def execute(job):
    c=read(job/'configuration.json'); state=read(job/'state.json'); outputs=state['outputs']
    for stage in state['stages']:
        if state['stages'][stage]=='COMPLETED':
            if stage in outputs:
                r=outputs[stage]
                if digest(r['path'])!=r['sha256']: raise ValueError('Checkpoint changed: '+stage)
            continue
        state['stages'][stage]='RUNNING'; state['updated_at']=now(); save(job/'state.json',state)
        try:
            p=execute_stage(job,stage,c,outputs)
            if p: outputs[stage]={'path':str(p),'sha256':digest(p)}
            state['stages'][stage]='COMPLETED'; state.pop('error',None)
        except BaseException as e:
            state['stages'][stage]='INTERRUPTED' if isinstance(e,KeyboardInterrupt) else 'FAILED'; state['error']=str(e); raise
        finally:
            state['updated_at']=now(); save(job/'state.json',state)
    print('JOB COMPLETE:',job.name)

def main():
    parser=argparse.ArgumentParser(); sub=parser.add_subparsers(dest='command',required=True)
    for name in ('produce','plan'):
        p=sub.add_parser(name); p.add_argument('--playlist',default='Gentle Flow'); p.add_argument('--title',required=True); p.add_argument('--minutes',type=float,default=60); p.add_argument('--selection',choices=['reference','automatic','hybrid','manual'],default='hybrid'); p.add_argument('--mode',choices=['sound','balanced','theme','best'],default='sound'); p.add_argument('--reference-ratio',type=float,default=.7); p.add_argument('--seed',type=int,default=42); p.add_argument('--language',choices=['all','english','korean','instrumental'],default='all'); p.add_argument('--song',action='append',default=[]); p.add_argument('--duplicates',choices=['exclude','allow'],default='exclude'); p.add_argument('--method',choices=['adaptive','fixed','trimmed-fixed'],default='adaptive'); p.add_argument('--encoder',choices=['h264_videotoolbox','libx264'],default='h264_videotoolbox'); p.add_argument('--dissolve',type=float,default=2); p.add_argument('--category',default='Relaxing Music'); p.add_argument('--update-library',action='store_true'); p.add_argument('--selection-only',action='store_true'); p.add_argument('--cleanup-duplicates',action='store_true')
    p=sub.add_parser('update'); p.add_argument('--playlist',default='Gentle Flow')
    for name in ('resume','status'):
        p=sub.add_parser(name); p.add_argument('job_id')
    sub.add_parser('history'); p=sub.add_parser('import'); p.add_argument('publication_record')
    p=sub.add_parser('organize'); p.add_argument('--dry-run',action='store_true')
    p=sub.add_parser('produce-locked'); p.add_argument('manifest'); p.add_argument('--sha256',required=True); p.add_argument('--method',choices=['adaptive','fixed','trimmed-fixed'],default='adaptive'); p.add_argument('--encoder',choices=['h264_videotoolbox','libx264'],default='h264_videotoolbox'); p.add_argument('--dissolve',type=float,default=2); p.add_argument('--category',default='Relaxing Music'); p.add_argument('--cleanup-duplicates',action='store_true')
    a=parser.parse_args(); c=vars(a)
    if a.command=='history': print(json.dumps(registry(),ensure_ascii=False,indent=2)); return
    if a.command in ('produce','plan'):
        if not math.isfinite(a.minutes) or a.minutes<=0 or not 0<=a.reference_ratio<=1 or not 0<=a.dissolve<=10: parser.error('Invalid production settings')
        if a.selection=='manual' and not a.song: parser.error('Manual selection requires --song')
    if a.command=='status':
        if not valid_id(a.job_id): parser.error('Invalid job ID')
        print(json.dumps(read(JOBS/a.job_id/'state.json'),ensure_ascii=False,indent=2)); return
    stages=UPDATE if a.command=='update' else ((UPDATE if c.get('update_library') else [])+ (PRODUCE[:2] if c.get('selection_only') else PRODUCE))
    if a.command=='produce-locked':
        if not 0<=a.dissolve<=10: parser.error('Invalid dissolve')
        stages=['locked']+PRODUCE[3:]
    if a.command=='plan': print(json.dumps({'configuration':c,'stages':stages,'previous_song_count':len(previous_ids(a.playlist))},ensure_ascii=False,indent=2)); return
    JOBS.mkdir(exist_ok=True)
    with (JOBS/'.lock').open('a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: parser.error('Another manager is running')
        if a.command=='import': print('Registered:',register(a.publication_record)); return
        if a.command=='organize':
            for entry in list(registry().values()):
                result=output_organizer.organize(sys.modules[__name__],entry['publication'],a.dry_run)
                print(json.dumps(result,ensure_ascii=False,indent=2) if a.dry_run else str(result))
            return
        if a.command=='resume':
            if not valid_id(a.job_id): parser.error('Invalid job ID')
            job=JOBS/a.job_id
        else:
            job=JOBS/uuid.uuid4().hex; job.mkdir(); save(job/'configuration.json',c); save(job/'state.json',{'job_id':job.name,'stages':dict.fromkeys(stages,'PENDING'),'outputs':{},'created_at':now()})
        print('JOB ID:',job.name,flush=True); execute(job)
    # Cleanup obtains its own manager lock: do not call inside the production lock.
    try:
        from post_production_cleanup import run as post_cleanup
        post_cleanup(sys.modules[__name__], job)
    except Exception as e:
        print('POST-PRODUCTION CLEANUP WARNING:', str(e), flush=True)

def valid_id(s): return len(s)==32 and all(c in '0123456789abcdef' for c in s)

if __name__=='__main__':
    try: main()
    except KeyboardInterrupt: sys.exit(130)
    except Exception as e: sys.exit(f'Error: {e}')
