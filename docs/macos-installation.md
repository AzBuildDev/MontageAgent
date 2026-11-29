# Local installation and recoverable code updates

This tool installs a clean support tree and an already signed App into a new
data workspace. It preserves that workspace's path across code updates.
The separate `migrate` command copies old data into an inactive history archive
and can reimport a verified Retrieval v2 index. Normal `install` does not copy
databases, source videos, models, API keys or existing project receipts.
This is a local development distribution, not a notarized installer.

## Before installing or updating

Build the stable app using the [getting started guide](getting-started.md).
The commands below package that app and its matching support files for
installation into a local workspace.

Before updating, let running Resolve operations return and quit Montage Agent.
After updating, reopen the same app and verify the task and its local Resolve
connection. Rolling back app code does not roll back a Resolve operation.
Keep the receipt and read back the result of any uncertain operation before
retrying it.

macOS manages Accessibility, System Events automation, and file access
independently of code signing. Grant the permissions requested by the app
you are testing. See the [macOS application guide](macos-app.md) for details.

## Make a release

Build and test the App first using `docs/macos-app.md`. The App's embedded
Python files must match the source being packaged. From the source checkout:

```bash
python3 -B scripts/montage_release.py package \
  --app 'dist/Montage Agent.app' \
  --destination '/absolute/path/Montage-release-20261006' \
  --version '20261006.1'
```

The destination must not exist. Packaging reuses the public-source allowlist
and scanner. It includes the signed App, support source, licenses and frozen
contracts; private configuration, work, caches, databases and media are
excluded. It verifies the signature, frozen contract files and App/support
runtime agreement. It also requires every entry in
`packaging/app-license-files.txt` to exist in the App and support source with
identical bytes, rejects redirects and unlisted license payloads, and carries
the manifest itself under `Contents/Resources/licenses`. The local release
number does not change the App's own
bundle version. Public distribution licensing and signing remain separate.

The support tree includes `packaging/release-dependencies.json`. It identifies
the vendored Resolve MCP source, the pinned external OpenMontage checkout, and
the Python, Node and model input files. Optional beat and separation environments
are listed separately. Read it with `THIRD_PARTY_NOTICES.md` and the preserved
license texts. It contains no machine-specific paths, credentials or model
weights. This direct-dependency record is not a complete transitive SBOM,
music-rights clearance or public-release license approval.

Generate a deterministic CycloneDX 1.6 candidate inventory from one verified
release with:

```bash
python3 -B '/absolute/path/Montage-release/support/scripts/montage_distribution_sbom.py' \
  --release '/absolute/path/Montage-release' \
  --openmontage-root '/absolute/path/OpenMontage' \
  --output '/new/path/montage-agent.cdx.json'
```

The output path must not exist. The generator first rechecks the App signature,
frozen contracts, exact public-source manifest, closed license bundle and App
tree. It records the App and support source, every pinned main/beat Python
package, every Node lock entry, the hash-locked isolated separation environment,
the retrieval-model lock and external tools. Delivery and evidence properties
distinguish bundled source, separately prepared runtimes, external checkouts,
external model data and tools that are not shipped.

A package lock is reported as `locked_candidate`, not as installed evidence.
For an installed managed release, pass that exact version's
`PYTHON_RUNTIME.json` and `NODE_RUNTIME.json` with `--python-receipt` and
`--node-receipt`. If the optional separation runtime is prepared, also pass
the workspace `audio_separation/runtime-current.json` with
`--separation-receipt`. Main receipts outside that release, or a separation
pointer not bound to that exact active release, are refused; the existing
runtime validators must also prove their bindings and locked inputs. The
separation environment has a macOS arm64/Python 3.13 transitive lock with wheel
hashes; it remains a candidate until its separate runtime receipt and technical
license evidence are complete. Compatibility and distribution obligations still
require qualified review.

Attest the three remaining local tools against the active managed release with
explicit paths. This reads version output, executable hashes, Resolve's
`Info.plist` and its code signature. It does not launch Resolve, inspect media,
read provider credentials or contact a provider:

