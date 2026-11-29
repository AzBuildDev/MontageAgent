# Review build and limits
Internal review only. Windows producer source plus the latest locally retained Mac authority snapshot; no Mac app binary.

Observed toolchain: Windows x64, PowerShell 5.1, .NET Framework 4.8 x64 C# compiler file version 4.8.9221.0, Python 3.12.13 (Anaconda). Native App version: 1.1.0.0.
At the extracted source root:
~~~powershell
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File .\scripts\build_native_video_semantic_app.ps1
~~~
Outputs: dist/Native Video Semantic. Build does not install or launch the product. The script writes a placeholder configuration. Its standard OS compiler path needs adjustment if Windows is installed elsewhere. Standard OS defaults and intentionally synthetic path-safety regression strings are code, not exported machine configuration.

The original compiler is non-deterministic. Byte-identical EXEs are not promised: this session's rebuild differs from the accepted EXE only in four COFF timestamp bytes and sixteen CLR MVID bytes. SOURCE_PROVENANCE.json records hashes and verified offsets. The Portable ZIP contains the original accepted EXE, not the rebuilt artifact.

Original direct pins remain in requirements-windows.txt and requirements-test.txt. requirements-runtime.lock.txt records the complete observed installed version closure, including torch 2.13.0+cu130 and torchvision 0.28.0+cu130. Wheel hashes, original CUDA wheel index URL, vetted wheelhouse and Python distribution hashes were not supplied. Exact versions are recorded; a clean offline runtime reinstall is unverified. Have the owner supply approved wheels/hashes/runtime/models. No package download occurred.

For tests, provide approved local Python at .venv/python.exe with the locked dependencies and approved FFmpeg/FFprobe in .venv/Library/bin (or supported NATIVE_VIDEO_FFMPEG_PATH / NATIVE_VIDEO_FFPROBE_PATH overrides). Point TEMP and TMP at a writable review directory. Build the native EXE first; protocol tests inspect it.
~~~powershell
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:HF_HUB_OFFLINE = '1'
$env:TRANSFORMERS_OFFLINE = '1'
.\.venv\python.exe -B .\scripts\run_review_offline_tests.py
.\.venv\python.exe -B .\scripts\run_review_mac_contract.py
~~~
The runner skips 26 legacy v1 delivery tests when their excluded private baseline is absent and blocks external Python socket connections. Skips are not passes. Data is generated temporarily; no database fixture is shipped. Synthetic Mac checks explicitly enable the authority's test-only model option; they are not production/model acceptance.

Stock export_public_source.py is retained historical code with an older root allowlist; it omits the new root version lock and is not this review packager. SOURCE_MANIFEST.json and SHA256SUMS.txt enumerate this exact review export and exclude themselves to avoid recursion. ZIP entries are sorted, relative, fixed-time DEFLATE; compression-byte identity across Python/zlib versions is not promised.

Unverified: manual GUI, current Mac host execution, GPU inference/model quality, production database rebuild, clean-machine deployment, offline dependency reinstall and signing. Private historical evidence is identified by relative path and hash, not exported.
