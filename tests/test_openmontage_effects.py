import copy
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from scripts import openmontage_effects as effects


class DissolveFixture:
    def setUp(self):
        self.items = [{"id": f"item-{i}", "start": 100 + i * 24, "end": 124 + i * 24, "duration": 24} for i in range(3)]
        self.shots = [{"candidate_id": f"clip:attempt:{i}", "source_path": f"/local/{i}.mov", "source_sha256": "source"} for i in range(3)]
        self.receipt = {"timeline_fps": 24, "timeline_items": self.items, "shots": self.shots}
        self.current = {"start_frame": 100, "end_frame": 172}
        self.candidates = [{"timeline_item_id": f"item-{i}", "media_pool_item_id": f"media-{i}",
            "record_start_frame": item["start"], "record_end_frame": item["end"],
            "source_start_frame": 48, "source_end_frame": 72} for i, item in enumerate(self.items)]
        self.media = [{"id": f"media-{i}", "file_path": f"/local/{i}.mov", "fps": "24", "frames": "240"} for i in range(3)]
        self.limits = {f"clip:attempt:{i}": {"start_seconds": 1, "end_seconds": 4,
            "relative_path": f"{i}.mov", "source_sha256": "source"} for i in range(3)}
        self.requests = [{"after_cut": 1, "kind": "cross_dissolve", "duration_frames": 12}]

    def compile(self):
        return effects.compile_dissolves(self.receipt, self.current, self.candidates, self.media, self.limits, self.requests)


class DissolvePlanTests(DissolveFixture, unittest.TestCase):
    def test_exact_even_odd_and_mixed_fps_handle_math(self):
        row = self.compile()[0]
        self.assertEqual((row["at_frame"], row["start_frame"], row["end_frame"]), (124, 118, 130))
        self.assertEqual(row["left"]["required_handle_frames"], 6)
        self.requests[0]["duration_frames"] = 13
        self.media[0]["fps"] = "30"
        row = self.compile()[0]
        self.assertEqual((row["start_frame"], row["end_frame"]), (118, 131))
        self.assertEqual(row["left"]["required_handle_frames"], 9)
        self.assertEqual(row["right"]["required_handle_frames"], 6)

    def test_missing_indexed_handles_do_not_fall_back_to_whole_media(self):
        for side, key, value in ((0, "end_seconds", 3), (1, "start_seconds", 2)):
            with self.subTest(side=side):
                original = copy.deepcopy(self.limits)
                self.limits[f"clip:attempt:{side}"][key] = value
                with self.assertRaisesRegex(ValueError, "insufficient indexed source handles"):
                    self.compile()
                self.limits = original

    def test_unsupported_duplicate_missing_or_malformed_requests(self):
        cases = [[], [self.requests[0], self.requests[0]], [{**self.requests[0], "after_cut": 3}],
            [{**self.requests[0], "after_cut": True}], [{**self.requests[0], "duration_frames": 1}],
            [{**self.requests[0], "duration_frames": 12.0}], [{**self.requests[0], "kind": "wipe"}],
            [{**self.requests[0], "provider": "alternate-renderer"}]]
        for requests in cases:
            with self.subTest(requests=requests), self.assertRaises(ValueError):
                self.requests = requests
                self.compile()

    def test_overlapping_transition_regions_are_rejected(self):
        self.requests = [{"after_cut": i, "kind": "cross_dissolve", "duration_frames": 26} for i in (1, 2)]
        with self.assertRaisesRegex(ValueError, "overlap"):
            self.compile()

    def test_source_record_and_ending_changes_are_rejected(self):
        for target, key, value in ((self.candidates[0], "timeline_item_id", "other"),
                (self.candidates[0], "record_start_frame", 101), (self.media[0], "file_path", "/other/0.mov"),
                (self.current, "end_frame", 173), (self.limits["clip:attempt:0"], "source_sha256", "other"),
                (self.media[0], "fps", "nan")):
            with self.subTest(key=key):
                previous = target[key]
                target[key] = value
                with self.assertRaises(ValueError):
                    self.compile()
                target[key] = previous


