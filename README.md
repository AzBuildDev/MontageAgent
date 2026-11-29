# Montage Agent Windows Indexer

Build a searchable footage index on Windows and import it into Montage Agent
on Mac. The Windows app reads a selected folder, runs analysis locally, and
creates a **Mac Import** folder with the accepted database and its contract.

1. Install the Windows x64 MSI and open **Montage Agent Windows Indexer**.
2. Use **Index environment** to connect your local CUDA Python, FFmpeg, and
   model files. Those dependencies are obtained separately.
3. Choose a footage folder and click **Build Mac index**. When the app says
   **Index ready**, transfer the entire **Mac Import** folder.
4. Open the folder in Montage Agent using the Windows Retrieval v2 importer.

Fast indexing supports candidate search. Keep the original footage available
for editing and map its root on Mac as needed.

[Windows setup and build guide](installer/ACCEPTANCE.md) ·
[Mac application and downloads](https://github.com/AzBuildDev/MontageAgent) ·
[Dependency and license notes](DEPENDENCY-DISTRIBUTION.md)

The licensed project source is included under [Apache-2.0](LICENSE). Earlier
Windows workflows are documented in [the legacy guide](docs/legacy-workflow.md).
