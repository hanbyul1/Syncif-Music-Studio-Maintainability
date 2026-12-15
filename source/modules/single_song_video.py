"""Independent full-song renderer. Adds verified MP4 files without overwriting source assets."""
import json, subprocess, time, uuid, hashlib, sys
from pathlib import Path
from single_song_library import inspect, configured_root

def probe(path):
    return json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-show_format','-of','json',str(path)]))

def duration(p):
    return float(p['format']['duration'])

def digest(p):
    with p.open('rb') as f: return hashlib.file_digest(f,'sha256').hexdigest() if hasattr(hashlib,'file_digest') else _digest(f)

def _digest(f):
    h=hashlib.sha256()
    for chunk in iter(lambda:f.read(1024*1024),b''): h.update(chunk)
    return h.hexdigest()

def prepare(project, folder, short=False):
    library=configured_root(project).resolve(); folder=Path(folder)
    if folder.is_symlink() or folder.resolve().parent!=library: raise ValueError('Invalid source folder')
    row=inspect(folder); f=row['files']; audio=f.get('wav') or f.get('mp3'); img=f.get('reel' if short else 'video')
    if not audio or not img: raise ValueError('Missing full video assets')
    a=probe(audio); v=probe(img); s=next(x for x in v['streams'] if x['codec_type']=='video')
    if (s['width'],s['height'])!=((1080,1920) if short else (1920,1080)): raise ValueError('Incorrect image dimensions')
    if not any(x['codec_type']=='audio' for x in a['streams']): raise ValueError('No audio stream')
    d=duration(a)
    if not 0<d<86400: raise ValueError('Invalid audio duration')
    return audio,img,d

def encoding_options(encoder):
    if encoder == 'libx264':
        return ['-preset','slow','-crf','18','-tune','stillimage']
    if encoder == 'h264_videotoolbox':
        return ['-b:v','6M']
    raise ValueError('Unsupported encoder')


def render(project, folder, encoder='libx264', progress=lambda p,e:None, *, short=False, offset=0, fade_in=0, fade_out=0):
    if encoder not in ('libx264','h264_videotoolbox'): raise ValueError('Unsupported encoder')
    audio,img,total=prepare(project,folder,short)
    d=30.0 if short else total
    if not (0<=offset<=total-d+1e-6 and 0<=fade_in<=5 and 0<=fade_out<=5): raise ValueError('Invalid clip range or fade')
    if not short and (offset or fade_in or fade_out): raise ValueError('Full video must remain unchanged')
    from single_song_outputs import new_run, replace_video
    run=new_run(project,Path(folder).name,'short' if short else 'full'); out=run/(Path(folder).name+(' - Short.mp4' if short else ' - YouTube.mp4')); temp=run/'render.partial.mp4'
    record={'production_id':run.name.split('-',1)[1],'state':'running','title':Path(folder).name,'audio':str(audio),'image':str(img),'encoder':encoder,'duration':d,'kind':'short' if short else 'full','offset':offset,'fade_in':fade_in,'fade_out':fade_out}
    def save(): (run/'production.json').write_text(json.dumps(record,indent=2,ensure_ascii=False))
    save(); start=time.monotonic()
    try:
        hashes={str(p):digest(p) for p in (audio,img)}
        opts=encoding_options(encoder)
        cmd=['ffmpeg','-nostdin','-n','-v','error','-loop','1','-framerate','30','-i',str(img),'-ss',str(offset),'-i',str(audio),'-map','0:v:0','-map','1:a:0','-c:v',encoder,*opts,'-pix_fmt','yuv420p','-c:a','aac','-b:a','320k',*fade_args(d,fade_in,fade_out),'-t',str(d),'-movflags','+faststart','-progress','pipe:1','-nostats',str(temp)]
        with (run/'ffmpeg.log').open('w') as log:
            with subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=log,text=True) as proc:
                try:
                    for line in proc.stdout:
                        if line.startswith('out_time_us='):
                            try: p=max(0,min(.99,int(line.split('=')[1])/1e6/d))
                            except ValueError: continue
                            progress(p,(time.monotonic()-start)*(1-p)/p if p else None)
                    if proc.wait(): raise RuntimeError('FFmpeg failed; see '+str(run/'ffmpeg.log'))
                except BaseException:
                    proc.kill(); proc.wait(); raise
        info=probe(temp); v=next(s for s in info['streams'] if s['codec_type']=='video'); a=next(s for s in info['streams'] if s['codec_type']=='audio')
        if (v['width'],v['height'],v['codec_name'],a['codec_name'],v['avg_frame_rate'])!=(*( (1080,1920) if short else (1920,1080)), 'h264','aac','30/1') or any(abs(float(s['duration'])-d)>.15 for s in (v,a)) or abs(duration(info)-d)>.15: raise RuntimeError('Output validation failed')
        subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror','-i',str(temp),'-f','null','-'],check=True)
        if any(digest(Path(p))!=h for p,h in hashes.items()): raise RuntimeError('Source changed during rendering')
        checksum=digest(temp); out=replace_video(project,Path(folder).name,record['kind'],temp,checksum); temp.unlink(); record.update(state='completed',output=str(out),sha256=checksum,source_sha256=hashes,bytes=out.stat().st_size,video_bitrate=int(v.get('bit_rate') or 0),audio_bitrate=int(a.get('bit_rate') or 0),encoding_profile='compact_crf18' if encoder=='libx264' else 'hardware_6m'); save(); progress(1.0,0); return record
    except BaseException as exc:
        record.update(state='failed',error=str(exc)); save(); raise


def fade_args(d, fade_in, fade_out):
    filters=[]
    if fade_in: filters.append(f'afade=t=in:st=0:d={fade_in}')
    if fade_out: filters.append(f'afade=t=out:st={d-fade_out}:d={fade_out}')
    return ['-af',','.join(filters)] if filters else []

def preview(audio, offset, fade_in=0, fade_out=0):
    return subprocess.check_output(['ffmpeg','-nostdin','-v','error','-ss',str(offset),'-i',str(audio),'-t','30',*fade_args(30,fade_in,fade_out),'-vn','-c:a','pcm_s16le','-f','wav','pipe:1'])

def waveform(audio):
    import numpy as np
    raw=subprocess.check_output(['ffmpeg','-nostdin','-v','error','-i',str(audio),'-vn','-ac','1','-ar','1000','-f','f32le','pipe:1'])
    samples=np.frombuffer(raw,dtype='<f4')
    return np.array([np.max(np.abs(x)) for x in np.array_split(samples,min(1000,len(samples)))]) if len(samples) else np.array([])
