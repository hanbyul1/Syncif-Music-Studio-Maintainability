"""Phase 9.1: explicit cleanup of redundant renderer media and disposable previews.
Never deletes organized deliveries, archive files, or production records.
"""
import argparse
import json
import re
import shutil
import uuid
from contextlib import ExitStack
from pathlib import Path
import storage_manager as sm
from youtube_auth import atomic, lock

ROOT = sm.ROOT
VERSION = '1.0.0'
MEDIA = {'.mp4', '.wav', '.mp3'}


def output_root():
    p = ROOT / 'outputs'
    if p.resolve() != p or not p.is_dir():
        raise ValueError('Unsafe outputs directory')
    return p


def raw_path(path, mode, kind):
    p = Path(path)
    root = output_root()
    prefix = (r'syncif_video_' if kind == 'video' else r'gentle_flow_(?:v2_(?:adaptive|fixed|trimmed-fixed)_)?')
    if p.parent.parent != root or not re.fullmatch(prefix + mode + r'_[0-9a-f]{8}', p.parent.name):
        raise ValueError('Not an eligible renderer output: ' + str(p))
    if p.parent.resolve() != p.parent or p.is_symlink() or p.suffix.lower() not in MEDIA or p.stem != p.parent.name:
        raise ValueError('Unsafe renderer file: ' + str(p))
    return p


def unfinished_references():
    """Conservative: block paths mentioned by any non-completed job."""
    refs = []
    for p in (ROOT/'jobs').glob('*/state.json'):
        state = sm.read(p)
        if not state.get('stages') or any(v != 'COMPLETED' for v in state['stages'].values()):
            refs.append(json.dumps(state, ensure_ascii=False))
            config = p.parent/'configuration.json'
            if config.exists(): refs.append(json.dumps(sm.read(config), ensure_ascii=False))
    return '\n'.join(refs)


def file_candidate(p, title, kind, pid=None, retained=None, expected=None, mount=None):
    sm.regular(p)
    return dict(id=str(p.relative_to(output_root())), path=str(p), title=title, kind=kind,
                production_id=pid, bytes=p.stat().st_size, signature=list(sm.signature(p)),
                retained=str(retained) if retained else None, expected_sha256=expected,
                archive=mount is not None, status='verification_required' if retained else 'optional_preview')


def scan():
    root = output_root(); rows = []; skipped = []; protected = unfinished_references()
    registered = sm.manager.registry()
    # Protect media of every registered production, including legacy registrations.
    for entry in registered.values():
        pr = sm.read(sm.regular(Path(entry['publication'])))
        vr = sm.read(sm.regular(Path(pr['video_record_path'])))
        ar = sm.read(sm.regular(Path(vr['audio_production_record'])))
        protected += '\n' + '\n'.join(str(Path(x).parent) for x in (pr['video_path'], ar['master_path'], ar['mp3_path']))
    for folder in sorted(root.iterdir()):
        if not folder.is_dir() or folder.is_symlink(): continue
        if not re.fullmatch(r'syncif_video_master_[0-9a-f]{8}',folder.name): continue
        try:
            pub = sm.regular(folder/'publication/publication_record.json'); r = sm.read(pub)
            pid = r['video_production_id']
            if pid not in registered: raise ValueError('Not registered')
            vp = sm.regular(Path(r['video_record_path'])); v = sm.read(vp)
            ap = sm.regular(Path(v['audio_production_record'])); a = sm.read(ap)
            if vp.parent != folder or v.get('mode') != 'master' or a.get('mode') != 'master' or v['video_path'] != r['video_path'] or v['master_audio_path'] != a['master_path'] or v['production_id'] != pid or a['production_id'] != r['audio_production_id'] or v['audio_production_id'] != a['production_id']:
                raise ValueError('Original record identity mismatch')
            if sm.hash_file(vp) != r['video_record_sha256'] or sm.hash_file(ap) != v['audio_production_record_sha256']:
                raise ValueError('Original record hash mismatch')
            base, final, media, _ = sm.bundle(pid)
            if final['audio_production_id'] != a['production_id'] or final['video_sha256'] != r['video_sha256']:
                raise ValueError('Organized record identity mismatch')
            for src, kind in [(r['video_path'],'video'),(a['master_path'],'audio'),(a['mp3_path'],'audio')]:
                p = raw_path(src,'master',kind)
                if p.parent != (folder if kind=='video' else ap.parent): raise ValueError('Renderer record path mismatch')
                if not p.exists(): continue
                if str(p.parent) in protected: raise ValueError('Referenced by unfinished job')
                local = next(x for x in media if x.suffix == p.suffix)
                expected = r['video_sha256'] if p.suffix == '.mp4' else None
                retained = local; mount = None
                if not local.is_file():
                    mount = sm.connection(); dest = sm.target_dir(pid,base)
                    manifest = sm.read(sm.regular(dest/'archive_manifest.json'))
                    if manifest['production_id'] != pid or manifest['version'] != sm.VERSION: raise ValueError('Archive manifest mismatch')
                    info = manifest['files'][local.name]
                    if expected and expected != info['sha256']: raise ValueError('Archive video hash mismatch')
                    expected = info['sha256']; retained = dest/local.name
                sm.regular(retained)
                if p.stat().st_size != retained.stat().st_size: raise ValueError('Retained file size mismatch')
                if p.stat().st_size == 0: raise ValueError('Empty media')
                if sm.signature(p)[:2] == sm.signature(retained)[:2]: raise ValueError('Hard-linked copy; no guaranteed space saving')
                rows.append(file_candidate(p,r['title'],'duplicate',pid,retained,expected,mount))
        except (OSError,ValueError,KeyError,StopIteration) as e:
            skipped.append({'folder':folder.name,'reason':str(e)})
    # Preview output records are retained, only their own media are eligible.
    for folder in sorted(root.iterdir()):
        if not folder.is_dir() or folder.is_symlink() or '_preview_' not in folder.name: continue
        try:
            if str(folder) in protected: raise ValueError('Referenced by unfinished job')
            if (folder/'publication').exists(): raise ValueError('Published output is protected')
            kind = 'video' if folder.name.startswith('syncif_video_') else 'audio'
            record = sm.read(sm.regular(folder/('video_production_record.json' if kind=='video' else 'production_record.json')))
            if record.get('mode') != 'preview': raise ValueError('Not a preview record')
            if any(record.get('production_id') == pid for pid in registered): raise ValueError('Registered output')
            for key in (('video_path',) if kind=='video' else ('master_path','mp3_path')):
                p = raw_path(record[key],'preview',kind)
                if p.parent != folder: raise ValueError('Preview path mismatch')
                if p.exists(): rows.append(file_candidate(p,record['title'],'preview'))
        except (OSError,ValueError,KeyError) as e:
            skipped.append({'folder':folder.name,'reason':str(e)})
    # Never delete a path claimed by more than one production.
    counts = {x['id']:sum(y['id']==x['id'] for y in rows) for x in rows}
    rows = [x for x in rows if counts[x['id']]==1]
    return {'version':VERSION,'candidates':rows,'skipped':skipped,'bytes':sum(x['bytes'] for x in rows)}


