"""A local neutral PQ chart to verify the Resolve render and measurement chain."""
import asyncio
import math
from pathlib import Path
import subprocess

from scripts.openmontage_hdr_pq_measurement import pq_eotf
from scripts.openmontage_source_color import _run_json
from scripts.resolve_official_probe import run_hdr_setup_probe, source_sha
from scripts.source_color_receipts import publish_json

LEVELS=(0,1,10,26,100,203,400,600,800,1000,4000,10000)
SDR_SIGNALS=(0,.04,.1,.18,.25,.33,.5,.58,.7,.8,.9,1)
SLOG3_REFLECTANCE=(0,.01,.0225,.045,.09,.18,.36,.72,.90,1.44,5.76,11.52)
SLOG3_HIGHLIGHT_REFLECTANCE=(0,.0225,.045,.09,.18,.36,.90,1.44,2.88,5.76,11.52,18.6)
SLOG3_COLOUR_RAMPS={
    'warm_red': (1,.35,.2),
    'green': (.28,1,.15),
    'blue': (.23,.40,1),
    'magenta': (1,.24,.77),
}
SLOG3_COLOUR_EXPOSURES=(.9,5.76,18.4)
REC2020_LUMA=(.2627,.6780,.0593)
# BT.2390 conversion of linear BT.2020 RGB to CIE XYZ.
REC2020_TO_XYZ=((.636958,.144617,.168881),(.262700,.677998,.059302),(.000000,.028073,1.060985))
REC709_COLOUR_PATCHES=((0,0,0), (1,1,1), (.5,.5,.5), (.75,.15,.15), (.15,.75,.15),
    (.15,.15,.75), (.65,.6,.15), (.65,.15,.6), (.15,.6,.65), (.7,.48,.34), (.24,.37,.59), (.82,.27,.12))
# BT.2087 linear conversion of BT.709 RGB to BT.2020 RGB under D65.
REC709_TO_REC2020=((.6274039,.3292830,.0433131),(.0690973,.9195404,.0113623),(.0163914,.0880133,.8955953))
WIDTH,HEIGHT=1920,1080
RATE='60000/1001'


def pq_code(nits):
    if not 0<=nits<=10000:
        raise ValueError('PQ chart luminance outside the ST.2084 coding range')
    if nits == 0:
        return 0.0
    signal=(nits/10000)**(2610/16384)
    return ((3424/4096+(2413/128)*signal)/(1+(2392/128)*signal))**(2523/32)


def rec709_display_target(input_code):
    """Display-referred chart target, a zero-black BT.1886 approximation."""
    if type(input_code) is not int or not 64<=input_code<=940:
        raise ValueError('Illegal Rec.709 chart code')
    return 203*((input_code-64)/876)**2.4


def rec709_scene_target(input_code):
    """BT.709 inverse camera OETF, scaled to the chosen 203 nit scene white."""
    if type(input_code) is not int or not 0<=input_code<=1023:
        raise ValueError('Illegal full-range Rec.709 scene code')
    return _rec709_scene_light(input_code/1023)


def _rec709_scene_light(signal):
    linear=signal/4.5 if signal<.081 else ((signal+.099)/1.099)**(1/.45)
    return 203*linear


def _resembles_pq_signal_passthrough(patches):
    # Distinguish an unchanged signal interpreted as PQ from a tone mapping
    # that was applied but missed the display target. At black they coincide.
    if len(patches)!=len(SDR_SIGNALS):
        return False
    for patch in patches:
        direct=float(pq_eotf((patch['input_code']-64)/876))
        if abs(patch['rendered_nits']-direct)>max(.02,direct*.015):
            return False
    return True


def slog3_code(reflection):
    """Sony S-Log3 scene-linear reflection to 10-bit code."""
    if not 0<=reflection<=SLOG3_HIGHLIGHT_REFLECTANCE[-1]:
        raise ValueError('S-Log3 trial reflectance is outside the chart range')
    if reflection>=.01125:
        return round(420+261.5*math.log10((reflection+.01)/.19))
    return round(95+reflection*(171.2102946929-95)/.01125)