```bash
python3 -B scripts/montage_external_tools.py \
  --workspace '/absolute/path/managed-workspace' \
  --ffmpeg '/absolute/path/ffmpeg' \
  --ffprobe '/absolute/path/ffprobe' \
  --claude '/absolute/path/claude' \
  --resolve-app '/Applications/DaVinci Resolve/DaVinci Resolve.app'
```

Pass the resulting workspace `external_tools/runtime-current.json` to the SBOM
generator with `--external-tools-receipt`. The generator re-runs every version,
hash and signature check, requires the same exact active release, and omits the
local paths from the BOM. Tool attestation records installed identity; it is not
a license review, online-service approval or Resolve scripting check.

After the main Python, Node and isolated separation environments are bound to
the same active release, audit their exact installed license metadata and
license-file hashes:

```bash
python3 -B scripts/montage_runtime_license_audit.py \
  --workspace '/absolute/path/managed-workspace'
```

The command validates every installed package against the release-bound
runtime receipts, records absent optional Node packages separately, writes an
immutable receipt, and advances `license_audit/runtime-current.json` only after
a repeat read produces identical evidence. It does not read source media,
databases or credentials. The receipt contains package-relative license-file
names and hashes, with no absolute local paths.

Pass that pointer to the SBOM generator with `--license-audit-receipt`, together
with `--python-receipt`, `--node-receipt` and `--separation-receipt`. The
generator rejects a partial package-runtime evidence set, revalidates the live
environments, and adds per-component evidence state, license-file counts and
evidence hashes. This proves the observed metadata and files only. It does not
decide license compatibility, attribution sufficiency, source-delivery duties
or permission for public distribution.

Create the bounded technical packet used for qualified review:

```bash
python3 -B scripts/montage_distribution_license_review.py \
  --workspace '/absolute/path/managed-workspace'
```

The command binds to the same active release and immutable license-audit
receipt. It queues every installed package and direct integration for qualified
review, highlights copyleft and compound declarations, separates absent
platform-specific Node packages, identifies installed packages without a
license file, and records missing model-license metadata. It never selects a
license branch or decides compatibility, obligations, combined-work status or
public-release permission. Pass `license_review/runtime-current.json` to the
SBOM generator with `--license-review-receipt`; the generator validates the live
packet and keeps legal approval false.

The generator never reads media, databases, credentials or model weights, and
does not include local paths in the document. It keeps public readiness false
without release-bound runtime receipts, a clean pinned OpenMontage checkout,
completed license review, Developer ID Application signing, notarization with
a stapled ticket, and clean-second-Mac acceptance. The current command accepts
no evidence for the last two gates, so it produces an auditable candidate
inventory rather than a publication approval.

The bundled OpenMontage AGPL-3.0 text is notice evidence, not a legal conclusion
about the integration. The configured OpenMontage checkout remains separately
installed and may itself contain local modifications. Classify the combined-work
and corresponding-source boundary with qualified counsel before a public build.

## Install into a new workspace

Select an existing CPython 3.12+ arm64 interpreter and Node 18.17+ arm64 executable on the
destination machine. The installer probes both before creating the workspace or
copying migration data. An incompatible version, architecture or non-Node executable
fails without publishing a target directory. Installation itself does not install dependencies. Before
running the Bridge or App production tools, prepare or reuse the environment
described below. The installer preserves the executable's venv path instead of
resolving it to the base interpreter.

npm is selected separately during Node dependency preparation; it need not be
beside the Node binary. Uncached preparation checks that the selected npm CLI
runs under that exact Node before creating a dependency cache or starting `ci`.
A verified cached runtime may be reused without npm. These checks do not certify
the OpenMontage engine, retrieval model, media or Resolve connection.

```bash
python3 -B '/absolute/path/Montage-release-20261006/support/scripts/montage_release.py' install \
  --release '/absolute/path/Montage-release-20261006' \
  --workspace '/absolute/path/MontageData' \
  --python '/absolute/path/python-environment/bin/python' \
  --node '/absolute/path/node'
```

Existing folders are refused, even empty ones. The tool creates workspace-local
MCP configuration and Read hook paths. It does not copy an old provider config,
enable native cloud vision, grant editing permission, change App preferences
or silently accept semantics. An incomplete install is removed from its own
temporary staging folder, leaving any prior installation untouched.

