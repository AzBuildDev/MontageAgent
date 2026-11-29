"""Generated-media / real source scanner. This is NOT Retrieval v2 inference."""
import argparse, hashlib, json, os
from pathlib import Path
from scripts.native_video_pipeline import _discover_videos, ffprobe

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--media',required=True)
    p.add_argument('--output',required=True)
    a=p.parse_args()
    root=Path(a.media).resolve(strict=True)
    out=Path(a.output).resolve()
    if out.exists(): raise FileExistsError('Output already exists')
    rows=[]
    for f in _discover_videos(root,max_videos=None,max_discovered_videos=100):
        before=hashlib.sha256(f.read_bytes()).hexdigest()
        probe=ffprobe(f)
        after=hashlib.sha256(f.read_bytes()).hexdigest()
        if before != after: raise RuntimeError('Source changed during scan')
        rows.append({'relative_path':f.relative_to(root).as_posix(),'sha256_before':before,'sha256_after':after,'bytes':f.stat().st_size,'probe':probe})
    out.parent.mkdir(parents=True,exist_ok=True)
    with out.open('x',encoding='utf8') as h:
        json.dump({'scope':'real discovery and video probe only; no SQLite index or model inference','video_count':len(rows),'source_unchanged':True,'videos':rows},h,ensure_ascii=False,indent=2)
    readback=json.loads(out.read_text(encoding='utf8'))
    assert readback['video_count']==len(rows) and len(readback['videos'])==len(rows)
    print(json.dumps({'video_count':len(rows),'source_unchanged':True,'output_readback':True,'retrieval_v2':False}))
if __name__=='__main__': main()
