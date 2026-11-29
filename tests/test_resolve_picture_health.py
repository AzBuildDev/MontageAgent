"""Known bad native image evidence, separate from SDK outcome and visual approval."""
import asyncio
import copy
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image, ImageDraw
from scripts.resolve_capture_backend import png_artifact, png_picture_health
from scripts.resolve_gallery_backend import OfficialGalleryBackend
from scripts.resolve_color_preparation_backend import OfficialColorPreparationBackend

FIXTURE=Path(__file__).parent/'fixtures/resolve-placeholder/media-offline-zh.png'


class PictureHealthTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve();self.png=self.root/'native.png'
        shutil.copyfile(FIXTURE,self.png)

    def proof(self):
        with Image.open(self.png) as image:dimensions=image.size
        return png_artifact(self.png,dimensions)

    def test_real_reviewed_warning_rejected_without_altering_original(self):
        before=self.png.read_bytes();proof=self.proof();health=png_picture_health(proof)
        self.assertEqual(health['status'],'rejected_known_media_offline')
        self.assertEqual(health['sha256'],proof['sha256']);self.assertEqual(self.png.read_bytes(),before)
        self.assertFalse(health['visual_verified']);self.assertFalse(health['automatic_retry_allowed'])

    def test_contrast_and_channel_changes_keep_reviewed_warning_shape(self):
        with Image.open(self.png) as image:
            image.convert('RGB').point(lambda x:min(255,round(x*1.5+15))).save(self.png)
        self.assertEqual(png_picture_health(self.proof())['status'],'rejected_known_media_offline')

    def test_same_palette_and_pixel_counts_different_layout_is_not_warning(self):
        with Image.open(self.png) as image:image.transpose(Image.Transpose.FLIP_TOP_BOTTOM).save(self.png)
        health=png_picture_health(self.proof())
        self.assertEqual(health['status'],'known_placeholder_not_detected')
        self.assertTrue(health['frame_review_required']);self.assertFalse(health['visual_verified'])

    def test_red_picture_and_flat_frame_do_not_become_visual_approval(self):
        for flat in [False,True]:
            image=Image.new('RGB',(1920,1080),(40,0,0))
            if not flat:ImageDraw.Draw(image).rectangle((50,50,900,800),fill=(180,0,0))
            image.save(self.png);health=png_picture_health(self.proof())
            self.assertEqual(health['status'],'known_placeholder_not_detected')
            self.assertFalse(health['visual_verified']);self.assertTrue(health['frame_review_required'])

    def test_png_changed_after_native_verification_is_rejected(self):
        artifact=self.proof();Image.new('RGB',(1920,1080),'red').save(self.png)
        with self.assertRaisesRegex(ValueError,'differs'):png_picture_health(artifact)

    def test_wrong_dimensions_or_digest_cannot_bypass_detector(self):
        for field,value in [('width',1),('sha256','0'*64)]:
            artifact=self.proof();artifact[field]=value
            with self.assertRaises(ValueError):png_picture_health(artifact)

    def test_business_rejection_keeps_verified_sdk_record_and_no_unknown(self):
        backend=object.__new__(OfficialGalleryBackend);backend.directory=self.root;backend.sequence=1
        backend.unknown=False;artifact=self.proof();record={'readback':{'view':{'page':'color'}},'artifact':{'artifacts':[artifact]}}
        native_record=self.root/'operation-0001.verified.json';native_record.write_text(json.dumps(record))
        before=native_record.read_bytes()
        with patch.object(OfficialColorPreparationBackend,'_write',new=AsyncMock(return_value={'success':True})) as native:
            with self.assertRaisesRegex(ValueError,'Media Offline'):
                asyncio.run(backend._write(tool='gallery_stills',action='export_grade',params={}))
        native.assert_awaited_once();self.assertEqual(native_record.read_bytes(),before)
        self.assertFalse(backend.unknown);self.assertFalse(list(self.root.glob('*.unknown.json')))
        evidence=json.loads((self.root/'operation-0001.image-health.json').read_text())
        self.assertEqual(evidence['status'],'rejected_known_media_offline')
        self.assertEqual(backend.metadata,record['readback'])

    def test_nonexport_operation_does_not_claim_image_health(self):
        backend=object.__new__(OfficialGalleryBackend);backend.directory=self.root;backend.sequence=1
        (self.root/'operation-0001.verified.json').write_text(json.dumps({'readback':{'view':{'page':'color'}}}))
        with patch.object(OfficialColorPreparationBackend,'_write',new=AsyncMock(return_value={'success':True})):
            self.assertEqual(asyncio.run(backend._write('resolve_control','open_page',{})),{'success':True})
        self.assertFalse(list(self.root.glob('*.image-health.json')))
