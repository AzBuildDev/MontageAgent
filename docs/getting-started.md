# Get started on macOS

[Download the stable source archive](https://github.com/AzBuildDev/MontageAgent/releases/tag/v12.1.1)
and extract it. The release also provides a SHA-256 checksum for the archive.

## Requirements

- macOS 14 or later and Swift 5.10 or later. Install Xcode or its command-line tools to build the app.
- Python 3.11 or later, Node.js 18.17 or later, FFmpeg, and ffprobe.
- DaVinci Resolve Studio with local scripting enabled. The stable compatibility target is Resolve Studio 21.1.
- Claude CLI and an API provider configured for the models you want to use. The stable workflow has been tested with the DeepSeek API.
- Apple Silicon if you use the optional local MLX visual pipeline.

## Build and open

Run these commands in the extracted source directory.

```bash
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements-macos-app.txt
npm --prefix vendor/davinci-resolve-mcp ci
./.venv/bin/python scripts/configure_montage_workspace.py --workspace "$PWD"
./scripts/build_macos_app.sh
open "dist/Montage Agent.app"
```

The build creates an ad-hoc signed app for use on your Mac. The setup command
writes machine-local connection settings for the current checkout. In the app,
open **Settings** to check the workspace, Python, run folder, and Claude CLI
paths. The interface starts in English. Select **Settings → Language →
简体中文** to switch to Simplified Chinese.

## Make your first edit

1. Choose your footage folder or open a compatible [Windows footage index](native-video-v9-r2/MAC_HANDOFF_README.md).
2. Describe the edit and the output you want. If you use different models for shot selection and picture review, select each in the app.
3. Review the plan and approve the Resolve operation. Allow the requested macOS permissions for local Resolve control.
4. Follow progress in the Workbench. To resume an interruption, reopen the same task and continue from its recorded stage.
5. Play the finished export and check both the picture and the soundtrack.

See the [macOS application guide](macos-app.md) for settings, recovery, and
delivery. The [local installation guide](macos-installation.md) covers separate
workspaces and rollback.

## Privacy and reporting

Resolve operations and editing artifacts use a local project library. Model
requests go to the API provider you configure. Cloud picture review uses
selected frames when you enable it for the workspace. API keys added in
Settings are stored in the macOS Keychain.

Keep local settings, footage, indexes, and run data out of GitHub issues. Use
a redacted receipt or synthetic fixture to report a problem.
