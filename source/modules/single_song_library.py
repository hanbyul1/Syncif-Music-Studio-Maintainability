"""Read-only discovery for single-song production; independent of volume registry."""
from audio_selection import choose
import json
import re
import unicodedata
from pathlib import Path

RULES = {'wav':'wav','mp3':'mp3','cover':'cover3000x3000png','video':'youtube1920x1080png','reel':'reel1080x1920png','creation':'creationrecordtxt','lyrics':'lyricstxt','description':'youtubedescriptiontxt'}

def canonical(s):
    return re.sub(r'[\W_]+','',unicodedata.normalize('NFC',s).casefold())

def inspect(folder):
    folder=Path(folder)
    if folder.is_symlink() or not folder.is_dir(): raise ValueError('Not a regular song folder')
    title=canonical(folder.name)
    files=[p for p in folder.iterdir() if not p.is_symlink() and p.is_file() and not p.name.startswith('.')]
    selected={}; issues=[]
    for role,suffix in RULES.items():
        if role in {'wav', 'mp3'}:
            chosen = choose(p for p in files if p.suffix.casefold() == '.' + role)
            matches = [chosen] if chosen else []
        elif role == 'description':
            matches = sorted((p for p in files if p.suffix.casefold() == '.txt'
                              and 'youtube' in canonical(p.stem)
                              and 'description' in canonical(p.stem)),
                             key=lambda p: (p.name.casefold(), p.name))
        else:
            matches=[p for p in files if canonical(p.name)==title+suffix]
        if len(matches)==1: selected[role]=matches[0]
        elif len(matches)>1: issues.append('Ambiguous '+role+': '+', '.join(p.name for p in matches))
    return {'title':folder.name,'folder':folder,'files':selected,'issues':issues,'video_ready':bool(('wav' in selected or 'mp3' in selected) and 'video' in selected),'short_ready':bool(('wav' in selected or 'mp3' in selected) and 'reel' in selected)}

def scan(root):
    root=Path(root).expanduser()
    if not root.is_dir(): raise ValueError('Suno library folder unavailable: '+str(root))
    rows=[]
    for folder in sorted(root.iterdir(),key=lambda p:p.name.casefold()):
        if folder.is_symlink() or not folder.is_dir() or folder.name.startswith('.') or canonical(folder.name) in {'background','channelbranding'}: continue
        row=inspect(folder)
        if row['files'] or row['issues']: rows.append(row)
    return rows

def configured_root(project):
    return Path(json.loads((Path(project)/'config/settings.json').read_text(encoding='utf-8'))['library']['root']).expanduser()