def _chart_codes(movie,digits,resolution,*,frame_count,rec709=False,slog3=False,colour=False,full_range=False):
    import numpy as np

    width,height=resolution
    streams=_run_json(['ffprobe','-v','error','-select_streams','v:0','-show_entries',
        'stream=width,height,pix_fmt,color_range,color_primaries,color_transfer,color_space,nb_frames',
        '-of','json',str(movie)],timeout=10,max_output=4096)['streams']
    expected={'width':width,'height':height,'pix_fmt':'yuv422p10le' if digits==10 else 'yuv444p12le',
              'color_range':'pc' if full_range else 'tv','color_primaries':'bt709' if rec709 else 'bt2020',
              'color_transfer':'bt709' if rec709 else 'smpte2084',
              'color_space':'bt709' if rec709 else 'bt2020nc','nb_frames':str(frame_count)}
    if slog3:
        # The synthetic log chart deliberately has no standard transfer or
        # primaries tag. Its test-only input encoding lives in the receipt.
        expected.pop('color_transfer')
        expected.pop('color_primaries')
        expected['color_space']='bt709'
    if streams!=[expected]:
        raise ValueError('Calibration clip stream tags or range differ from the expected PQ chart')
    result=subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror','-i',str(movie),'-map','0:v:0',
        '-frames:v','1','-pix_fmt',expected['pix_fmt'],'-f','rawvideo','pipe:1'],
        check=True,capture_output=True,timeout=20)
    pixels=width*height
    raw=np.frombuffer(result.stdout,dtype='<u2')
    if len(raw)!=pixels*(2 if digits==10 else 3):
        raise ValueError('Calibration chart did not decode one bounded frame')
    y=raw[:pixels].reshape(height,width)
    chroma_width=width//2 if digits==10 else width
    cb,cr=raw[pixels:].reshape(2,height,chroma_width)
    scale=1<<(digits-10)
    readings=[]
    for index in range(len(LEVELS)):
        row,column=divmod(index,4)
        center_y,center_x=(2*row+1)*height//6,(2*column+1)*width//8
        def region(image,x):
            return image[center_y-24:center_y+24,x-24:x+24]
        center_cb,center_cr=np.median(region(cb,center_x*chroma_width//width)),np.median(region(cr,center_x*chroma_width//width))
        center_luma=float(np.median(region(y,center_x)))
        if colour:
            readings.append((center_luma/scale, float(center_cb)/scale, float(center_cr)/scale))
        elif max(abs(center_cb-512*scale),abs(center_cr-512*scale))>2*scale:
            raise ValueError('Neutral chart acquired unexpected chroma')
        else:
            readings.append(center_luma)
    return readings


def _limited_yuv(rgb,kr,kb):
    r,g,b=rgb
    y=kr*r+(1-kr-kb)*g+kb*b
    return (round(64+876*y),round(512+448*(b-y)/(1-kb)),round(512+448*(r-y)/(1-kr)))


def _full_yuv(codes,kr,kb):
    r,g,b=codes
    y=kr*r+(1-kr-kb)*g+kb*b
    return (round(y),round(512+(b-y)/(2*(1-kb))),round(512+(r-y)/(2*(1-kr))))


def _decode_limited_yuv(codes,kr,kb,*,full_range=False):
    luma,cb,cr=codes
    scale,black,chroma_scale=(1023,0,511.5) if full_range else (876,64,448)
    y=(luma-black)/scale
    r=y+(cr-512)*(1-kr)/chroma_scale
    b=y+(cb-512)*(1-kb)/chroma_scale
    g=(y-kr*r-kb*b)/(1-kr-kb)
    return tuple(min(1.,max(0.,channel)) for channel in (r,g,b))


def _rec709_colour_target(codes):
    linear=[203*channel**2.4 for channel in _decode_limited_yuv(codes,.2126,.0722)]
    return tuple(sum(value*weight for value,weight in zip(linear,row,strict=True)) for row in REC709_TO_REC2020)


def _slog3_colour_patch(rgb,level,*,full_range=False):
    codes=tuple(slog3_code(c*level) for c in rgb)
    if not full_range:
        return _limited_yuv(tuple((code-64)/876 for code in codes),.2126,.0722)
    return _full_yuv(codes,.2126,.0722)


def _colour_vector(rgb_nits):
    x,y,z=(sum(c*w for c,w in zip(rgb_nits,row,strict=True)) for row in REC2020_TO_XYZ)
    total=x+15*y+3*z
    if total<=0:
        return (0.,0.)
    d65=.3127+15*.3290+3*(1-.3127-.3290)
    return (4*(x/total-.3127/d65),9*(y/total-.3290/d65))


def _hue_delta(a,b):
    if min(math.hypot(*a),math.hypot(*b))<.005:
        return None
    return abs(math.degrees(math.atan2(a[0]*b[1]-a[1]*b[0],a[0]*b[0]+a[1]*b[1])))


def _evaluate_slog3_colour_ramps(rows):
    # Compare against the same hue before highlight compression becomes
    # necessary. Comparing only to already clipped high RGB can penalise a fix.
    hue_tolerance_degrees=5
    distinct=True
    for name in SLOG3_COLOUR_RAMPS:
        ramp=[row for row in rows if row['ramp']==name]
        if [row['peak_scene_reflectance'] for row in ramp]!=list(SLOG3_COLOUR_EXPOSURES):
            raise ValueError('Incomplete S-Log3 chromatic exposure ramp')
        reference=_colour_vector(ramp[0]['control_rgb_nits'])
        for row in ramp:
            for key,field in (('control','control_rgb_nits'),('adjusted','adjusted_rgb_nits')):
                row[key+'_hue_from_ramp_reference_degrees']=_hue_delta(reference,_colour_vector(row[field]))
        distinct=distinct and all(b['luminance_nits']-a['luminance_nits']>=5 for a,b in zip(ramp,ramp[1:]))
    bounded=all(row['peak_channel_nits']<=1000 for row in rows)
    hues=[row['adjusted_hue_from_ramp_reference_degrees'] for row in rows]
    hue_preserved=all(value is not None and value<=hue_tolerance_degrees for value in hues)
    return {'rgb_peak_bounded':bounded,'luminance_steps_distinct':distinct,
            'hue_tolerance_degrees':hue_tolerance_degrees,'hue_within_tolerance':hue_preserved,
            'colour_response_verified':bounded and distinct and hue_preserved}


async def _measure_slog3_colour_render(workspace,source,sha,template):
    from scripts.resolve_official_actions import MANAGED_HDR_INPUT_SPACES

    native=await run_hdr_setup_probe(workspace,source,sha,render_reference=True,
        reference_codec='ProRes4444XQ',calibration_cst=template,managed_profile='sony_sgamut3cine_slog3')
    reference=native['reference_render']
    override=native.get('input_override') or {}
    if (not reference or reference.get('verified_pq_reference') is not True
            or native['parent_restored'] is not True or native['source_sha_preserved'] is not True
            or override.get('accepted') is not True or override.get('after')!=MANAGED_HDR_INPUT_SPACES[source.name]):
        raise ValueError('S-Log3 colour measurement requires the verified input override and diagnostic PQ render')
    output=Path(reference['video_path'])
    codes=await asyncio.to_thread(_chart_codes,output,12,(3840,2160),frame_count=12,colour=True)
    rgb=[tuple(float(pq_eotf(signal)) for signal in _decode_limited_yuv(row,.2627,.0593)) for row in codes]
    artifact={'native_probe_directory':native['directory'],'output_sha256':reference['video_sha256'],
              'output_path':str(output)}
    return rgb,artifact


async def calibrate_slog3_colour(workspace,directory,template,*,full_range=False):
    workspace,directory=_new_directory(workspace,directory)
    source=await asyncio.to_thread(_author_chart,directory,slog3_levels=SLOG3_REFLECTANCE,
                                   slog3_colour=True,full_range=full_range)
    sha=await asyncio.to_thread(source_sha,source)
    codes=await asyncio.to_thread(_chart_codes,source,10,(WIDTH,HEIGHT),frame_count=13,slog3=True,
                                  colour=True,full_range=full_range)
    nominal=[(name,level,_slog3_colour_patch(rgb,level,full_range=full_range)) for name,rgb in SLOG3_COLOUR_RAMPS.items()
             for level in SLOG3_COLOUR_EXPOSURES]
    if codes!=[value[2] for value in nominal]:
        raise ValueError('Encoded Sony colour chart did not preserve its authored code values')
    publish_json(directory/'chart.json',{'source_path':str(source),'source_sha256':sha,
        'input_profile':'sony_sgamut3cine_slog3','patches':nominal,'target_mastering_peak_nits':1000,
        'source_data_range':'full' if full_range else 'video'})
    baseline,control=await _measure_slog3_colour_render(workspace,source,sha,None)
    adjusted,graded=await _measure_slog3_colour_render(workspace,source,sha,template)
    rows=[]
    for (name,level,original),before,after in zip(nominal,baseline,adjusted,strict=True):
        luminance=sum(c*w for c,w in zip(after,REC2020_LUMA,strict=True))
        hue_delta=_hue_delta(_colour_vector(before),_colour_vector(after))
        rows.append({'ramp':name,'peak_scene_reflectance':level,'input_ycbcr_10bit':original,
            'control_rgb_nits':before,'adjusted_rgb_nits':after,'luminance_nits':luminance,
            'control_to_adjusted_hue_degrees':hue_delta,'peak_channel_nits':max(after)})
    judgment=_evaluate_slog3_colour_ramps(rows)
    status='slog3_colour_highlights_verified' if judgment['colour_response_verified'] else 'slog3_colour_highlights_requires_correction'
    receipt={'status':status,'source_sha256':sha,'applied_cst':template,
             'source_data_range':'full' if full_range else 'video',
             'control':control,'adjusted':graded,'patches':rows,**judgment,'final_film':False}
    publish_json(directory/'calibration.json',receipt)
    return receipt


def _meter_chart(movie,digits,resolution,*,frame_count):
    codes=_chart_codes(movie,digits,resolution,frame_count=frame_count)
    scale=1<<(digits-10)
    return [{'target_nits':nits,'measured_nits':float(pq_eotf((code/scale-64)/876)),'code':code}
            for nits,code in zip(LEVELS,codes,strict=True)]


def _author_chart(directory,*,rec709=False,slog3_levels=None,colour=False,slog3_colour=False,full_range=False):
    import numpy as np

    slog3=slog3_levels is not None
    y=np.empty((HEIGHT,WIDTH),dtype='<u2')
    signals=SDR_SIGNALS if rec709 else [pq_code(nits) for nits in LEVELS]
    scale,black=(1023,0) if full_range else (876,64)
    codes=[slog3_code(value) for value in slog3_levels] if slog3 else [round(black+scale*s) for s in signals]
    if slog3_colour:
        patches=[_slog3_colour_patch(rgb,level,full_range=full_range) for rgb in SLOG3_COLOUR_RAMPS.values()
                 for level in SLOG3_COLOUR_EXPOSURES]
    elif colour:
        patches=[_full_yuv(tuple(channel*1023 for channel in rgb),.2126,.0722) if full_range
                 else _limited_yuv(rgb,.2126,.0722) for rgb in REC709_COLOUR_PATCHES]
    else:
        patches=[(code,512,512) for code in codes]
    cb=np.empty((HEIGHT,WIDTH//2),dtype='<u2')
    cr=np.empty_like(cb)
    for index,(luma,blue_diff,red_diff) in enumerate(patches):
        row,column=divmod(index,4)
        rows=slice(row*HEIGHT//3,(row+1)*HEIGHT//3)
        y[rows,column*WIDTH//4:(column+1)*WIDTH//4]=luma
        chroma_columns=slice(column*WIDTH//8,(column+1)*WIDTH//8)
        cb[rows,chroma_columns]=blue_diff
        cr[rows,chroma_columns]=red_diff
    source=directory/('reference-slog3-chart.mov' if slog3 else
                      'reference-rec709-chart.mov' if rec709 else 'reference-pq-chart.mov')
    primaries='unknown' if slog3 else 'bt709' if rec709 else 'bt2020'
    matrix='bt709' if rec709 or slog3 else 'bt2020nc'
    transfer='unknown' if slog3 else 'bt709' if rec709 else 'smpte2084'
    encoder=(['-c:v','libx265','-preset','ultrafast','-x265-params',
              'lossless=1:range=full:log-level=error:pools=2:frame-threads=1','-tag:v','hvc1']
             if full_range else ['-c:v','prores_ks','-profile:v','3'])
    data_range=('full','pc') if full_range else ('limited','tv')
    subprocess.run(['ffmpeg','-nostdin','-v','error','-n','-f','rawvideo','-pixel_format','yuv422p10le',
        '-video_size',f'{WIDTH}x{HEIGHT}','-framerate',RATE,'-i','pipe:0',
        '-vf',f'loop=loop=12:size=1:start=0,setparams=range={data_range[0]}:'
        f'color_primaries={primaries}:color_trc={transfer}:colorspace={matrix}',
        '-frames:v','13',*encoder,
        '-color_range',data_range[1],'-colorspace',matrix,'-color_primaries',primaries,
        '-color_trc',transfer,'-movflags','+write_colr',str(source)],
        input=y.tobytes()+cb.tobytes()+cr.tobytes(),check=True,capture_output=True,timeout=30)
    return source


def _new_directory(workspace,directory):
    workspace=Path(workspace).resolve(strict=True)
    directory=Path(directory)
    if (not directory.is_absolute() or directory.parent!=workspace/'work'
            or not directory.name.startswith('hdr-meter-calibration-')):
        raise ValueError('Calibration must use a fresh scoped external-workspace directory')
    directory.mkdir(mode=0o700)
    return workspace,directory


async def calibrate_native_pq(workspace,directory):
    workspace,directory=_new_directory(workspace,directory)
    source=await asyncio.to_thread(_author_chart,directory)
    # Keep a guard frame after the 12-frame Resolve range to avoid EOF getter clamping.
    input_samples=await asyncio.to_thread(_meter_chart,source,10,(WIDTH,HEIGHT),frame_count=13)
    sha=await asyncio.to_thread(source_sha,source)
    publish_json(directory/'chart.json',{'source_path':str(source),'source_sha256':sha,
        'target_reference_white_nits':203,'target_mastering_peak_nits':1000,
        'encoded_input_samples':input_samples,'standard':'ITU-R BT.2408-9 §2.1 / PQ ST.2084'})
    native=await run_hdr_setup_probe(workspace,source,sha,render_reference=True,
                                    reference_codec='ProRes4444XQ')
    reference=native['reference_render']
    if (not isinstance(reference,dict) or reference.get('verified_pq_reference') is not True
            or native['parent_restored'] is not True or native['source_sha_preserved'] is not True):
        raise ValueError('Resolve did not produce a verified diagnostic PQ render')
    output=Path(reference['video_path'])
    output_samples=await asyncio.to_thread(_meter_chart,output,12,(3840,2160),frame_count=12)
    patches=[]
    for incoming,outgoing in zip(input_samples,output_samples,strict=True):
        level=incoming['target_nits']
        measured=outgoing['measured_nits']
        # The stored 10-bit source is the transport reference. Preserve its
        # quantization error separately from render error and nominal targets.
        delta=abs(measured-incoming['measured_nits'])
        tolerance=max(.15,incoming['measured_nits']*.015)
        patches.append({'target_nits':level,'input_nits':incoming['measured_nits'],
                        'rendered_nits':measured,'render_error_nits':delta,'passed':delta<=tolerance})
    verified=all(patch['passed'] for patch in patches)
    receipt={'status':'pq_meter_roundtrip_verified' if verified else 'pq_meter_roundtrip_requires_inspection',
             'path':str(directory/'calibration.json'),'source_path':str(source),'source_sha256':sha,
             'native_probe_directory':native['directory'],'output_path':str(output),
             'output_sha256':reference['video_sha256'],'patches':patches,
             'source_mapping_calibrated':False,'final_film':False}
    publish_json(directory/'calibration.json',receipt)
    return receipt


async def calibrate_rec709_cst(workspace,directory,template=None,*,managed=False):
    if not managed and template is None:
        raise ValueError('Unmanaged Rec.709 calibration requires a grade')
    workspace,directory=_new_directory(workspace,directory)
    source=await asyncio.to_thread(_author_chart,directory,rec709=True)
    sha=await asyncio.to_thread(source_sha,source)
    codes=await asyncio.to_thread(_chart_codes,source,10,(WIDTH,HEIGHT),frame_count=13,rec709=True)
    if any(code!=round(signal*876+64) for code,signal in zip(codes,SDR_SIGNALS,strict=True)):
        raise ValueError('Encoded Rec.709 chart did not preserve its twelve source code values')
    publish_json(directory/'chart.json',{'source_path':str(source),'source_sha256':sha,
        'input_profile':'tagged_rec709','input_signal_codes':[int(code) for code in codes],
        'target_reference_white_nits':203,'target_mastering_peak_nits':1000})
    native=await run_hdr_setup_probe(workspace,source,sha,render_reference=True,
        reference_codec='ProRes4444XQ',calibration_cst=template,managed_profile='tagged_rec709' if managed else None)
    if managed and native['rejected_setting'] is not None:
        receipt={'status':'managed_hdr_settings_rejected','source_sha256':sha,
             'native_probe_directory':native['directory'],'settings':native['settings'],
             'rejected_setting':native['rejected_setting'],'source_mapping_calibrated':False,'final_film':False}
        publish_json(directory/'calibration.json',receipt)
        return receipt
    reference=native['reference_render']
    if (not isinstance(reference,dict) or reference.get('verified_pq_reference') is not True
            or native['parent_restored'] is not True or native['source_sha_preserved'] is not True):
        raise ValueError('Resolve did not preserve the synthetic CST diagnostic scope')
    output=Path(reference['video_path'])
    readings=await asyncio.to_thread(_meter_chart,output,12,(3840,2160),frame_count=12)
    patches=[{'input_signal':signal,'input_code':int(code),'rendered_nits':row['measured_nits']}
             for signal,code,row in zip(SDR_SIGNALS,codes,readings,strict=True)]
    for patch in patches:
        desired=rec709_display_target(patch['input_code'])
        patch.update(target_display_nits=desired,
                     display_response_within_tolerance=abs(patch['rendered_nits']-desired)<=max(.5,desired*.05))
    reference_white=patches[-1]['rendered_nits']
    white_verified=abs(reference_white-203)<=3
    response_verified=all(row['display_response_within_tolerance'] and row['rendered_nits']<=1000 for row in patches)
    receipt={'status':'rec709_neutral_chart_verified' if white_verified and response_verified else 'rec709_cst_requires_correction',
             'resembles_pq_signal_passthrough':_resembles_pq_signal_passthrough(patches),
             'source_sha256':sha,'applied_cst':template,'native_probe_directory':native['directory'],
             'output_path':str(output),'output_sha256':reference['video_sha256'],
             'patches':patches,'reference_white_nits':reference_white,'reference_white_verified':white_verified,
             'neutral_display_response_verified':response_verified,'chromatic_response_verified':False,
             'source_mapping_calibrated':False,'final_film':False}
    if managed:
        receipt['managed_settings']=native['settings']
        receipt['managed_input_override']=native['input_override']
        if not (white_verified and response_verified):
            receipt['status']='managed_hdr_display_response_requires_correction'
    publish_json(directory/'calibration.json',receipt)
    return receipt


async def calibrate_rec709_colour(workspace,directory,template):
    workspace,directory=_new_directory(workspace,directory)
    source=await asyncio.to_thread(_author_chart,directory,rec709=True,colour=True)
    sha=await asyncio.to_thread(source_sha,source)
    codes=await asyncio.to_thread(_chart_codes,source,10,(WIDTH,HEIGHT),frame_count=13,rec709=True,colour=True)
    encoded=[_limited_yuv(rgb,.2126,.0722) for rgb in REC709_COLOUR_PATCHES]
    if codes!=encoded:
        raise ValueError('Encoded colour chart did not preserve the requested sample codes')
    publish_json(directory/'chart.json',{'source_path':str(source),'source_sha256':sha,'input_profile':'tagged_rec709',
        'sample_ycbcr_10bit':codes,'target_reference_white_nits':203,'target_mastering_peak_nits':1000})
    native=await run_hdr_setup_probe(workspace,source,sha,render_reference=True,
        reference_codec='ProRes4444XQ',calibration_cst=template,managed_profile='tagged_rec709')
    reference=native['reference_render']
    if (not reference or reference.get('verified_pq_reference') is not True
            or native['parent_restored'] is not True or native['source_sha_preserved'] is not True):
        raise ValueError('Managed Rec.709 colour chart did not produce a verified diagnostic PQ render')
    output=Path(reference['video_path'])
    rendered=await asyncio.to_thread(_chart_codes,output,12,(3840,2160),frame_count=12,colour=True)
    patches=[]
    for incoming,outgoing in zip(codes,rendered,strict=True):
        expected=_rec709_colour_target(incoming)
        measured=tuple(float(pq_eotf(code)) for code in _decode_limited_yuv(outgoing,.2627,.0593))
        passed=all(abs(actual-target)<=max(.8,target*.04) for target,actual in zip(expected,measured,strict=True))
        patches.append({'input_ycbcr_10bit':incoming,'target_rec2020_rgb_nits':expected,
                        'measured_rec2020_rgb_nits':measured,'within_tolerance':passed})
    passed=all(patch['within_tolerance'] for patch in patches)
    receipt={'status':'rec709_chromatic_chart_verified' if passed else 'rec709_chromatic_chart_requires_correction',
        'chromatic_response_verified':passed,'applied_cst':template,'source_sha256':sha,
        'native_probe_directory':native['directory'],'output_path':str(output),'output_sha256':reference['video_sha256'],
        'patches':patches,'source_mapping_calibrated':False,'final_film':False}
    publish_json(directory/'calibration.json',receipt)
    return receipt


async def measure_slog3_cst(workspace,directory,template=None,*,managed=False,highlight_stress=False,full_range=False):
    if not managed and template is None:
        raise ValueError('Unmanaged S-Log3 calibration requires a grade')
    workspace,directory=_new_directory(workspace,directory)
    levels=SLOG3_HIGHLIGHT_REFLECTANCE if highlight_stress else SLOG3_REFLECTANCE
    source=await asyncio.to_thread(_author_chart,directory,slog3_levels=levels,full_range=full_range)
    sha=await asyncio.to_thread(source_sha,source)
    codes=await asyncio.to_thread(_chart_codes,source,10,(WIDTH,HEIGHT),frame_count=13,slog3=True,full_range=full_range)
    if codes!=[slog3_code(value) for value in levels]:
        raise ValueError('Encoded Sony chart did not preserve its reference code values')
    publish_json(directory/'chart.json',{'source_path':str(source),'source_sha256':sha,
        'input_profile':'sony_sgamut3cine_slog3','input_signal_codes':[int(code) for code in codes],
        'nominal_scene_reflectance':list(levels),'source_data_range':'full' if full_range else 'video'})
    native=await run_hdr_setup_probe(workspace,source,sha,render_reference=True,
        reference_codec='ProRes4444XQ',calibration_cst=template,
        managed_profile='sony_sgamut3cine_slog3' if managed else None)
    return await _record_slog3_neutral_chart(directory,sha,template,levels,codes,native,managed,full_range,highlight_stress)


async def _record_slog3_neutral_chart(directory,sha,template,levels,codes,native,managed,full_range,highlight_stress):
    reference=native['reference_render']
    if (not isinstance(reference,dict) or reference.get('verified_pq_reference') is not True
            or native['parent_restored'] is not True or native['source_sha_preserved'] is not True):
        raise ValueError('Resolve did not preserve the synthetic S-Log3 calibration scope')
    output=Path(reference['video_path'])
    if full_range:
        output_codes=await asyncio.to_thread(_chart_codes,output,12,(3840,2160),frame_count=12,colour=True)
        patches=[]
        for value,code,outgoing in zip(levels,codes,output_codes,strict=True):
            rgb=tuple(float(pq_eotf(channel)) for channel in _decode_limited_yuv(outgoing,.2627,.0593))
            luminance=sum(channel*weight for channel,weight in zip(rgb,REC2020_LUMA,strict=True))
            neutral=max(rgb)-min(rgb)<=max(.05,luminance*.015)
            patches.append({'scene_reflectance':value,'input_code':int(code),'rendered_nits':luminance,
                            'rendered_rgb_nits':rgb,'neutral':neutral,'peak_channel_nits':max(rgb)})
    else:
        readings=await asyncio.to_thread(_meter_chart,output,12,(3840,2160),frame_count=12)
        patches=[{'scene_reflectance':value,'input_code':int(code),'rendered_nits':row['measured_nits']}
                 for value,code,row in zip(levels,codes,readings,strict=True)]
    receipt={'status':'slog3_highlight_response_measured','source_sha256':sha,'applied_cst':template,
             'source_data_range':'full' if full_range else 'video',
             'native_probe_directory':native['directory'],'output_path':str(output),
             'output_sha256':reference['video_sha256'],'patches':patches,
             'mastering_peak_exceeded':any(patch.get('peak_channel_nits',patch['rendered_nits'])>1000 for patch in patches),
             'source_mapping_calibrated':False,'final_film':False}
    if managed:
        receipt['managed_settings']=native['settings']
        receipt['managed_input_override']=native['input_override']
        approved=native['input_override']['accepted'] and native['input_override']['after']=='S-Gamut3.Cine/S-Log3'
        readings=[patch['rendered_nits'] for patch in patches]
        ordered=all(b>=a for a,b in zip(readings,readings[1:]))
        distinct=all(b-a>=5 for a,b in zip(readings[-3:-1],readings[-2:]))
        neutral=all(patch.get('neutral',True) for patch in patches)
        receipt.update(input_transform_verified=approved,nondecreasing_luminance=ordered,
                       highlights_distinct=distinct,highlight_stress=highlight_stress,neutral_response_verified=neutral)
        if not approved:
            receipt['status']='slog3_input_override_unverified'
        elif not receipt['mastering_peak_exceeded'] and ordered and distinct and neutral:
            receipt['status']='slog3_neutral_highlights_verified'
    publish_json(directory/'calibration.json',receipt)
    return receipt