def select(report, ids=(), group=None, production_id=None):
    rows=report['candidates']; by_id={r['id']:r for r in rows}
    if group and ids: raise ValueError('Choose explicit IDs or a batch group')
    if group not in (None,'duplicates','previews','all'): raise ValueError('Invalid group')
    if ids:
        if len(set(ids)) != len(ids) or any(i not in by_id for i in ids): raise ValueError('Unknown or duplicate candidate ID')
        chosen=[by_id[i] for i in ids]
    elif group:
        chosen=[r for r in rows if group=='all' or r['kind']=={'duplicates':'duplicate','previews':'preview'}[group]]
    else: raise ValueError('No selection')
    if production_id: chosen=[r for r in chosen if r['production_id']==production_id]
    return chosen


def execute(selected, confirm=False):
    if not confirm or not selected: raise ValueError('Explicit confirmation and selection required')
    with ExitStack() as stack:
        for p in [ROOT/'jobs/.lock',ROOT/'database/youtube_uploads/.upload.lock',sm.HISTORY/'.lock',ROOT/'database/cleanup_history/.lock']:
            stack.enter_context(lock(p))
        fresh={r['id']:r for r in scan()['candidates']}
        if len({r['id'] for r in selected})!=len(selected) or any(fresh.get(r['id'])!=r for r in selected):
            raise ValueError('Selection changed; scan again')
        job=ROOT/'database/cleanup_history'/(uuid.uuid4().hex+'.json')
        result={'version':VERSION,'state':'verifying','started_at':sm.now(),'selected':selected,'removed':[],'logical_bytes_removed':0}
        atomic(job,result)
        try:
            # Verify the entire batch before deleting anything.
            verified=[]
            for i,r in enumerate(selected,1):
                p=Path(r['path']); sm.regular(p)
                if list(sm.signature(p))!=r['signature']: raise ValueError('Candidate changed')
                if r['kind']=='duplicate':
                    mount=sm.connection() if r['archive'] else None
                    q=Path(r['retained']); sig=sm.signature(sm.regular(q))
                    h=sm.tracked_hash(p,'Checking redundant media',i,len(selected))
                    if sm.tracked_hash(q,'Checking retained media',i,len(selected))!=h or (r['expected_sha256'] and h!=r['expected_sha256']): raise ValueError('Checksum mismatch: '+str(p))
                    if mount: sm.guard(mount)
                    verified.append((r,q,sig,mount))
                else: verified.append((r,None,None,None))
            result['state']='removing'; atomic(job,result)
            for i,(r,q,sig,mount) in enumerate(verified,1):
                p=sm.regular(Path(r['path']))
                if mount: sm.guard(mount)
                if list(sm.signature(p))!=r['signature'] or (q and sm.signature(sm.regular(q))!=sig): raise ValueError('Verified file changed before removal')
                result['pending_removal']=r['path']; atomic(job,result)
                p.unlink(); result['removed'].append(r['id']); result['logical_bytes_removed']+=r['bytes']; result.pop('pending_removal'); atomic(job,result)
                print(f'CLEANUP {i}/{len(selected)}: {r["id"]}',flush=True)
            result['state']='completed'
        except BaseException as e:
            result.update(state='failed',error=str(e)); raise
        finally:
            result['finished_at']=sm.now(); atomic(job,result)
        return result


def main():
    p=argparse.ArgumentParser(); p.add_argument('action',choices=['scan','clean','history']); p.add_argument('--id',action='append',default=[]); p.add_argument('--group',choices=['duplicates','previews','all']); p.add_argument('--production-id'); p.add_argument('--confirm-cleanup',action='store_true'); a=p.parse_args()
    if a.action=='history': result=[sm.read(x) for x in sorted((ROOT/'database/cleanup_history').glob('*.json'))]
    else:
        report=scan()
        if a.action=='scan': result=report
        else:
            chosen=select(report,a.id,a.group,a.production_id)
            result=execute(chosen,True) if a.confirm_cleanup else {'dry_run':True,'selected':chosen,'bytes':sum(r['bytes'] for r in chosen)}
    print(json.dumps(result,ensure_ascii=False,indent=2))

if __name__=='__main__': main()
