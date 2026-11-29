"""Measure exported Rec.2020 PQ samples in display-referred nits."""
from fractions import Fraction
import hashlib
from pathlib import Path
import subprocess

from scripts.openmontage_source_color import _run_json

WIDTH, HEIGHT = 1920, 1080


def pq_eotf(value):
    import numpy as np

    m1, m2 = 2610 / 16384, 2523 / 32
    c1, c2, c3 = 3424 / 4096, 2413 / 128, 2392 / 128
    signal = np.power(np.clip(value, 0, 1), 1 / m2)
    return 10000 * np.power(np.maximum(signal - c1, 0) / (c2 - c3 * signal), 1 / m1)


def _measure_frame(raw,resolution=None):
    import numpy as np

    # FFmpeg gbrp16le is three full-range planar channels, ordered G, B, R.
    width,height=resolution or (WIDTH,HEIGHT)
    green,blue,red=np.frombuffer(raw,dtype='<u2').reshape((3,height,width))
    green,blue,red=(pq_eotf(channel/65535) for channel in (green,blue,red))
    luminance=0.2627*red+0.6780*green+0.0593*blue
    percentiles=np.quantile(luminance,(.5,.95,.99,.999))
    return {'luminance_nits':dict(zip(('p50','p95','p99','p99_9'),map(float,percentiles))),
            'peak_nits':float(luminance.max()),'pixels_above_1000_nits':int((luminance>1000).sum()),
            'peak_channel_nits':max(float(channel.max()) for channel in (red,green,blue)),
            'pixels_with_channel_above_1000_nits':int(((red>1000)|(green>1000)|(blue>1000)).sum())}


def inspect_pq_review(movie,rate,count,start,frames,*,resolution=None):
    width,height=resolution or (WIDTH,HEIGHT)
    if (width,height) not in {(1920,1080),(3840,2160)}:
        raise ValueError('Unsupported PQ measurement resolution')
    movie=Path(movie)
    if (movie.resolve(strict=True)!=movie or not movie.is_file()
            or not 0<movie.stat().st_size<=8*1024**3 or list(movie.parent.iterdir())!=[movie]):
        raise ValueError('PQ review must produce exactly one bounded scoped MOV')
    streams=_run_json(['ffprobe','-v','error','-count_packets','-show_entries',
        'stream=codec_type,codec_name,codec_tag_string,width,height,pix_fmt,color_range,'
        'color_primaries,color_transfer,color_space,r_frame_rate,nb_read_packets,nb_frames',
        '-of','json',str(movie)],timeout=60,max_output=16384)['streams']
    videos=[row for row in streams if row.get('codec_type')=='video']
    others=[row for row in streams if row.get('codec_type')!='video']
    if (len(videos)!=1 or len(others)>1
            or any(row.get('codec_type')!='data' or row.get('codec_tag_string')!='tmcd' for row in others)):
        raise ValueError('PQ review must have exactly one video and optional timecode track')
    video=videos[0]
    expected={'codec_name':'prores','codec_tag_string':'ap4x','width':width,'height':height,
        'pix_fmt':'yuv444p12le','color_primaries':'bt2020','color_transfer':'smpte2084','color_space':'bt2020nc',
        'nb_read_packets':str(count),'nb_frames':str(count)}
    if (any(video.get(k)!=v for k,v in expected.items()) or Fraction(video['r_frame_rate'])!=rate
            or video.get('color_range') not in ('tv','pc')):
        raise ValueError('PQ review essence did not match explicit ProRes 4444 XQ, range and frame clocks')
    indices=[frame['record_frame']-start for frame in frames]
    if (not 1<=len(indices)<=45 or sorted(set(indices))!=indices or not all(0<=index<count for index in indices)):
        raise ValueError('PQ measurement requires exact increasing in-range frame bindings')
    select='+'.join(f'eq(n,{index})' for index in indices)
    size=width*height*6
    # Decode the tagged non-constant-luminance YCbCr into full-range PQ RGB
    # before applying the EOTF independently to each channel.
    vf=(f"select='{select}',scale=in_color_matrix=bt2020:in_range={video['color_range']}:out_range=pc,"
        'format=gbrp16le')
    filtered=subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror','-err_detect','explode',
        '-threads','4','-i',str(movie),'-map','0:v:0',
        '-vf',vf,'-fps_mode','passthrough','-frames:v',str(len(indices)),'-c:v','rawvideo',
        '-threads','1','-f','rawvideo','pipe:1'],capture_output=True,timeout=150,check=True)
    if len(filtered.stdout)!=size*len(indices):
        raise ValueError('PQ measurement decode returned an unexpected frame count')
    samples=[{'cut_index':frame['cut_index'],'record_frame':frame['record_frame'],
                **_measure_frame(memoryview(filtered.stdout)[index*size:(index+1)*size],(width,height))}
              for index,frame in enumerate(frames)]
    with movie.open('rb') as stream:
        digest=hashlib.file_digest(stream,'sha256').hexdigest()
    return {'output_sha256':digest,'video':video,'samples':samples,
            'measurement':'Rec.2020 linear luminance after ST.2084 EOTF'}


