#!/usr/bin/env python3
"""Read-only static analysis of Studio production Python files; Python 3.10+."""
from collections import defaultdict
import math
import argparse, ast, csv, hashlib, json, platform, statistics, tokenize, io, zipfile
from pathlib import Path, PurePosixPath

def stats(values):
    return dict(count=len(values), mean=statistics.mean(values), median=statistics.median(values), q3=statistics.quantiles(values,n=4,method='inclusive')[2] if len(values)>1 else values[0], min=min(values), max=max(values)) if values else dict(count=0)

def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('source',type=Path); p.add_argument('--out',type=Path,required=True); p.add_argument('--coupling-only',action='store_true'); a=p.parse_args()
    if not a.coupling_only:
        import radon
        from radon.complexity import cc_visit, add_inner_blocks
        from radon.metrics import mi_visit, mi_rank, h_visit
        from radon.raw import analyze
    if a.source.is_file():
        with zipfile.ZipFile(a.source) as z:
            raw={n:z.read(n) for n in z.namelist() if n.endswith('.py')}
    else:
        raw={str(f.relative_to(a.source)):f.read_bytes() for f in [a.source/'studio.py',*sorted((a.source/'modules').rglob('*.py'))] if f.is_file()}
    def eligible(n):
        q=PurePosixPath(n); return (n=='studio.py' or q.parts[0]=='modules') and not any('backup' in s.lower() or s in ('tests','__pycache__') for s in q.parts)
    files={n:b for n,b in sorted(raw.items()) if eligible(n)}
    if 'studio.py' not in files or not any(n.startswith('modules/') for n in files): raise ValueError('Missing studio.py or modules')
    aliases={}
    for n in files:
        name=n[:-3].replace('/','.'); aliases[name]=n
        if name.startswith('modules.'): aliases[name[8:]]=n
    hv=[]; hd=[]; fl=[]; cm=[]; windows=defaultdict(list); token_counts={}; cc=[]; mi=[]; mc=[]; edges=[]; manifest=[]
    for n,b in files.items():
        encoding=tokenize.detect_encoding(io.BytesIO(b).readline)[0]; s=b.decode(encoding); tree=ast.parse(s,filename=n)
        manifest.append(dict(file=n,sha256=hashlib.sha256(b).hexdigest()))
        deps=set()
        for node in ast.walk(tree):
            candidates=[]
            if isinstance(node,ast.Import): candidates=[x.name for x in node.names]
            elif isinstance(node,ast.ImportFrom):
                base=node.module or ''
                if node.level:
                    parts=n[:-3].split('/')[:-1]; parts=parts[:len(parts)-node.level+1]; base='.'.join(parts+([base] if base else []))
                candidates=[base]+[('.'.join(filter(None,[base,x.name]))) for x in node.names]
            for name in candidates:
                if name in aliases and aliases[name]!=n: deps.add(aliases[name])
        mc.append(dict(file=n,fan_out=len(deps))); edges.extend(dict(source=n,target=d) for d in sorted(deps))
        if not a.coupling_only:
            h=h_visit(s).total; hv.append(dict(file=n,volume=h.volume)); hd.append(dict(file=n,difficulty=h.difficulty))
            r=analyze(s); cm.append(dict(file=n,sloc=r.sloc,comments=r.comments))
            # Count physical lines occupied by non-comment, non-layout tokens.
            # Multiline strings count on every nonblank physical line they occupy.
            lines=s.splitlines(); code_lines=set()
            for t in tokenize.generate_tokens(io.StringIO(s).readline):
                if t.type not in (tokenize.COMMENT,tokenize.NL,tokenize.NEWLINE,tokenize.INDENT,tokenize.DEDENT,tokenize.ENDMARKER):
                    code_lines.update(i for i in range(t.start[0],t.end[0]+1) if i<=len(lines) and lines[i-1].strip())
            for fn in ast.walk(tree):
                if isinstance(fn,(ast.FunctionDef,ast.AsyncFunctionDef)):
                    fl.append(dict(file=n,name=fn.name,line=fn.lineno,length=sum(i in code_lines for i in range(fn.lineno,fn.end_lineno+1))))
            toks=[(t.type,t.string) for t in tokenize.generate_tokens(io.StringIO(s).readline) if t.type not in (tokenize.COMMENT,tokenize.NL,tokenize.NEWLINE,tokenize.INDENT,tokenize.DEDENT,tokenize.ENDMARKER)]
            token_counts[n]=len(toks)
            for i in range(len(toks)-49): windows[tuple(toks[i:i+50])].append((n,i))
        if not a.coupling_only:
            for block in add_inner_blocks(cc_visit(s)):
                if type(block).__name__=='Function': cc.append(dict(file=n,name=block.fullname,line=block.lineno,cc=block.complexity))
            value=mi_visit(s,True); mi.append(dict(file=n,mi=value,rank=mi_rank(value)))
    summary=dict(analyzer_version='9-FL-1',python=platform.python_version(),radon=None if a.coupling_only else radon.__version__,files=len(files),module_coupling=stats([r['fan_out'] for r in mc]),edges=len(edges))
    if not a.coupling_only:
        summary['cyclomatic_complexity']=stats([r['cc'] for r in cc]); summary['cyclomatic_complexity']['fraction_above_10']=sum(r['cc']>10 for r in cc)/len(cc) if cc else None
        summary['maintainability_index']=stats([r['mi'] for r in mi]); summary['maintainability_index']['ranks']={k:sum(r['rank']==k for r in mi) for k in 'ABC'}
    if not a.coupling_only:
        adj={n:set() for n in files}
        for e in edges: adj[e['source']].add(e['target'])
        def cyclic(n):
            seen=set(); todo=list(adj[n])
            while todo:
                x=todo.pop()
                if x==n: return True
                if x not in seen: seen.add(x); todo.extend(adj[x]-seen)
            return False
        dc=[dict(file=n,cyclic=int(cyclic(n))) for n in files]
        covered=defaultdict(set)
        for occurrences in windows.values():
            if len({n for n,i in occurrences})>1:
                for n,i in occurrences: covered[n].update(range(i,i+50))
        cd=[dict(file=n,tokens=v,duplicated_tokens=len(covered[n])) for n,v in token_counts.items()]
        ratio=lambda a,b:a/b if b else None
        inv=lambda v,k:1/(1+v/k) if v is not None else None
        for key,rows,col in [('halstead_volume',hv,'volume'),('halstead_difficulty',hd,'difficulty'),('function_length',fl,'length')]: summary[key]=stats([r[col] for r in rows])
        summary['function_length']['fraction_at_most']={str(k):ratio(sum(r['length']<=k for r in fl),len(fl)) for k in (30,50,100)}
        dup=ratio(sum(r['duplicated_tokens'] for r in cd),sum(token_counts.values())); cyc=ratio(sum(r['cyclic'] for r in dc),len(dc)); comment=ratio(sum(r['comments'] for r in cm),sum(r['comments']+r['sloc'] for r in cm))
        summary.update(code_duplication=dup,dependency_cycles=cyc,comment_density=comment)
        summary['normalized']={'CC':1-summary['cyclomatic_complexity']['fraction_above_10'] if cc else None,'MI':ratio(sum(r['rank']=='A' for r in mi),len(mi)),'MC':1-len(edges)/(len(files)*(len(files)-1)) if len(files)>1 else None,'HV':inv(summary['halstead_volume'].get('median'),1000),'HD':inv(summary['halstead_difficulty'].get('median'),10),'FL':ratio(sum(r['length']<=50 for r in fl),len(fl)),'CD':1-dup if dup is not None else None,'DC':1-cyc if cyc is not None else None,'CMD':comment}
    a.out.mkdir(parents=True,exist_ok=False)
    for name,rows,fields in [('module_coupling',mc,['file','fan_out']),('module_dependencies',edges,['source','target']),('cyclomatic_complexity',cc,['file','name','line','cc']),('maintainability_index',mi,['file','mi','rank'])]:
        if a.coupling_only and name in ('cyclomatic_complexity','maintainability_index'): continue
        with (a.out/(name+'.csv')).open('w',newline='') as f: w=csv.DictWriter(f,fieldnames=fields); w.writeheader(); w.writerows(rows)
    if not a.coupling_only:
        for name,rows,fields in [('halstead_volume',hv,['file','volume']),('halstead_difficulty',hd,['file','difficulty']),('function_length',fl,['file','name','line','length']),('code_duplication',cd,['file','tokens','duplicated_tokens']),('dependency_cycles',dc,['file','cyclic']),('comment_density',cm,['file','sloc','comments'])]:
            with (a.out/(name+'.csv')).open('w',newline='') as f: w=csv.DictWriter(f,fieldnames=fields); w.writeheader(); w.writerows(rows)
    for name,obj in [('maintainability_summary',summary),('analysis_manifest',dict(included=manifest,excluded=sorted(set(raw)-set(files)),scope='studio.py and modules Python files excluding backup names and test/cache directories',quartile='inclusive linear interpolation',coupling='distinct internal static import targets including local imports; excludes self; dynamic imports and subprocess links not measured'))]:
        (a.out/(name+'.json')).write_text(json.dumps(obj,indent=2)+'\n')
    (a.out/'maintainability_report.txt').write_text(json.dumps(summary,indent=2)+'\n'); print(json.dumps(summary,indent=2))
if __name__=='__main__': main()
