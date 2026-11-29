# Montage Agent

Montage Agent is a macOS app for editing in DaVinci Resolve. Start with a folder
of footage, describe the edit you want, and review the plan before the app
makes changes in Resolve. The Workbench shows what has run and lets you resume
an existing production.

[Get started](docs/getting-started.md) ·
[Stable source release](https://github.com/AzBuildDev/MontageAgent/releases/tag/v12.1.1) ·
[Documentation](docs/README.md)

## From brief to timeline

![English macOS workflow showing an editing brief, local footage selection, and production settings](https://github.com/AzBuildDev/MontageAgent/releases/download/v12.1.1/montage-agent-workflow.gif)

In this 12-second walkthrough, the editor asks for a Hokkaido travel cut, selects the local footage folder, and reviews the export format and model choices. [Watch the MP4](https://github.com/AzBuildDev/MontageAgent/releases/download/v12.1.1/montage-agent-workflow.mp4).

![DaVinci Resolve Edit page with two viewers and six editable clips on a video track](https://github.com/AzBuildDev/MontageAgent/releases/download/v12.1.1/montage-agent-resolve-timeline.jpg)

A six-shot assembly in Resolve. Each shot is a separate clip, so the editor can trim a cut or change the sequence on the timeline.

## macOS releases

| Track | Version | What to use it for |
| --- | --- | --- |
| Stable | [12.1.1](https://github.com/AzBuildDev/MontageAgent/releases/tag/v12.1.1) | The production workflow. The app starts in English. Switch to Simplified Chinese under **Settings → Language**. |
| Workspace Beta | [12.2.0-beta.1](https://github.com/AzBuildDev/MontageAgent/releases/tag/v12.2.0-beta.1) | A preview of the redesigned workspace. [Watch the GIF walkthrough](https://github.com/AzBuildDev/MontageAgent/releases/download/v12.2.0-beta.1/MontageAgent-12.2.0-beta.1-demo.gif). |

Both releases provide source archives. Follow the [build and setup
guide](docs/getting-started.md) to create a locally signed macOS app.

## Windows Indexer

Build a footage index from a local folder on Windows. Transfer the resulting
**Mac Import** folder to Montage Agent on macOS.

[Windows MSI and source download](https://github.com/AzBuildDev/MontageAgent/releases/tag/windows-v1.2.1) ·
[Windows setup](https://github.com/AzBuildDev/MontageAgent/blob/windows-v1.2.1/installer/ACCEPTANCE.md) ·
[Windows source](https://github.com/AzBuildDev/MontageAgent/tree/windows)

## What you can do

- Start from a written idea, a reference video, or an indexed footage library.
- Choose separate models for shot selection and picture review.
- Review the plan, continue an interrupted production, and check the finished export in the Workbench.
- Use a Windows footage index through the [read-only import workflow](docs/native-video-v9-r2/MAC_HANDOFF_README.md). The Windows indexer is a separate application.

The stable production workflows cover story montages, talking-head edits,
and short clip batches.

## Work on the project

[Repository map](docs/README.md#repository-map) · [Contributing](CONTRIBUTING.md) ·
[Security reporting](SECURITY.md)

The app connects to a local DaVinci Resolve installation. Footage, API keys,
databases, model weights, and production receipts stay outside the source
release. See the [privacy and reporting notes](docs/getting-started.md#privacy-and-reporting)
for details on configured model providers.

Montage Agent is licensed under [Apache-2.0](LICENSE). The vendored Resolve MCP
code and optional dependencies have their own [third-party licenses](THIRD_PARTY_NOTICES.md).
