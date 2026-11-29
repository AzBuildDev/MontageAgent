# Documentation

| Goal | Start here |
| --- | --- |
| Build and open the stable Mac app | [Getting started](getting-started.md) |
| Connect Resolve, resume a production, or check an export | [macOS application guide](macos-app.md) |
| Install into a separate workspace, update, or roll back | [Local installation and updates](macos-installation.md) |
| Create a footage index on Windows | [Windows Indexer setup](https://github.com/AzBuildDev/MontageAgent/blob/windows-v1.2.1/installer/ACCEPTANCE.md) |
| Open a Windows footage index on Mac | [Windows index handoff](native-video-v9-r2/MAC_HANDOFF_README.md) |
| Implement the index exchange | [Retrieval v1 contract](native-video-v9-r2/RETRIEVAL_V1_FROZEN_CONTRACT.md) and [Windows handoff](native-video-v9-r2/WINDOWS_RETRIEVAL_V1_START_HERE.md) |
| Contribute code or report a security issue | [Contributing](../CONTRIBUTING.md) and [Security](../SECURITY.md) |

## Repository map

| Path | Contents |
| --- | --- |
| [`macos/MontageAgent/`](../macos/MontageAgent) | SwiftUI app, localization resources, and Swift tests |
| [`scripts/`](../scripts) | Python workers, launchers, and build tools |
| [`tests/`](../tests) | Python, workflow, and packaging tests |
| [`contracts/`](../contracts) | Versioned Mac and Windows exchange contracts |
| [`packaging/`](../packaging) | Runtime, source export, and license manifests |
| [`vendor/davinci-resolve-mcp/`](../vendor/davinci-resolve-mcp) | Vendored Resolve bridge and its documentation |

Project workflow references are available in the
[editing and HDR guide](../full_story_hdr_workflow_prompt.md),
[style and picture repair guide](../style_and_repair_workflow.md), and
[visual analysis guide](../visual_analysis_workflow.md).
