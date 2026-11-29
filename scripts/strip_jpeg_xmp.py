#!/usr/bin/env python3
"""Losslessly strip embedded XMP and Photoshop APP13 metadata from JPEG files.

JPEG image scan data, EXIF APP1 data, and ICC profiles are copied byte-for-byte.
"""

from __future__ import annotations

import argparse
from pathlib import Path


XMP_STANDARD = b"http://ns.adobe.com/xap/1.0/\x00"
XMP_EXTENDED = b"http://ns.adobe.com/xmp/extension/\x00"
PHOTOSHOP_APP13 = b"Photoshop 3.0\x00"


def strip_metadata(source: Path, destination: Path) -> dict[str, int]:
    data = source.read_bytes()
    if not data.startswith(b"\xff\xd8"):
        raise ValueError(f"Not a JPEG file: {source}")

    output = bytearray(data[:2])
    position = 2
    removed_xmp = 0
    removed_app13 = 0

    while position < len(data):
        marker_start = position
        if data[position] != 0xFF:
            raise ValueError(f"Malformed JPEG marker at byte {position}: {source}")

        while position < len(data) and data[position] == 0xFF:
            position += 1
        if position >= len(data):
            raise ValueError(f"Truncated JPEG marker: {source}")

        marker = data[position]
        position += 1

        if marker == 0xDA:  # Start of Scan: preserve the compressed image verbatim.
            output.extend(data[marker_start:])
            break

        if marker in {0x01, 0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
            output.extend(data[marker_start:position])
            if marker == 0xD9:
                break
            continue

        if position + 2 > len(data):
            raise ValueError(f"Truncated JPEG segment length: {source}")
        segment_length = int.from_bytes(data[position : position + 2], "big")
        segment_end = position + segment_length
        if segment_length < 2 or segment_end > len(data):
            raise ValueError(f"Invalid JPEG segment length: {source}")

        payload = data[position + 2 : segment_end]
        is_xmp = marker == 0xE1 and (
            payload.startswith(XMP_STANDARD) or payload.startswith(XMP_EXTENDED)
        )
        is_photoshop = marker == 0xED and payload.startswith(PHOTOSHOP_APP13)

        if is_xmp:
            removed_xmp += 1
        elif is_photoshop:
            removed_app13 += 1
        else:
            output.extend(data[marker_start:segment_end])
        position = segment_end

    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(output)
    return {
        "removed_xmp": removed_xmp,
        "removed_app13": removed_app13,
        "source_bytes": len(data),
        "destination_bytes": len(output),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    result = strip_metadata(args.source, args.destination)
    print(result)


if __name__ == "__main__":
    main()
