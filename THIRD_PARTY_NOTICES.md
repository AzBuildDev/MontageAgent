# Third-party notices

Montage Agent includes or connects to the following components. This file is an
attribution record and does not replace their license texts.

`packaging/release-dependencies.json` records direct integration revisions,
bundled versus separately installed components, and the runtime input files.
It travels with the allowlisted support source. It is not a complete transitive
dependency inventory or approval for public distribution.

The release-bound runtime license audit and technical review packet inventory
the exact selected Python and Node package declarations and evidence. They flag
items for qualified review and do not decide compatibility, attribution
sufficiency, source-delivery duties or permission for public distribution.

## DaVinci Resolve MCP

The source under `vendor/davinci-resolve-mcp` is based on
`samuelgursky/davinci-resolve-mcp` at upstream commit
`fcdb642d5329f31e9c1adbeb55f77cfd2471267b` and contains local modifications.
It is distributed under the MIT License. The upstream copyright and license are
preserved in `vendor/davinci-resolve-mcp/LICENSE`.

## OpenMontage

`scripts/openmontage_adapter.py` can call an external OpenMontage checkout at
revision `c36e41223e819441748817105635ac4036d41b10`. OpenMontage source code is
not copied into this repository or application bundle. Its verbatim AGPL-3.0
license text is preserved at `packaging/licenses/OpenMontage-AGPL-3.0.txt` and
is included in the App license resources. Users who install or modify the
external checkout must follow that license.

`scripts/openmontage_music_search.py` invokes that external checkout's
`tools.audio.pixabay_music.PixabayMusic` search and download methods. No upstream
music implementation or audio is embedded in the App. Acquired tracks retain
provider source, artist and license-summary links in the local catalog; those
links do not certify rights for a particular use. Public-distribution license
review remains required for the integrated application. The subprocess and
separate-interpreter boundary is recorded technical evidence; it does not by
itself decide whether the combined product is subject to AGPL-3.0 obligations.

## Local visual models

The application can download and run these external model weights:

- `mlx-community/Qwen3.5-9B-MLX-4bit`
- `mlx-community/gemma-4-12B-it-4bit`

Model weights are not distributed with Montage Agent. Their model cards and
licenses apply to each separate download.

## User-installed tools

Optional local reference vocal reduction uses Meta Demucs 4.0.1 (MIT), upstream
https://github.com/facebookresearch/demucs/tree/v4.0.1, and its fixed `htdemucs`
checkpoint `955717e8-8726e21a.th`. A reviewed pure-Python Demucs wheel rebuilt
from the PyPI 4.0.1 source archive is carried in the public support source so a
clean Mac does not need an unpinned source build. Its MIT text is preserved in
the wheel and at `packaging/licenses/Demucs-MIT.txt`; the wheel is not embedded
in the App. Other hash-locked packages and the model are downloaded only after
confirmation into an isolated local environment. PyTorch, TorchAudio, NumPy and
SoundFile retain their own package notices. Vocal reduction does not establish
rights to reference music or certify an accompaniment as free of speech/ambience.

Optional local beat estimation uses Librosa 0.11.0 by Brian McFee and the
Librosa development team, under the ISC License. It is installed separately
through `requirements-macos-beats.txt`, not embedded in the App. Its package
contains `LICENSE.md`; upstream is https://github.com/librosa/librosa.

Claude CLI, DaVinci Resolve, Node.js, Python and FFmpeg are not distributed with
the source repository. DaVinci Resolve is a Blackmagic Design product and its
name is used only to identify interoperability. FFmpeg binaries and their codec
licenses remain the responsibility of the user's installation.
