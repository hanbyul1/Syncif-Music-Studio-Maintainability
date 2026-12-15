"""Shared WAV-first, studio-first-within-format source selection."""
import re
import unicodedata

def eligible(path):
    stem=unicodedata.normalize('NFC',path.stem).casefold()
    return not re.search(r'(?:^|[\s_-])(?:old|demo|draft|backup)(?:$|[\s_-])',stem)

def rank(path):
    stat=path.stat()
    created=getattr(stat,'st_birthtime',stat.st_mtime)
    name=unicodedata.normalize('NFC',path.stem).casefold()
    studio=bool(re.search(r'(?:^|[\s_-])studio(?:$|[\s_-])',name))
    return (path.suffix.casefold()!='.wav',not studio,-created,-stat.st_mtime_ns,unicodedata.normalize('NFC',path.name).casefold(),path.name)

def choose(paths):
    candidates=[p for p in paths if p.suffix.casefold() in {'.wav','.mp3'} and eligible(p)]
    return min(candidates,key=rank) if candidates else None
