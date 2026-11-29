#!/usr/bin/env python3
"""Correct capture EXIF on A1 JPEG derivatives without re-encoding pixels."""

from __future__ import annotations

import argparse
import copy
from pathlib import Path

import piexif


CAPTURE_EXIF_TAGS = (
    piexif.ExifIFD.ExposureTime,
    piexif.ExifIFD.FNumber,
    piexif.ExifIFD.ExposureProgram,
    piexif.ExifIFD.ISOSpeedRatings,
    piexif.ExifIFD.SensitivityType,
    piexif.ExifIFD.RecommendedExposureIndex,
    piexif.ExifIFD.ExifVersion,
    piexif.ExifIFD.ShutterSpeedValue,
    piexif.ExifIFD.ApertureValue,
    piexif.ExifIFD.BrightnessValue,
    piexif.ExifIFD.ExposureBiasValue,
    piexif.ExifIFD.MaxApertureValue,
    piexif.ExifIFD.MeteringMode,
    piexif.ExifIFD.LightSource,
    piexif.ExifIFD.Flash,
    piexif.ExifIFD.FocalLength,
    piexif.ExifIFD.FocalPlaneXResolution,
    piexif.ExifIFD.FocalPlaneYResolution,
    piexif.ExifIFD.FocalPlaneResolutionUnit,
    piexif.ExifIFD.FileSource,
    piexif.ExifIFD.SceneType,
    piexif.ExifIFD.CustomRendered,
    piexif.ExifIFD.ExposureMode,
    piexif.ExifIFD.WhiteBalance,
    piexif.ExifIFD.DigitalZoomRatio,
    piexif.ExifIFD.FocalLengthIn35mmFilm,
    piexif.ExifIFD.SceneCaptureType,
    piexif.ExifIFD.Contrast,
    piexif.ExifIFD.Saturation,
    piexif.ExifIFD.Sharpness,
)


def jpeg_dimensions(path: Path) -> tuple[int, int]:
    data = path.read_bytes()
    position = 2
    sof_markers = {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
    while position + 4 <= len(data):
        if data[position] != 0xFF:
            raise ValueError(f"Malformed JPEG: {path}")
        while position < len(data) and data[position] == 0xFF:
            position += 1
        marker = data[position]
        position += 1
        if marker == 0xDA:
            break
        if marker in {0x01, 0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
            continue
        length = int.from_bytes(data[position : position + 2], "big")
        if marker in sof_markers:
            height = int.from_bytes(data[position + 3 : position + 5], "big")
            width = int.from_bytes(data[position + 5 : position + 7], "big")
            return width, height
        position += length
    raise ValueError(f"JPEG dimensions not found: {path}")


def correct_exif(
    target: Path,
    donor: Path,
    output: Path,
    capture_datetime: str,
    subsecond: str,
    lens_template: Path,
    software: str | None,
) -> None:
    target_exif = piexif.load(str(target))
    donor_exif = piexif.load(str(donor))
    template_exif = piexif.load(str(lens_template))

    result = copy.deepcopy(target_exif)
    result.setdefault("0th", {})
    result.setdefault("Exif", {})

    for tag in (piexif.ImageIFD.Make, piexif.ImageIFD.Model):
        value = donor_exif["0th"].get(tag) or template_exif["0th"].get(tag)
        if value is not None:
            result["0th"][tag] = value

    if software is not None:
        result["0th"][piexif.ImageIFD.Software] = software.encode("utf-8")

    for tag in CAPTURE_EXIF_TAGS:
        if tag in donor_exif["Exif"]:
            result["Exif"][tag] = donor_exif["Exif"][tag]

    for tag in (
        piexif.ExifIFD.BodySerialNumber,
        piexif.ExifIFD.LensSpecification,
        piexif.ExifIFD.LensModel,
    ):
        value = donor_exif["Exif"].get(tag) or template_exif["Exif"].get(tag)
        if value is not None:
            result["Exif"][tag] = value

    timestamp = capture_datetime.encode("ascii")
    offset = b"+08:00"
    result["Exif"][piexif.ExifIFD.DateTimeOriginal] = timestamp
    result["Exif"][piexif.ExifIFD.DateTimeDigitized] = timestamp
    result["Exif"][piexif.ExifIFD.OffsetTime] = offset
    result["Exif"][piexif.ExifIFD.OffsetTimeOriginal] = offset
    result["Exif"][piexif.ExifIFD.OffsetTimeDigitized] = offset
    result["Exif"][piexif.ExifIFD.SubSecTime] = subsecond.encode("ascii")
    result["Exif"][piexif.ExifIFD.SubSecTimeOriginal] = subsecond.encode("ascii")
    result["Exif"][piexif.ExifIFD.SubSecTimeDigitized] = subsecond.encode("ascii")

    width, height = jpeg_dimensions(target)
    result["Exif"][piexif.ExifIFD.PixelXDimension] = width
    result["Exif"][piexif.ExifIFD.PixelYDimension] = height

    output.parent.mkdir(parents=True, exist_ok=True)
    piexif.insert(piexif.dump(result), str(target), str(output))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("target", type=Path)
    parser.add_argument("donor", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--datetime", required=True)
    parser.add_argument("--subsecond", required=True)
    parser.add_argument("--lens-template", required=True, type=Path)
    parser.add_argument("--software")
    args = parser.parse_args()
    correct_exif(
        args.target,
        args.donor,
        args.output,
        args.datetime,
        args.subsecond,
        args.lens_template,
        args.software,
    )


if __name__ == "__main__":
    main()