def scan_pq_review_peaks(movie,video,ranges):
    """Count every frame and measure the highest linear-light RGB channel."""
    import numpy as np

    width,height=video['width'],video['height']
    rate=video['color_range']
    if (width,height) not in {(1920,1080),(3840,2160)} or rate not in {'tv','pc'}:
        raise ValueError('Unsupported whole-render PQ scan format')
    count=int(video['nb_frames'])
    if (not ranges or ranges[-1][1]-ranges[0][0]!=count
            or any(start>=end for start,end in ranges)
            or any(left[1]!=right[0] for left,right in zip(ranges,ranges[1:]))):
        raise ValueError('Whole-render PQ scan requires contiguous verified cut boundaries')
    # Any luminance above the mastering limit necessarily has an RGB channel
    # above it. ST.2084 is monotone, so find channel peaks before the EOTF.
    codes=np.arange(65536,dtype=np.float64)/65535
    threshold=int(np.searchsorted(pq_eotf(codes),1000,side='right'))
    pixels=bytearray(width*height*6)
    channels=np.frombuffer(pixels,dtype='<u2').reshape(3,width*height)
    movie=Path(movie)
    before=movie.stat()
    parts=[]
    command=['ffmpeg','-nostdin','-v','error','-xerror','-i',str(movie),'-map','0:v:0',
             '-vf',f'scale=in_color_matrix=bt2020:in_range={rate}:out_range=pc,format=gbrp16le',
             '-fps_mode','passthrough','-c:v','rawvideo','-threads','1','-f','rawvideo','pipe:1']
    with subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL) as process:
        try:
            for index,(start,end) in enumerate(ranges,1):
                highest=0
                peak_frame=start
                over_frames=0
                over_pixels=0
                for frame in range(start,end):
                    if process.stdout.readinto(pixels)!=len(pixels):
                        raise ValueError('Whole-render PQ scan ended before the verified last frame')
                    peak=int(channels.max())
                    if peak>highest:
                        highest,peak_frame=peak,frame
                    if peak>=threshold:
                        over_frames+=1
                        over_pixels+=int(np.count_nonzero(np.any(channels>=threshold,axis=0)))
                parts.append({'cut_index':index,'frames_scanned':end-start,'peak_record_frame':peak_frame,
                              'peak_channel_nits':float(pq_eotf(highest/65535)),
                              'frames_above_1000_nits':over_frames,'pixels_above_1000_nits':over_pixels})
            if process.stdout.read(1) or process.wait(timeout=10)!=0:
                raise ValueError('Whole-render PQ scan did not end cleanly at the verified last frame')
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    if movie.stat()!=before:
        # Reads may advance atime on some volumes.
        after=movie.stat()
        if (after.st_ino,after.st_size,after.st_mtime_ns)!=(before.st_ino,before.st_size,before.st_mtime_ns):
            raise ValueError('PQ output changed during the whole-render scan')
    return {'frames_scanned':count,'cuts':parts,'peak_channel_nits':max(row['peak_channel_nits'] for row in parts),
            'mastering_peak_exceeded':any(row['frames_above_1000_nits'] for row in parts)}
