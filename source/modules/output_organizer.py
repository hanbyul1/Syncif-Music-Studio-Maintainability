"""Create verified, title-named delivery bundles without changing checkpoints."""
import json
import re
import shutil
import tempfile
import unicodedata
from pathlib import Path

VERSION = '1.0.0'


def safe_title(title):
    name = unicodedata.normalize('NFC', title).replace('—', '-').replace('–', '-')
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip(' .')
    if not name: raise ValueError('Empty output title')
    return name[:100].rstrip(' .')


def organize(manager, publication, dry_run=False):
    p = Path(publication).resolve()
    r = manager.read(p)
    vpath = Path(r['video_record_path']).resolve()
    v = manager.read(vpath)
    apath = Path(v['audio_production_record']).resolve()
    a = manager.read(apath)
    key = r['video_production_id']
    if v['production_id'] != key or a['production_id'] != r['audio_production_id'] or v['audio_production_id'] != a['production_id']:
        raise ValueError('Production ID mismatch')
    if not (r['title'] == v['title'] == a['title']): raise ValueError('Title mismatch')
    for path, expected in [(vpath,r['video_record_sha256']), (apath,v['audio_production_record_sha256']), (Path(r['video_path']),r['video_sha256']), (Path(a['manifest_path']),a['manifest_sha256']), (Path(a['adaptive_report_path']),a['adaptive_report_sha256'])]:
        if manager.digest(path) != expected: raise ValueError('Source hash mismatch: '+str(path))
    if Path(v['video_path']).resolve() != Path(r['video_path']).resolve() or Path(v['master_audio_path']).resolve() != Path(a['master_path']).resolve(): raise ValueError('Media path mismatch')
    manifest = manager.read(a['manifest_path'])
    if [t['song_id'] for t in manifest['tracks']] != [t['song_id'] for t in r['tracks']]: raise ValueError('Track mismatch')
    for name, info in r['files'].items():
        if Path(name).name != name or manager.digest(p.parent/name) != info['sha256']: raise ValueError('Publication hash mismatch: '+name)
    root = manager.ROOT/'outputs'
    name = safe_title(r['title'])
    dest = root/name
    # Never overwrite an unrelated production, including case-insensitive collisions.
    i = 1
    while dest.exists():
        existing = dest/'publication/publication_record.json'
        if existing.is_file() and manager.read(existing).get('video_production_id') == key:
            if dry_run: return {'title':r['title'],'destination':str(dest),'already_organized':True}
            manager.register(existing)
            return existing
        i += 1
        dest = root/f'{name} ({i})'
    media = {name+'.mp4':Path(r['video_path']),name+'.wav':Path(a['master_path']),name+'.mp3':Path(a['mp3_path'])}
    for src in media.values():
        if not src.is_file() or not src.stat().st_size: raise ValueError('Missing media: '+str(src))
    size = sum(x.stat().st_size for x in media.values()) + sum((p.parent/n).stat().st_size for n in r['files'])
    plan = {'title':r['title'],'destination':str(dest),'copy_bytes':size,'originals_retained':True,'production_id':key}
    if dry_run: return plan
    if shutil.disk_usage(root).free < size + 10*1024**3: raise ValueError('Insufficient free disk including 10 GiB reserve')
    temp = Path(tempfile.mkdtemp(prefix='.organizing-',dir=root))
    try:
        for filename, src in media.items():
            target = temp/filename
            shutil.copy2(src,target)
            if manager.digest(src) != manager.digest(target): raise ValueError('Copy hash mismatch: '+filename)
        pub = temp/'publication'; pub.mkdir()
        for filename, info in r['files'].items():
            shutil.copy2(p.parent/filename,pub/filename)
            if manager.digest(pub/filename) != info['sha256']: raise ValueError('Copy hash mismatch: '+filename)
        a.update(master_path=str(dest/(name+'.wav')),mp3_path=str(dest/(name+'.mp3')))
        manager.save(temp/'audio_production_record.json',a)
        v.update(audio_production_record=str(dest/'audio_production_record.json'),audio_production_record_sha256=manager.digest(temp/'audio_production_record.json'),master_audio_path=a['master_path'],video_path=str(dest/(name+'.mp4')))
        manager.save(temp/'video_production_record.json',v)
        r.update(video_record_path=str(dest/'video_production_record.json'),video_record_sha256=manager.digest(temp/'video_production_record.json'),video_path=v['video_path'])
        manager.save(pub/'publication_record.json',r)
        if dest.exists(): raise FileExistsError(dest)
        temp.rename(dest)
    finally:
        if temp.exists(): shutil.rmtree(temp)
    result = dest/'publication/publication_record.json'
    manager.register(result)
    return result