## Prepare Python

The release-bound Python commands create a separate virtual environment or
verify an explicitly selected existing venv. They do not install into an old
environment, download Python itself or load/download model weights. `app`
uses the Mac/native pinned requirements; `beats` also includes the optional
beat-detection requirements. Select the intended profile before binding a
release; changing an already bound profile requires a new release.

For an existing matching environment:

```bash
python3 -B '/absolute/path/MontageData/scripts/montage_release.py' setup-python \
  --workspace '/absolute/path/MontageData' \
  --base-python '/absolute/path/python-environment/bin/python' \
  --reuse-python '/absolute/path/python-environment/bin/python' --profile beats
```

For a new environment using a prepared local wheel directory:

```bash
python3 -B '/absolute/path/MontageData/scripts/montage_release.py' setup-python \
  --workspace '/absolute/path/MontageData' --base-python '/absolute/path/python3' \
  --wheels '/absolute/path/wheels' --profile beats
```

Default installation has no package index access. `--allow-downloads` explicitly
allows wheel downloads from PyPI. Source builds are refused. The selected base
interpreter, pinned file identities and profile bind the environment. Pip user
configuration, inherited index options and Python injection variables do not
change the installation source. Exact direct pins, core Bridge imports and
`pip check` must pass. This is not a claim that every transitive dependency is
pinned or that every native/vision feature has been tested.

