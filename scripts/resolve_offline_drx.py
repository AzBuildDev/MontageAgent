"""Closed local codec calls; never start a community MCP server."""
import asyncio
import json
from pathlib import Path
import shutil
import subprocess


async def offline_drx(action, args):
    if action not in {'parse','merge','author_hdr_candidate','author_managed_hdr_candidate','author_managed_hdr_creative','verify_hdr_candidate'} or type(args) is not dict:
        raise ValueError('unsupported local DRX operation')
    if action=='verify_hdr_candidate' and set(args)!={'basePath','drxPath'}:
        raise ValueError('HDR tool verification requires its exact two DRX paths')
    for key in ('drxPath','basePath'):
        if key in args:
            source=Path(args[key])
            if source.is_symlink() or not source.is_file() or source.stat().st_size>16*1024*1024:
                raise ValueError('invalid or oversized local DRX input')
    if action=='author_hdr_candidate' and (set(args)!={'baseContent','profile','outputPath'}
            or not isinstance(args['baseContent'],str) or not 0<len(args['baseContent'].encode())<=128*1024
            or args['profile'] not in {'sony_sgamut3cine_slog3','tagged_rec709'}
            or not isinstance(args['outputPath'],str) or not Path(args['outputPath']).is_absolute()):
        raise ValueError('invalid local HDR candidate inputs')
    if action=='author_managed_hdr_candidate' and (set(args)!={'profile','outputPath'}
            or args['profile'] not in {'sony_sgamut3cine_slog3','rec709_display','rec709_scene',
                                      'sony_peak_revision','sony_exposure_revision'}
            or not isinstance(args['outputPath'],str) or not Path(args['outputPath']).is_absolute()):
        raise ValueError('invalid local managed HDR candidate inputs')
    if action=='author_managed_hdr_creative' and (set(args)!={'profile','outputPath','nodes'}
            or args['profile'] not in {'sony_sgamut3cine_slog3','sony_peak_revision','sony_exposure_revision','rec709_scene'}
            or type(args['nodes']) is not list or len(args['nodes'])!=2
            or not isinstance(args['outputPath'],str) or not Path(args['outputPath']).is_absolute()):
        raise ValueError('Invalid managed HDR creative codec input')
    if action in {'merge','author_hdr_candidate','author_managed_hdr_candidate','author_managed_hdr_creative'} and args.get('outputPath'):
        target=Path(args['outputPath'])
        if target.exists() or target.is_symlink():
            raise ValueError('local DRX output already exists')
    payload=json.dumps({'action':action,'args':args},allow_nan=False).encode()
    if len(payload)>1024*1024: raise ValueError('local DRX request exceeds bound')
    node=shutil.which('node')
    if node is None: raise ValueError('local DRX runtime is unavailable')
    def execute():
        result=subprocess.run([node,str(Path(__file__).with_suffix('.mjs'))],input=payload,
            capture_output=True,timeout=30,check=False)
        if result.returncode or len(result.stdout)>32*1024*1024:
            raise ValueError('local DRX codec failed; no native operation was retried')
        value=json.loads(result.stdout)
        if not isinstance(value,dict): raise ValueError('invalid local DRX result')
        return value
    return await asyncio.to_thread(execute)
