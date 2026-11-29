"""Strict native Gallery XML inspection, never grade or execution authorization.

The caller binds the original bytes to an independently verified official
export. Body/metadata comparators and native version/stage checks are separate.
"""
from __future__ import annotations
import datetime
import hashlib
import io
import re
from PIL import Image
import xml.etree.ElementTree as ET

ROOT_FIELDS = ('FieldsBlob','SrcHint','SrcType','GalleryPath','Label','RecTC','SrcTC',
    'DpxDescriptor','Width','Height','BitDepth','PAR','Endianship','CreateTime',
    'pClipFullVer','pTrackVer','PrimaryCCMode','Vsr','ClipThumbnails','TrackThumbnails','ReelName')
VERSION_FIELDS = ('FieldsBlob','Name','HasCorrection','VerType','ImplVersion',
    'IncludedInRecording','FlatPassEnabled','RGBAOutputEnabled','Body','UseVersionClipProcParams')
UUID = re.compile(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}')
PREAMBLE = b'<?xml version="1.0" encoding="UTF-8"?>\n<!--DbAppVer="21.1.0.0014" DbPrjVer="17"-->'
THUMBNAIL_FIELDS = bytes.fromhex('0000000100000001000000140049006d0067005100750061006c006900740079000000020000000001')


def _need(ok, message):
    if not ok:
        raise ValueError('DCI Gallery XML: ' + message)


def _native_xml(raw):
    # Resolve's C++ type tags contain colons, not XML namespaces. Adapt only
    # names in this in-memory view and restore them after parsing. Never write
    # the view back to a native file. Namespace declarations are unsupported.
    _need(b'\x00' not in raw and b'<!DOCTYPE' not in raw.upper()
          and b'<!ENTITY' not in raw.upper(), 'unsupported XML declaration')
    def encode(match):
        _need(len(match[2]) <= 64, 'unbounded tag name')
        return match[1] + b'T' + match[2].hex().encode()
    view = re.sub(rb'(</?)([A-Za-z_][A-Za-z0-9_.:-]*)(?=[\s/>])', encode, raw)
    try:
        with io.BytesIO(view) as stream:
            parser = ET.iterparse(stream, events=('start-ns','start','end'))
            nodes = depth = 0
            for event, _ in parser:
                _need(event != 'start-ns', 'namespace declarations are unsupported')
                if event == 'start':
                    nodes += 1
                    depth += 1
                    _need(nodes <= 128 and depth <= 8, 'XML structure exceeds bounds')
                elif event == 'end':
                    depth -= 1
            root = parser.root
        for element in root.iter():
            element.tag = bytes.fromhex(element.tag[1:]).decode('utf-8', errors='strict')
        return root
    except ET.ParseError as error:
        raise ValueError('DCI Gallery XML: malformed native XML') from error


def _shape(element, tags, attrs=()):
    _need(tuple(c.tag for c in element) == tuple(tags), 'unknown, reordered or repeated children')
    _need(set(element.attrib) == set(attrs), 'unknown attributes')
    _need(not (element.text or '').strip(), 'unexpected container text')
    _need(all(not (c.tail or '').strip() for c in element), 'unexpected mixed content')


def _scalar(parent, tag, *, empty=False, limit=512):
    rows = parent.findall(tag)
    _need(len(rows) == 1, 'ambiguous scalar')
    row = rows[0]
    _need(not row.attrib and not len(row), 'scalar has attributes or children')
    value = row.text or ''
    _need(len(value) <= limit and (empty or bool(value)), 'scalar bounds')
    return value


def _hex(parent, tag, *, empty=False, limit=2 * 1024 * 1024):
    value = _scalar(parent, tag, empty=empty, limit=limit * 2 + 4096)
    _need(bool(re.fullmatch(r'[0-9a-fA-F\s]*', value)), 'invalid hex field')
    compact = re.sub(r'\s', '', value)
    _need(len(compact) % 2 == 0 and len(compact) <= limit * 2 and (empty or compact), 'hex bounds')
    return compact


def _uuid(element):
    _need(set(element.attrib) == {'DbId'} and bool(UUID.fullmatch(element.attrib['DbId'])), 'invalid object identity')
    return element.attrib['DbId']


def _version(root, tag, *, track):
    wrapper = root.find(tag)
    _shape(wrapper, ('ListMgt::LmVersion',))
    version = wrapper[0]
    _shape(version, VERSION_FIELDS, ('DbId',))
    identity = _uuid(version)
    constants = {'FieldsBlob':'','Name':'','HasCorrection':'false' if track else 'true',
        'VerType':'1' if track else '0','ImplVersion':'1','IncludedInRecording':'true',
        'FlatPassEnabled':'false','RGBAOutputEnabled':'false','UseVersionClipProcParams':'true'}
    _need(all(_scalar(version, key, empty=True) == value for key, value in constants.items()), 'version controls changed')
    return identity, _hex(version, 'Body')