Venv entry points contain absolute paths, so the environment is created directly
at its final unique location rather than renamed after installation; see the
[Python venv documentation](https://docs.python.org/3/library/venv.html).
Complete setup logs and failed directories remain for diagnosis. A retry uses
a new directory. Old venvs and completed bindings remain unchanged.

Preparation does not select the environment or change App preferences. With
this workspace's App and workers quit, select it separately:

```bash
python3 -B '/absolute/path/MontageData/scripts/montage_release.py' use-python \
  --workspace '/absolute/path/MontageData'
```

This updates the generated engine/Resolve Pro interpreter, Advanced AAF probe
and matching generated Read hook to a stable active-version path. Existing
provider/security fields and custom hooks remain; a custom Resolve Pro launcher
requires manual configuration instead. The two local config files receive
private byte-for-byte backups before replacement. If replacement fails, changed
files are restored. An unchanged selection creates no additional backups.
Settings may retain an explicitly saved Python path; select the returned stable
path there when using the CLI. The native setup sheet handles this selection
only after its separate confirmation and configuration readback.

### Native environment preparation

Settings > “Prepare Python and Node” offers existing-venv verification, new
Python preparation and locked Node preparation in an installed workspace.
The development checkout is not converted or overwritten; install a new
workspace first. Select the fixed Python profile before binding. Preparation
does not change the selected Python. “Switch to the prepared Python” is a separate
confirmation which verifies the binding, writes private configuration backups
and then changes only the App's saved Python path.

Downloads are off by default. Enabling them permits the selected operation's
PyPI wheels or npm packages/install scripts, not models or a new interpreter.
The confirmation captures the workspace, active release, operation and paths.
A changed release or another workspace worker refuses the operation. The App
temporarily closes its own idle conversation infrastructure, keeps visible
history and reserves production work until setup ends. It does not close other
Apps or worker processes. CLI update/rollback still require quitting the App.

Preparation runs asynchronously with a one-hour timeout. Its stop button
signals only the owned installer process group, including pip/npm descendants.
Selection is a short configuration operation and has no stop button. Failure
or cancellation retains dependency logs and old environments; it does not undo
an already completed preparation. Read the current binding and logs before
retrying. Dependency logs are under `.montage-release/runtime-logs`; complete
App result/error logs are under `Application Support/MontageAgent/RuntimeLogs`.
The result is not whole-machine, model, API, Resolve or editing acceptance.

## Prepare Node and configure production paths

Prepare the locked Node dependencies explicitly, if needed:

```bash
python3 -B '/absolute/path/MontageData/scripts/montage_release.py' setup-node \
  --workspace '/absolute/path/MontageData' --npm '/absolute/path/npm'
```

By default this uses npm's offline cache and disables lifecycle scripts. That
can leave optional native addons unavailable; it is not proof that every native
operation works. It does not reuse a no-scripts binding as a script-enabled one.
Use a fresh release for that change. Add `--allow-downloads` to permit registry
downloads and locked dependency install scripts. No models or media are sent.

The tool invokes the selected Node with npm's CLI, creates a fresh staging
directory, and runs [`npm ci`](https://docs.npmjs.com/cli/v11/commands/npm-ci/).
It verifies that package inputs are unchanged and required modules resolve.
Only then does it publish a runtime cache and bind that installed release to it.
The cache identity includes package/lock inputs, Node version/ABI, platform,
architecture and script mode. Old caches and legacy shared modules remain.
Presence of optional native packages is not certification of their binary ABI.

Configure `config/openmontage-engine.json` as described in the existing App
guide, using the destination machine's separately installed OpenMontage engine,
source-media root and SigLIP2 model lock. Import Windows indexes through the
existing App workflow. Do not copy stale active pointers or rewrite frozen
databases to make paths match. Choose the semantic policy explicitly using the
existing workflow; an installation is not semantic or timeline approval.

Open `MontageData/Montage Agent.app`, then save the workspace, Python and CLI
paths in Settings if necessary. A fresh profile discovers the managed workspace
from the App's location and reuses the interpreter selected during installation.
It keeps the logical virtual-environment path. Existing saved preferences override discovery,
so an existing user must select the new workspace deliberately. The installer
does not overwrite those preferences. Run the App's saved-configuration check.

The current App also exposes **Settings > Install into a new workspace**
(“Install into a new workspace”). Select an extracted clean release directory, a destination
that does not exist, and existing Python and Node executables. The
confirmation shows the exact release and destination. Cancelling does not run
the installer. Installation reuses the App's bundled installer, not an incoming
release's executable script. It runs asynchronously and retains the result or
complete error in `Application Support/MontageAgent/InstallationLogs`.

Success leaves the current workspace selected. “Use this workspace” has a separate
confirmation and refuses a switch while production work is running. Switching
uses the new workspace and its selected Python, keeps the current CLI path and
reloads the saved-configuration check. It does not copy provider configuration,
models, databases, source videos, project receipts or approvals. Prepare Python
and Node through the separate native setup sheet or explicit commands above.

Settings > “Configure the engine and footage” selects the existing engine, media root and SigLIP2
lock file. This writes only `config/openmontage-engine.json`, preserves extra
fields and retains a private backup when replacing old configuration. Missing
engine files, mismatched lock metadata and stale confirmations are refused.
It does not scan model weights, import an index, change existing task bindings
or approve editing. Continue with the existing Windows-index import workflow
and the saved-configuration check; path presence is not a search acceptance.

An additional read-only CLI check is available:

```bash
python3 -B '/absolute/path/MontageData/scripts/montage_release.py' doctor \
  --workspace '/absolute/path/MontageData'
```

It checks the selected Python's module availability, the existing path
diagnostics and Node SDK resolution. Missing engine/media/index paths are
reported as missing. Presence is not a live Resolve, API, model-integrity or
editing-authorization test. It never opens SQLite or loads model weights.

## Update and roll back

Quit this workspace's App, Bridge and MCP workers first. Make a new tested
release with a distinct version. Run the tool from that new release:

```bash
python3 -B '/absolute/path/new-release/support/scripts/montage_release.py' update \
  --release '/absolute/path/new-release' --workspace '/absolute/path/MontageData'
```

The tool copies and validates the new code before atomically replacing one
active-version link. That version selects its own dependency cache through
normal Node ancestor lookup. Old code remains installed. It never replaces the local
MCP/provider config, data folders or review receipts. Concurrent switches and
detected workers are refused. A copy failure leaves the old version active; a
pointer-switch failure retains the staged complete version for recovery.

For a dependency-changing release, add `--prepare-node` and select npm. Preparation
must succeed before code activation; a failed npm install retains the old active
version and the complete install log. Cached compatible dependencies can be
reused without downloading. Add `--allow-downloads` only when network installation
and scripts are intended. Rollback accepts the same preparation flags when its
older dependency cache has not yet been built. Use the newer release's installer
when rolling back to an old release whose installer predates versioned runtimes.

When managed Python has been selected, the same active-version pointer selects
its verified environment. Matching requirements can reuse the existing binding
without pip; an incompatible release is refused unless `--prepare-python` and
`--base-python` are supplied. `--wheels` keeps preparation offline, or the
explicit `--allow-downloads` flag permits PyPI downloads as well as any requested
Node downloads/scripts. Python preparation must succeed before activation.
Rollback restores the older binding, not older user data or provider settings.

```bash
python3 -B '/absolute/path/MontageData/scripts/montage_release.py' status \
  --workspace '/absolute/path/MontageData'
python3 -B '/absolute/path/MontageData/scripts/montage_release.py' rollback \
  --workspace '/absolute/path/MontageData' --version '20261006.1'
```

Rollback selects existing validated code, not old user data. It does not undo
edits made while another version was running. Reopening an already installed
version uses rollback; update never overwrites that version.

## Migration boundary

Settings > **Migrate to a new workspace** offers the same copy operation in the App.
Choose the original source, a clean extracted release, a new destination and
existing Python/Node. Index activation is off until explicitly selected. Copy
confirmation lists its scope; a separate use-workspace confirmation changes the
App profile. Copying alone leaves the current profile unchanged. Current work is
reserved and only the caller's idle conversation connection is suspended. Other
source Apps/workers remain blocking, not killed. The internal direct-parent App
PID check permits that coordinator only; release update/rollback do not gain a
caller exemption.

Quit the source workspace's App and workers. Use a current clean release and
a destination that does not exist:

```bash
python3 -B '/absolute/path/new-release/support/scripts/montage_release.py' migrate \
  --release '/absolute/path/new-release' \
  --source-workspace '/absolute/path/old-MontageData' \
  --workspace '/absolute/path/new-MontageData' \
  --python '/absolute/path/python-environment/bin/python' \
  --node '/absolute/path/node' --activate-retrieval
```

The source may be an installation at its original managed path or a Montage
development workspace. A previously moved managed directory remains refused;
changing its marker is not migration. Overlapping paths, existing destinations,
source workers, changed data and incomplete copies are refused before publication.
The old workspace is kept for recovery, not moved or deleted.

The new workspace gets fresh relative code links, a new installation identity
and final-root MCP/Read-hook paths. Its live task and run folders start empty.
Old `config`, `work`, `semantic_databases`, `music_library` and run records, plus
private MCP/settings files and earlier migration history, are copied unchanged
under `migration-history/migration-…`. The receipt identifies this archive and
records that old approvals, runtime bindings and private configuration were not
activated. It does not print private configuration contents. Nested links are
preserved as historical data, not followed or treated as executable configuration.
Videos or models outside these workspace data folders are not copied. Ordinary
media copying does not add a model/video hash scan; small text evidence files
are compared exactly and the source inventory must remain unchanged.

`--activate-retrieval` is optional and explicit. It uses the existing strict
two-file importer on the archived active bundle, validates it against the old
pointer, copies read-only files and generates a new final-root pointer. A changed
contract, corrupt database or uncheckpointed sidecar fails rather than modifying
the source SQLite. Its protocol, review mode and capabilities do not change;
the new pointer remains recall-only and does not authorize editing. Without
this flag the old index and pointer stay only in history.

Prepare or verify the new Python/Node runtimes using the commands above; old
venvs and Node caches are not relabelled as new bindings. Configure the new
engine/media/model-lock paths, provider and semantic policy deliberately.
An existing external interpreter is a separately selected dependency, not a
copied environment. Installation or migration does not change App preferences.

This command is a migration foundation, not historical-project recovery or
whole-machine acceptance. Plans, picture checks, approvals and final-file
receipts retain their old absolute bindings. They must not be rebased by generic
JSON replacement or copied into live tasks as current approvals. The App can open
the history directory in Finder. Historical-project browsing and subject-specific
project recovery remain to be added.
Native runtime setup already exists; native-addon acceptance, actual fresh-machine
testing, public notarization and distribution-license review remain separate.
