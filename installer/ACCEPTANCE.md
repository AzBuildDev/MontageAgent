# Set up the Windows Indexer

The MSI installs for the current user on Windows x64. The app uses .NET
Framework 4.8 and a local NVIDIA CUDA environment. The MSI is unsigned.

## Set up the index environment

Prepare the following files once, then select them in **Index environment**.

| Setting | What to select |
| --- | --- |
| CUDA Python | A Python 3.12 x64 virtual environment with the CUDA 13.0 PyTorch build and the packages in [requirements-windows.txt](../requirements-windows.txt). The tested versions are recorded in [the runtime lock](../requirements-runtime.lock.txt). |
| FFmpeg folder | The folder containing `ffmpeg.exe` and `ffprobe.exe` from a [Windows build linked by FFmpeg](https://ffmpeg.org/download.html). |
| Qwen cache folder | An existing Hugging Face home directory with [Qwen3.5-9B](https://huggingface.co/Qwen/Qwen3.5-9B/tree/c202236235762e1c871ad0ccb60c8ee5ba337b9a) at the pinned revision under its `hub` subfolder. |
| SigLIP2 bundle lock | The lock file beside the seven model and processor files listed in the [pinned bundle metadata](../contracts/mac-retrieval-v2-authority/contracts/siglip2_model_lock_metadata.json). |
| Retrieval encoder | CPU by default. Choose CUDA if you also want to use the GPU for the retrieval encoder. Footage analysis uses CUDA with either setting. |

Use the [PyTorch installation instructions](https://pytorch.org/get-started/locally/)
for the matching Windows CUDA wheels. Install the remaining requirements into
the same Python environment. To place the pinned Qwen snapshot in the chosen
cache with the Hugging Face CLI, run:

```powershell
hf download Qwen/Qwen3.5-9B --revision c202236235762e1c871ad0ccb60c8ee5ba337b9a --cache-dir "<Hugging Face home>\hub"
```

Get the seven files from the
[pinned SigLIP2 revision](https://huggingface.co/google/siglip2-base-patch16-224/tree/75de2d55ec2d0b4efc50b3e9ad70dba96a7b2fa2).
Place the files together with a copy of the pinned bundle metadata. Select
that copy as the bundle lock. The encoder checks the bundle hashes before use.

## Build and transfer an index

Choose the footage folder and click **Build Mac index**. The app shows the
current phase while it reads the footage and builds the index. Failed builds
show an error or provide an index log. Each run uses a fresh output directory.

When the app displays **Index ready**, click **Open Mac import folder** and
transfer the directory and both files to Mac. Use the Windows Retrieval v2
importer in Montage Agent. Fast mode supports candidate search and requires
separate review before automatic editing.

The app stores its environment settings and completed indexes under
`%LOCALAPPDATA%\MontageAgent\WindowsRetrieval`. Uninstalling retains that data
and your source footage.

## Build the MSI from source

Obtain the [WiX 3.14.1 build tools](https://github.com/wixtoolset/wix3/releases/tag/wix3141rtm).
Use Windows PowerShell and the Windows .NET Framework x64 compiler.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\installer\build.ps1 -WixRoot "<extracted WiX folder>" -OutputRoot "<new build folder>"
```

The installer file is `Windows-Retrieval-1.2.1-x64.msi`. Its build runs full
WiX ICE validation. Installer timestamps and generated package IDs may differ
on rebuild. The companion source archive identifies the build inputs.