def verify_dci_preview_jpeg(raw, expected_dimensions):
    """Technical preview validation only; no visual or grading judgment."""
    _need(type(raw) is bytes and 4 < len(raw) <= 4 * 1024 * 1024, 'preview bounds')
    _need(type(expected_dimensions) is tuple and expected_dimensions in ((576,324),(184,92))
          and all(type(n) is int for n in expected_dimensions), 'unsupported preview role')
    _need(raw.startswith(b'\xff\xd8\xff') and raw.endswith(b'\xff\xd9'), 'unsupported preview encoding')
    try:
        with Image.open(io.BytesIO(raw)) as image:
            _need(image.format == 'JPEG' and image.size == expected_dimensions, 'preview dimensions disagree')
            image.verify()
    except (OSError, SyntaxError, Image.DecompressionBombError) as error:
        raise ValueError('DCI Gallery XML: malformed preview JPEG') from error
    return {'sha256':hashlib.sha256(raw).hexdigest(),'bytes':len(raw),
        'width':expected_dimensions[0],'height':expected_dimensions[1],
        'jpeg_format_verified':True,'preview_content_reviewed':False,'picture_approved':False}


def inspect_dci_gallery_xml(raw: bytes, expected: dict) -> dict:
    """Inspect original bytes against independent SDK/clock context.

    Numeric Gallery position labels, timestamps, UUIDs and known JPEG previews
    are metadata. They confer no authority; their bytes remain pinned by the
    original file SHA. Unknown XML fields and grading controls are rejected.
    """
    _need(type(raw) is bytes and 0 < len(raw) <= 16 * 1024 * 1024, 'original file bounds')
    _need(raw.startswith(PREAMBLE) and raw.count(b'<?') == 1 and raw.count(b'<!--') == raw.count(b'-->') == 1,
        'unsupported native version, declaration or comment')
    text = raw.decode('utf-8', errors='strict')
    _need(text.encode('utf-8') == raw, 'original UTF-8 changed')
    _need(type(expected) is dict and set(expected) == {'timeline_name','gallery_path','record_timecode','source_timecode','reel_name'}, 'context fields')
    for key, value in expected.items():
        _need(type(value) is str and len(value) <= 4096 and not any(ord(c) < 32 or ord(c) == 127 for c in value), 'invalid context text')
        _need(key == 'reel_name' or bool(value), 'empty context')
    _need(expected['gallery_path'].startswith('/'), 'gallery path must be absolute')
    for key in ('record_timecode','source_timecode'):
        _need(bool(re.fullmatch(r'\d{2}:[0-5]\d:[0-5]\d[:;]\d{2,3}', expected[key])), 'invalid context clock')
    root = _native_xml(raw)
    _need(root.tag == 'Gallery::GyStill', 'not a native Gallery export')
    _shape(root, ROOT_FIELDS, ('DbId',))
    gallery_id = _uuid(root)
    constants = {'SrcHint':expected['timeline_name'],'GalleryPath':expected['gallery_path'],
        'RecTC':expected['record_timecode'],'SrcTC':expected['source_timecode'],'ReelName':expected['reel_name'],
        'SrcType':'1','DpxDescriptor':'50','Width':'1920','Height':'1080','BitDepth':'10',
        'PAR':'1','Endianship':'1','PrimaryCCMode':'0','TrackThumbnails':''}
    _need(all(_scalar(root, key, empty=True, limit=4096) == value for key, value in constants.items()), 'native export context or controls changed')
    label = _scalar(root, 'Label', limit=32)
    _need(bool(re.fullmatch(r'[1-9]\d{0,3}\.[1-9]\d{0,3}', label)), 'unsupported numeric position label')
    created = _scalar(root, 'CreateTime', limit=32)
    _need(bool(re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}', created)), 'invalid creation time')
    try:
        datetime.datetime.fromisoformat(created)
    except ValueError as error:
        raise ValueError('DCI Gallery XML: invalid creation date') from error
    clip_id, primary = _version(root, 'pClipFullVer', track=False)
    track_id, track = _version(root, 'pTrackVer', track=True)
    view = root.find('Vsr')
    _shape(view, ('BtThumnail',))
    thumbnail = view[0]
    _shape(thumbnail, ('FieldsBlob','ImgWidth','ImgHeight','Buffer'), ('DbId',))
    thumbnail_id = _uuid(thumbnail)
    _need(len({gallery_id,clip_id,track_id,thumbnail_id}) == 4, 'object roles share identities')
    _need(bytes.fromhex(_hex(thumbnail, 'FieldsBlob', limit=256)) == THUMBNAIL_FIELDS, 'unknown thumbnail metadata')
    _need(_scalar(thumbnail, 'ImgWidth') == '576' and _scalar(thumbnail, 'ImgHeight') == '324', 'unsupported thumbnail dimensions')
    preview = bytes.fromhex(_hex(thumbnail, 'Buffer', limit=4 * 1024 * 1024))
    verify_dci_preview_jpeg(preview, (576,324))
    clip_thumbnails = _hex(root, 'ClipThumbnails', limit=4 * 1024 * 1024)
    return {'format':'montage-dci-gallery-xml-inspection-1','original_sha256':hashlib.sha256(raw).hexdigest(),
        'primary_body':primary,'track_body':track,'gallery_fields':_hex(root,'FieldsBlob',limit=16384),
        'clip_thumbnails':clip_thumbnails,'gallery_id':gallery_id,'clip_version_id':clip_id,
        'track_version_id':track_id,'thumbnail_id':thumbnail_id,'numeric_position_label':label,'creation_time':created,
        'main_preview_sha256':hashlib.sha256(preview).hexdigest(),
        'clip_previews_sha256':hashlib.sha256(bytes.fromhex(clip_thumbnails)).hexdigest(),
        'xml_unknown_fields_ignored':False,'preview_content_reviewed':False,
        'grade_equivalence_verified':False,'full_native_export_verified':False,'write_authorized':False,'picture_approved':False}
