# Windows distribution contents

The MSI includes the two project-built Windows executables, project source
and installer files, Mac exchange contracts and their notices. The corresponding
source is distributed under the project's existing Apache-2.0 license. Retained
third-party notice texts and license originals are in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and
[installer/licenses](installer/licenses). The source and licensing provenance
of the copied Mac contract implementation is recorded in
[installer/mac-license-provenance.json](installer/mac-license-provenance.json).

Windows supplies .NET Framework and Windows Installer. WiX is used to build
and validate the package. Its executables and custom action libraries are
outside the package.

The Windows indexing workflow uses an externally installed CUDA Python runtime,
FFmpeg and ffprobe, Qwen and SigLIP2. The release contains no copies of their
executables, wheels, CUDA libraries, or model weights. Obtain those files from
their publishers under their respective terms. The installer does not fetch
those dependencies. Footage, generated indexes, logs, and machine-specific
configuration are excluded from both public artifacts.

The retained legacy scan utility has its own optional, checksum-verified
base runtime downloads. Its lock files identify the original publishers.
Those downloads are separate from the CUDA environment used for indexing.