class DissolveArchiveTests(DissolveFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.original = self.root / "Original.drp"
        self.target = self.root / "Effects.drp"
        self.xml = '<Sm2SequenceContainer DbId="offline-sequence"><VideoTrackVec><Element><Sm2TiTrack><Items>'
        for item, candidate, shot in zip(self.items, self.candidates, self.shots):
            self.xml += (f'<Element><Sm2TiVideoClip DbId="{item["id"]}"><Start>{item["start"]}</Start>'
                f'<Duration>24</Duration><In>48</In><MediaFilePath>{shot["source_path"]}</MediaFilePath>'
                '<EffectFiltersBA>existing-grade-and-effects</EffectFiltersBA></Sm2TiVideoClip></Element>')
        self.xml += '</Items></Sm2TiTrack></Element></VideoTrackVec><AudioTrackVec>original-audio</AudioTrackVec></Sm2SequenceContainer>'
        self.write_archive(self.original, self.xml)
        self.sequence = effects.select_exported_sequence(self.original, self.receipt, self.candidates)
        self.effect = self.compile()[0]
        self.authored = [{"transitionDbId": "new-transition"}]

    def write_archive(self, path, xml, **changes):
        entries = {"project.xml": b"unchanged-project", "SeqContainer/working.xml": xml.encode(),
            "SeqContainer/original.xml": b'<Sm2SequenceContainer DbId="original"/>', "Gallery.xml": b"unchanged-gallery"}
        entries.update(changes)
        with ZipFile(path, "w") as archive:
            for name, data in entries.items():
                archive.writestr(name, data)

    def add_transition(self, *, identity="new-transition", start=118, pretty="Cross Dissolve"):
        root = ET.fromstring(self.xml)
        items = root.find("./VideoTrackVec/Element/Sm2TiTrack/Items")
        transition = ET.fromstring(f'<Element><Sm2TiTransition DbId="{identity}"><PrettyType>{pretty}</PrettyType>'
            f'<Start>{start}</Start><Duration>12</Duration><AlignmentType>2</AlignmentType></Sm2TiTransition></Element>')
        items.insert(1, transition)
        return ET.tostring(root).decode()

    def verify(self):
        return effects.verify_authored_project(self.original, self.target, self.sequence, [self.effect], self.authored)

    def test_exported_sequence_uses_exact_clip_ids_not_live_timeline_id(self):
        self.assertEqual(self.sequence["timeline_uuid"], "offline-sequence")
        self.receipt["timeline_items"][0]["id"] = "different"
        with self.assertRaisesRegex(ValueError, "uniquely"):
            effects.select_exported_sequence(self.original, self.receipt, self.candidates)

    def write_native_timeline(self, xml=None, **extra):
        xml = xml or self.xml
        for i in range(3):
            xml = xml.replace(f'DbId="item-{i}"', f'DbId="exported-{i}"')
        with ZipFile(self.target, "w") as archive:
            archive.writestr("project.xml", "native project metadata")
            archive.writestr("MpFolder/root.xml", "native media pool metadata")
            archive.writestr("SeqContainer/native.xml", xml)
            for name, data in extra.items():
                archive.writestr(name, data)

    def test_native_export_cloned_ids_bind_without_rewriting_archive_or_live_basis(self):
        self.write_native_timeline()
        original, basis = self.target.read_bytes(), copy.deepcopy(self.receipt)
        value = effects.bind_exported_timeline(self.target, self.receipt, self.candidates)
        self.assertEqual(value["live_to_exported_item_ids"], {f"item-{i}": f"exported-{i}" for i in range(3)})
        self.assertEqual(value["entry"], "SeqContainer/native.xml")
        self.assertEqual(self.target.read_bytes(), original)
        self.assertEqual(self.receipt, basis)

    def test_native_export_requires_one_sequence_and_unique_ids(self):
        self.write_native_timeline(**{"SeqContainer/extra.xml": self.xml})
        with self.assertRaisesRegex(ValueError, "exactly one"):
            effects.bind_exported_timeline(self.target, self.receipt, self.candidates)
        self.write_native_timeline(self.xml.replace('DbId="item-1"', 'DbId="item-0"'))
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            effects.bind_exported_timeline(self.target, self.receipt, self.candidates)

    def test_native_export_rejects_unknown_items_and_any_source_or_range_change(self):
        for xml in (self.xml.replace("<In>48</In>", "<In>49</In>", 1),
                self.xml.replace("/local/0.mov", "/other/0.mov"),
                self.xml.replace("<Start>100</Start>", "<Start>101</Start>"),
                self.xml.replace("<Duration>24</Duration>", "<Duration>25</Duration>", 1),
                self.xml.replace("Sm2TiVideoClip", "Sm2TiGenerator")):
            self.write_native_timeline(xml)
            with self.subTest(xml=xml), self.assertRaises(ValueError):
                effects.bind_exported_timeline(self.target, self.receipt, self.candidates)

    def test_native_export_cannot_rebind_a_changed_live_candidate(self):
        self.write_native_timeline()
        for key, value in (("timeline_item_id", "other"), ("record_end_frame", 125)):
            candidates = copy.deepcopy(self.candidates)
            candidates[0][key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "source/range"):
                effects.bind_exported_timeline(self.target, self.receipt, candidates)

    def test_resolve_cpp_grade_tags_are_read_without_changing_export_bytes(self):
        self.xml = self.xml.replace("<EffectFiltersBA>", '<ListMgt::LmVersionTable DbId="grade"><T4c6973744d6774/>'
            '</ListMgt::LmVersionTable><EffectFiltersBA>', 1)
        self.write_archive(self.original, self.xml)
        original = self.original.read_bytes()
        self.sequence = effects.select_exported_sequence(self.original, self.receipt, self.candidates)
        self.assertEqual(self.original.read_bytes(), original)
        # The test writer uses ElementTree only on a separate inspection tree.
        root = effects._parse_sequence(self.xml.encode())
        items = root.find("./VideoTrackVec/Element/Sm2TiTrack/Items")
        items.insert(1, ET.fromstring('<Element><Sm2TiTransition DbId="new-transition"><PrettyType>Cross Dissolve</PrettyType>'
            '<Start>118</Start><Duration>12</Duration><AlignmentType>2</AlignmentType></Sm2TiTransition></Element>'))
        authored_xml = ET.tostring(root).decode()
        self.write_archive(self.target, authored_xml)
        self.assertEqual(self.verify()["transition_count"], 1)
        self.write_archive(self.target, authored_xml.replace('DbId="grade"', 'DbId="changed-grade"'))
        with self.assertRaisesRegex(ValueError, "changed existing"):
            self.verify()

    def test_offline_verified_does_not_claim_native_or_visual_success(self):
        self.write_archive(self.target, self.add_transition())
        value = self.verify()
        self.assertEqual(value["status"], "offline_structure_verified")
        self.assertEqual(value["transition_count"], 1)
        self.assertFalse(value["native_import_verified"])
        self.assertFalse(value["visual_effect_verified"])

    def test_changed_existing_content_or_other_sequence_fails(self):
        changes = [self.add_transition().replace("existing-grade-and-effects", "changed", 1),
            self.add_transition().replace("original-audio", "new-audio"),
            self.add_transition().replace("<In>48</In>", "<In>49</In>", 1)]
        for xml in changes:
            with self.subTest(xml=xml), self.assertRaisesRegex(ValueError, "changed existing"):
                self.write_archive(self.target, xml)
                self.verify()
        self.write_archive(self.target, self.add_transition(), **{"Gallery.xml": b"changed"})
        with self.assertRaisesRegex(ValueError, "other project"):
            self.verify()

    def test_non_whitespace_mixed_content_is_preserved(self):
        self.xml = self.xml.replace("</EffectFiltersBA>", "</EffectFiltersBA>meaningful-tail", 1)
        self.write_archive(self.original, self.xml)
        self.write_archive(self.target, self.add_transition())
        self.assertEqual(self.verify()["transition_count"], 1)
        self.write_archive(self.target, self.add_transition().replace("meaningful-tail", "changed-tail"))
        with self.assertRaisesRegex(ValueError, "changed existing"):
            self.verify()

    def test_jszip_added_empty_directory_is_not_a_changed_project_file(self):
        self.write_archive(self.target, self.add_transition(), **{"SeqContainer/": b""})
        self.assertEqual(self.verify()["transition_count"], 1)
        self.write_archive(self.target, self.add_transition(), **{"new-project-data": b""})
        with self.assertRaisesRegex(ValueError, "other project"):
            self.verify()
        self.write_archive(self.target, self.add_transition(), **{"SeqContainer/": b"hidden-data"})
        with self.assertRaisesRegex(ValueError, "unexpected data"):
            self.verify()

    def test_missing_extra_or_changed_transition_fails(self):
        for xml in (self.xml, self.add_transition(identity="different"), self.add_transition(start=119),
                self.add_transition(pretty="Dip To Color")):
            with self.subTest(xml=xml), self.assertRaises(ValueError):
                self.write_archive(self.target, xml)
                self.verify()

    def test_existing_transition_ambiguous_sequence_and_source_trim_refused(self):
        self.write_archive(self.original, self.add_transition())
        with self.assertRaisesRegex(ValueError, "existing generators"):
            effects.select_exported_sequence(self.original, self.receipt, self.candidates)
        self.write_archive(self.original, self.xml, **{"SeqContainer/other.xml": self.xml.encode()})
        with self.assertRaisesRegex(ValueError, "uniquely"):
            effects.select_exported_sequence(self.original, self.receipt, self.candidates)
        self.write_archive(self.original, self.xml.replace("<In>48</In>", "<In>49</In>", 1))
        with self.assertRaisesRegex(ValueError, "native source/range"):
            effects.select_exported_sequence(self.original, self.receipt, self.candidates)

    def imported_fixture(self, xml=None):
        self.write_archive(self.target, xml or self.add_transition())
        probes = [{"item": copy.deepcopy(row), "media": {"id": f"media-{i}"}} for i, row in enumerate(self.items)]
        probes.insert(1, {"item": {"id": "new-transition", "name": "localized transition", "start": 118,
            "end": 130, "duration": 12}, "media": {"id": None}})
        return probes

    def verify_imported(self, probes):
        return effects.verify_imported_sequence(self.target, self.current, probes,
            self.receipt, self.candidates, [self.effect])

    def test_native_transition_is_not_offline_source_and_uses_raw_indices(self):
        result = self.verify_imported(self.imported_fixture())
        self.assertEqual([row["item_index"] for row in result["clips"]], [0, 2, 3])
        self.assertEqual(result["offline_source_clips"], 0)
        self.assertEqual(result["transition_count"], 1)
        self.assertFalse(result["visual_effect_verified"])

    def test_transition_name_cannot_hide_missing_source_or_wrong_media(self):
        for identity in (None, "wrong-media"):
            probes = self.imported_fixture()
            probes[2]["item"]["name"] = "Cross Dissolve"
            probes[2]["media"]["id"] = identity
            with self.subTest(identity=identity), self.assertRaises(ValueError):
                self.verify_imported(probes)

    def test_native_unknown_item_trim_range_and_wrong_effect_refused(self):
        for xml in (self.add_transition().replace("Sm2TiTransition", "Sm2TiGenerator"),
                self.add_transition().replace("<In>48</In>", "<In>49</In>", 1),
                self.add_transition(start=119), self.add_transition(pretty="Dip To Color")):
            probes = self.imported_fixture(xml)
            with self.subTest(xml=xml), self.assertRaises(ValueError):
                self.verify_imported(probes)

    def test_native_identity_ambiguity_and_ending_refused(self):
        probes = self.imported_fixture()
        self.write_archive(self.target, self.add_transition(), **{"SeqContainer/other.xml": self.add_transition().encode()})
        with self.assertRaisesRegex(ValueError, "uniquely"):
            self.verify_imported(probes)
        self.imported_fixture()
        self.current["end_frame"] += 1
        with self.assertRaisesRegex(ValueError, "ending changed"):
            self.verify_imported(probes)


class DissolveCaptureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name) / "capture"
        self.current = {"id": "timeline", "name": "New effect variant"}
        self.items = [{"id": "left", "start": 100, "end": 124}, {"id": "transition"},
            {"id": "right", "start": 124, "end": 148}]
        self.verified = {"status": "native_effect_structure_verified", "clips": [
            {"item": self.items[0]}, {"item": self.items[2]}]}
        self.effects = [{"after_cut": 1, "start_frame": 118, "end_frame": 130}]
        self.tc = "00:00:04:04"
        self.page = "deliver"
        self.calls = []
        self.wrong_item = False
        self.changed_layout = False
        self.export_fails = False

    async def call(self, tool, action, params=None):
        self.calls.append((tool, action, params))
        if action == "get_current":
            return copy.deepcopy(self.current)
        if action == "get_items":
            return {"items": [] if self.changed_layout else copy.deepcopy(self.items)}
        if action == "get_current_timecode":
            return {"timecode": self.tc}
        if action == "set_current_timecode":
            self.tc = params["timecode"]
            return {"success": True}
        if action == "get_page":
            return {"page": self.page}
        if action == "open_page":
            self.page = params["page"]
            return {"success": True}
        if action == "get_current_video_item":
            hh, mm, ss, ff = map(int, self.tc.split(":"))
            frame = ((hh * 60 + mm) * 60 + ss) * 24 + ff
            return {"id": "unrelated" if self.wrong_item else "left" if frame < 130 else "right"}
        if action == "export_frame_as_still":
            if self.export_fails:
                return {"success": False}
            Path(params["path"]).write_bytes(b"synthetic native-export fixture")
            return {"success": True}
        self.fail("unexpected operation " + action)

    async def capture(self):
        return await effects.capture_dissolve_frames(self.call, self.current, self.items,
            self.verified, self.effects, 24, self.output)

    async def test_transition_can_select_left_clip_after_cut_without_faking_source(self):
        frames = await self.capture()
        self.assertEqual([row["record_frame"] for row in frames], [117, 118, 124, 129, 130])
        self.assertEqual([row["inside_transition"] for row in frames], [False, True, True, True, False])
        self.assertTrue(all(row["source"] == "resolve_timeline_composite" for row in frames))
        self.assertTrue(all(not row["visual_effect_verified"] for row in frames))
        self.assertEqual((self.tc, self.page), ("00:00:04:04", "deliver"))

    async def test_unrelated_clip_or_failed_export_restores_page_and_playhead(self):
        self.wrong_item = True
        with self.assertRaisesRegex(ValueError, "unrelated"):
            await self.capture()
        self.assertEqual((self.tc, self.page), ("00:00:04:04", "deliver"))
        self.assertFalse(list(self.output.iterdir()))

    async def test_changed_layout_stops_before_capture(self):
        self.changed_layout = True
        with self.assertRaisesRegex(ValueError, "layout changed"):
            await self.capture()
        self.assertFalse(self.output.exists())

    async def test_export_failure_retained_and_never_retried(self):
        self.export_fails = True
        with self.assertRaisesRegex(ValueError, "export failed"):
            await self.capture()
        self.assertEqual(sum(action == "export_frame_as_still" for _, action, _ in self.calls), 1)
        self.assertEqual((self.tc, self.page), ("00:00:04:04", "deliver"))
        with self.assertRaises(FileExistsError):
            await self.capture()


class DissolvePreparationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = DissolveArchiveTests("test_offline_verified_does_not_claim_native_or_visual_success")
        self.fixture.setUp()
        self.addCleanup(self.fixture.temp.cleanup)
        self.job = self.fixture.root / "work/openmontage-app-test"
        self.job.mkdir(parents=True)
        self.live = (self.fixture.current, self.fixture.candidates,
            [{"transform": {"RotationAngle": 0}, "crop": {}} for _ in range(3)])
        self.checked = {"candidates": [{"picture_repair": {"transform_after": row["transform"],
            "crop_after": row["crop"]}} for row in self.live[2]]}
        self.calls, self.author_calls = [], []

    async def call(self, tool, action, params=None):
        self.calls.append((tool, action, params))
        if action == "phase18a_inventory_snapshot":
            return {"clips": self.fixture.media}
        if action == "export_timeline_checked":
            self.assertEqual((tool, params["format"]), ("timeline", "drt"))
            self.fixture.write_native_timeline()
            Path(params["path"]).write_bytes(self.fixture.target.read_bytes())
            return {"success": True}
        self.assertEqual((tool, action), ("project_manager", "export_project"))
        Path(params["path"]).write_bytes(self.fixture.original.read_bytes())
        return {"success": True}

    async def advanced(self, action, args, *, tool):
        self.author_calls.append((action, args, tool))
        self.assertEqual((action, tool), ("place_transition", "drp"))
        xml = self.fixture.add_transition()
        for i in range(3):
            xml = xml.replace(f'DbId="item-{i}"', f'DbId="exported-{i}"')
        with ZipFile(args["drpPath"]) as archive:
            entries = {name: archive.read(name) for name in archive.namelist()}
        entries["SeqContainer/native.xml"] = xml.encode()
        with ZipFile(args["outputPath"], "w") as archive:
            for name, data in entries.items():
                archive.writestr(name, data)
        return {"transitionDbId": "new-transition", "timelineUuid": "offline-sequence", "track": 1,
            "outputPath": args["outputPath"], "atFrame": 124, "start": 118, "durationFrames": 12}

    async def prepare(self, *, live=None, advanced=None):
        receipt = {**self.fixture.receipt, "project": {"name": "Parent"}}
        with (patch.object(effects, "checked_picture", return_value=self.checked),
              patch.object(effects, "inspect_live", new=AsyncMock(side_effect=live or [self.live] * 3)),
              patch.object(effects, "indexed_limits", return_value=self.fixture.limits)):
            return await effects.prepare_dissolves(self.call, advanced or self.advanced, self.fixture.root,
                self.job, {}, receipt, "sha", self.fixture.requests)

    async def test_missing_picture_stops_without_export_or_authoring(self):
        call, advanced = AsyncMock(), AsyncMock()
        with patch.object(effects, "checked_picture", return_value=None):
            with self.assertRaisesRegex(ValueError, "picture checks"):
                await effects.prepare_dissolves(call, advanced, Path("/workspace"), Path("/workspace/work/job"), {}, {}, "sha", [])
        call.assert_not_awaited()
        advanced.assert_not_awaited()

    async def test_preparation_reuses_author_without_live_edits_or_approval(self):
        value = await self.prepare()
        self.assertEqual(value["status"], "effects_prepared_pending_native_import")
        self.assertEqual(value["offline_verification"]["transition_count"], 1)
        self.assertFalse(value["live_timeline_modified"])
        self.assertFalse(value["native_import_verified"])
        self.assertFalse(value["visual_effect_verified"])
        self.assertFalse(value["final_film"])
        self.assertEqual(json.loads(Path(value["receipt_path"]).read_text()), value)
        self.assertEqual([action for _, action, _ in self.calls], ["phase18a_inventory_snapshot", "export_project", "export_timeline_checked"])
        self.assertEqual(Path(value["prepared_timeline"]).suffix, ".drt")
        self.assertEqual(Path(value["project_backup"]).suffix, ".drp")
        self.assertEqual(value["effects"][0]["left"]["timeline_item_id"], "item-0")
        self.assertEqual(value["exported_effects"][0]["left"]["timeline_item_id"], "exported-0")
        self.assertNotEqual(self.author_calls[0][1]["drpPath"], self.author_calls[0][1]["outputPath"])
        self.assertFalse((self.job / "effects-current.json").exists())

    async def test_changed_parent_retains_failed_receipt_without_activation(self):
        changed = copy.deepcopy(self.live)
        changed[0]["end_frame"] += 1
        with self.assertRaisesRegex(ValueError, "changed during"):
            await self.prepare(live=[self.live, self.live, changed])
        operations = list(self.job.glob("effects-*/operation.json"))
        self.assertEqual(len(operations), 1)
        self.assertEqual(json.loads(operations[0].read_text())["status"], "failed")
        self.assertFalse((self.job / "effects-current.json").exists())

    async def test_wrong_author_receipt_and_cancellation_do_not_retry(self):
        for error in (ValueError("author unavailable"), asyncio.CancelledError()):
            author = AsyncMock(side_effect=error)
            with self.subTest(error=error), self.assertRaises(type(error)):
                await self.prepare(advanced=author)
            author.assert_awaited_once()
        values = [json.loads(path.read_text()) for path in self.job.glob("effects-*/operation.json")]
        self.assertEqual({value["status"] for value in values}, {"failed", "cancelled"})
        self.assertTrue(all(not value["native_import_verified"] for value in values))

    async def test_wrong_author_target_is_not_accepted(self):
        async def wrong(action, args, *, tool):
            result = await self.advanced(action, args, tool=tool)
            return {**result, "timelineUuid": "other"}
        with self.assertRaisesRegex(ValueError, "different target"):
            await self.prepare(advanced=wrong)

    async def test_parent_changed_before_drt_export_stops_without_authoring(self):
        changed = copy.deepcopy(self.live)
        changed[0]["end_frame"] += 1
        with self.assertRaisesRegex(ValueError, "before native timeline export"):
            await self.prepare(live=[self.live, changed])
        self.assertFalse(self.author_calls)
        self.assertEqual([action for _, action, _ in self.calls], ["phase18a_inventory_snapshot", "export_project"])

    async def test_failed_exports_are_retained_and_not_retried(self):
        actual = self.call
        for failed in ("export_project", "export_timeline_checked"):
            self.calls = []
            async def export_failure(tool, action, params=None):
                if action == failed:
                    self.calls.append((tool, action, params))
                    return {"success": False}
                return await actual(tool, action, params)
            with patch.object(self, "call", new=export_failure):
                with self.subTest(failed=failed), self.assertRaisesRegex(ValueError, "did not export"):
                    await self.prepare()
            self.assertEqual(sum(action == failed for _, action, _ in self.calls), 1)
        self.assertFalse(self.author_calls)
        self.assertTrue(all(json.loads(path.read_text())["status"] == "failed"
            for path in self.job.glob("effects-*/operation.json")))


class DissolveExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = DissolvePreparationTests("test_preparation_reuses_author_without_live_edits_or_approval")
        fixture.setUp()
        self.addCleanup(fixture.fixture.temp.cleanup)
        self.fixture = fixture.fixture
        self.job, self.before = fixture.job, fixture.live
        for index, row in enumerate(self.before[1]):
            row["item_index"] = index
        self.prepared = await fixture.prepare()
        self.receipt = {**self.fixture.receipt, "project": {"name": "Parent"}}
        self.phase = "parent"
        self.imported = False
        self.child_name = "Effects-1"
        self.custom = "1"
        self.calls = []
        self.import_error = None
        self.bad_media = self.changed_trim = self.changed_grade = False
        self.auto_archive = self.unexplained_archive = False
        self.archives = []
        self.audio = []
        self.bad_audio_media = False
        self.parent_items = copy.deepcopy(self.fixture.items)
        self.child_items = [{**row, "id": f"native-{index}"} for index, row in enumerate(self.parent_items)]
        self.child_items.insert(1, {"id": "imported-transition", "start": 118, "end": 130, "duration": 12})

    async def call(self, tool, action, params=None):
        self.calls.append((tool, action, params))
        if action == "phase18a_inventory_snapshot":
            return {"clips": self.fixture.media}
        if action == "get_setting":
            return {"settings": {"useCustomSettings": "0" if self.phase == "parent" else self.custom,
                "timelineFrameRate": "24", "timelineResolutionWidth": "1920"}}
        if action == "list":
            rows = [{"id": "parent", "name": "Parent", "index": 1}]
            if self.imported:
                rows.append({"id": "child", "name": self.child_name, "index": 2})
            return {"timelines": rows + copy.deepcopy(self.archives)}
        if action == "import_timeline_checked":
            self.imported = True
            if self.import_error:
                raise self.import_error
            return {"success": True, "created_new": True, "id": "child", "name": self.child_name,
                "media": {"offline": 1}, "warning": "transition has no media pool object"}
        if action == "set_current":
            self.phase = "child" if params["index"] == 2 else "parent"
            return {"success": True}
        if action == "get_current":
            return {**self.fixture.current, "id": self.phase,
                "name": "Parent" if self.phase == "parent" else self.child_name}
        if action == "get_items":
            return {"items": copy.deepcopy(self.child_items if self.phase == "child" else self.parent_items)}
        if action in {"get_unique_id", "get_media_pool_item", "grade_boundary_report"}:
            if params["track_type"] == "audio":
                if action == "get_unique_id":
                    return {"id": "audio-parent" if self.phase == "parent" else "audio-child"}
                return {"id": "wrong-soundtrack" if self.phase == "child" and self.bad_audio_media else "soundtrack"}
            index = params["item_index"]
            items = self.child_items if self.phase == "child" else self.parent_items
            item = items[index]
            if action == "get_unique_id":
                return {"id": item["id"]}
            if action == "grade_boundary_report":
                return {"item": {"id": item["id"], "node_graph": {"count": 2 if self.phase == "child" and self.changed_grade else 1}}}
            source_index = index - 1 if self.phase == "child" and index > 1 else index
            return {"id": None if item["id"] == "imported-transition" or self.bad_media else f"media-{source_index}"}
        if action in {"get_source_start_frame", "get_source_end_frame", "get_right_offset"}:
            if action == "get_right_offset":
                return {"offset": 168}
            return {"frame": 48 if action == "get_source_start_frame" else
                73 if self.phase == "child" and self.changed_trim else 72}
        if action == "export_project":
            xml = self.fixture.add_transition(identity="imported-transition")
            for i in range(3):
                xml = xml.replace(f'DbId="item-{i}"', f'DbId="native-{i}"')
            self.fixture.write_archive(Path(params["path"]), xml)
            return {"success": True}
        if action == "set_setting":
            self.custom = params["value"]
            if self.auto_archive or self.unexplained_archive:
                self.archives.append({"id": "archive", "name": self.child_name + "_archived_v02", "index": 3})
            if self.auto_archive:
                return {"success": True, "_versioning": {"archived": True, "archived_version": 2,
                    "analysis_run_id": params["analysis_run_id"]}}
            return {"success": True}
        if action == "list_versions":
            return {"versions": [{"version": 2, "archived_timeline_name": "Effects-1_archived_v02"}]}
        if action == "set_name":
            self.child_name = params["name"]
            return {"success": True}
        if action == "get_transform":
            return {"RotationAngle": 0}
        if action == "get_crop":
            return {}
        self.fail("unexpected native execution operation " + action)

    async def restore(self, call, receipt):
        self.phase = "parent"

    async def audio_tracks(self, call):
        if not self.audio:
            return []
        return [{"index": 1, "items": [{"id": "audio-parent" if self.phase == "parent" else "audio-child",
            "name": "same music name", "start": 100, "end": 172, "duration": 72}]}]

    async def execute(self, *, before=None):
        with (patch.object(effects, "checked_picture", return_value={"verified": True}),
              patch.object(effects, "inspect_live", new=AsyncMock(return_value=before or self.before)),
              patch.object(effects, "indexed_limits", return_value=self.fixture.limits),
              patch.object(effects, "open_working_copy", side_effect=self.restore),
              patch("scripts.openmontage_audio.source_snapshot", new=AsyncMock(return_value={"source": "unchanged"})),
              patch("scripts.openmontage_audio.audio_tracks", side_effect=self.audio_tracks),
              patch("scripts.openmontage_style.read_pipeline", new=AsyncMock(return_value={"colorScienceMode": "davinciYRGB"})),
              patch.object(effects, "capture_dissolve_frames", new=AsyncMock(return_value=[]))):
            return await effects.execute_prepared_dissolves(self.call, self.job, {}, self.receipt,
                "sha", self.prepared["receipt_path"])

    async def test_single_import_binds_actual_name_ids_raw_indices_without_approval(self):
        result = await self.execute()
        self.assertEqual(result["status"], "native_effect_variant_pending_review")
        self.assertTrue(result["native_import_verified"])
        self.assertTrue(result["original_and_parent_unchanged"])
        self.assertFalse(result["visual_effect_verified"])
        self.assertFalse(result["canonical_job_created"])
        self.assertFalse(result["final_film"])
        self.assertEqual(result["import_response"]["name"], "Effects-1")
        self.assertTrue(result["working_timeline"]["name"].startswith("OpenMontage Effects "))
        self.assertEqual([row["item_index"] for row in result["review_candidates"]], [0, 2, 3])
        self.assertEqual(self.custom, "0")
        self.assertEqual(self.phase, "parent")
        self.assertEqual(json.loads(Path(result["receipt_path"]).read_text()), result)
        with self.assertRaises(FileExistsError):
            await self.execute()
        self.assertEqual(sum(action == "import_timeline_checked" for _, action, _ in self.calls), 1)

    async def test_lost_import_response_and_cancellation_never_replay_or_delete(self):
        self.import_error = RuntimeError("response lost after native creation")
        with self.assertRaisesRegex(RuntimeError, "response lost"):
            await self.execute()
        attempt = Path(self.prepared["receipt_path"]).with_name("import-attempt.json")
        self.assertEqual(json.loads(attempt.read_text())["status"], "failed_requires_inspection")
        self.assertTrue(self.imported)
        self.assertEqual(self.phase, "parent")
        with self.assertRaises(FileExistsError):
            await self.execute()
        self.assertEqual(sum(action == "import_timeline_checked" for _, action, _ in self.calls), 1)
        self.assertFalse(any(action in {"delete", "delete_clips", "import_from_drp"} for _, action, _ in self.calls))

    async def test_changed_parent_stops_before_import_or_attempt_creation(self):
        changed = copy.deepcopy(self.before)
        changed[0]["end_frame"] += 1
        with self.assertRaisesRegex(ValueError, "prepared parent"):
            await self.execute(before=changed)
        self.assertFalse(self.imported)
        self.assertFalse(Path(self.prepared["receipt_path"]).with_name("import-attempt.json").exists())

    async def test_missing_source_link_is_not_accepted_as_transition_warning(self):
        self.bad_media = True
        with self.assertRaisesRegex(ValueError, "no linked media"):
            await self.execute()
        self.assertEqual(self.phase, "parent")
        self.assertFalse(any(action == "set_name" for _, action, _ in self.calls))

    async def test_imported_range_changes_retain_failed_variant(self):
        self.changed_trim = True
        with self.assertRaisesRegex(ValueError, "source ranges"):
            await self.execute()
        self.assertTrue(self.imported)
        self.assertEqual(self.phase, "parent")

    async def test_imported_grade_changes_are_not_silently_accepted(self):
        self.changed_grade = True
        with self.assertRaisesRegex(ValueError, "grades or audio"):
            await self.execute()
        self.assertEqual(self.phase, "parent")
        self.assertFalse(any(action == "set_name" for _, action, _ in self.calls))

    async def test_native_cancellation_retains_attempt_and_restores_parent(self):
        self.import_error = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.execute()
        attempt = Path(self.prepared["receipt_path"]).with_name("import-attempt.json")
        self.assertEqual(json.loads(attempt.read_text())["status"], "failed_requires_inspection")
        self.assertTrue(self.imported)
        self.assertEqual(self.phase, "parent")

    async def test_bridge_archive_is_bound_to_its_version_receipt_not_another_import(self):
        self.auto_archive = True
        result = await self.execute()
        self.assertEqual(result["recoverable_archives"], self.archives)
        self.assertEqual(result["settings_mutation_response"]["_versioning"]["archived_version"], 2)
        self.assertEqual(sum(action == "import_timeline_checked" for _, action, _ in self.calls), 1)

    async def test_unexplained_archive_is_not_allowed_by_relaxed_timeline_counts(self):
        self.unexplained_archive = True
        with self.assertRaisesRegex(ValueError, "unexplained extra timeline"):
            await self.execute()
        self.assertEqual(self.phase, "parent")

    async def test_soundtrack_identity_is_preserved_across_cloned_audio_item_ids(self):
        self.audio = ["present"]
        result = await self.execute()
        self.assertEqual(result["audio_bindings"][0]["media_pool_item_id"], "soundtrack")
        self.assertEqual(result["audio"][0]["items"][0]["id"], "audio-child")

    async def test_same_audio_name_and_record_range_cannot_hide_wrong_source(self):
        self.audio = ["present"]
        self.bad_audio_media = True
        with self.assertRaisesRegex(ValueError, "grades or audio content"):
            await self.execute()
        self.assertEqual(self.phase, "parent")

    async def test_missing_project_backup_stops_before_native_import(self):
        Path(self.prepared["project_backup"]).unlink()
        with self.assertRaises(FileNotFoundError):
            await self.execute()
        self.assertFalse(self.imported)
