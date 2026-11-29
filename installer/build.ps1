[CmdletBinding()]
param([Parameter(Mandatory=$true)][string]$WixRoot,[Parameter(Mandatory=$true)][string]$OutputRoot)
$ErrorActionPreference='Stop'
$WixRoot=[IO.Path]::GetFullPath($WixRoot)
$OutputRoot=[IO.Path]::GetFullPath($OutputRoot)
$source=Split-Path -Parent $PSScriptRoot
New-Item -ItemType Directory -Path $OutputRoot -Force | Out-Null
$payload=Join-Path $OutputRoot 'payload'
if(Test-Path -LiteralPath $payload){throw 'Build requires fresh OutputRoot'}
New-Item -ItemType Directory -Path $payload | Out-Null
Get-ChildItem -LiteralPath $source -Force | Where-Object Name -NotIn @('dist','.venv','__pycache__','.git') | ForEach-Object {Copy-Item -LiteralPath $_.FullName -Destination $payload -Recurse}
Get-ChildItem -LiteralPath $payload -Directory -Recurse -Filter __pycache__ | ForEach-Object {throw 'Source cache found; clean candidate source before build'}
$compiler=Join-Path $env:SystemRoot 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
& $compiler /nologo /target:winexe /platform:x64 /optimize+ /codepage:65001 /reference:System.Windows.Forms.dll /reference:System.Drawing.dll /reference:System.Web.Extensions.dll ('/out:'+(Join-Path $payload 'Montage Windows Indexer.exe')) (Join-Path $source 'installer/CandidateEntry.cs')
if($LASTEXITCODE -ne 0){throw 'Entry compilation failed'}
& (Join-Path $source 'scripts/build_native_video_semantic_app.ps1') -OutputDirectory (Join-Path $payload 'legacy-native') | Out-Null
$ids=New-Object System.Collections.Generic.List[string]
$seq=0
function Escape([string]$s){[Security.SecurityElement]::Escape($s)}
function Tree([string]$dir){
 $script:seq++; $cleanup='Cleanup'+$script:seq; $ids.Add($cleanup)
 $result='<Component Id="'+$cleanup+'" Guid="*" Win64="yes"><RegistryValue Root="HKCU" Key="Software\WindowsRetrievalCandidate\1.2.1\Cleanup" Name="'+$cleanup+'" Value="1" Type="integer" KeyPath="yes"/><RemoveFolder Id="R'+$cleanup+'" On="uninstall"/></Component>'
 foreach($file in Get-ChildItem -LiteralPath $dir -File | Sort-Object Name){
  $script:seq++; $id='F'+$script:seq; $cid='C'+$script:seq; $ids.Add($cid)
  $relative=$file.FullName.Substring($payload.Length).Replace('\','/').ToLowerInvariant(); $hash=[Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes('WindowsRetrievalCandidate1.2.1/'+$relative)); $guid=[Guid]::new([byte[]]$hash[0..15]);
  $result+='<Component Id="'+$cid+'" Guid="'+$guid+'" Win64="yes"><File Id="'+$id+'" Source="'+(Escape $file.FullName)+'" Name="'+(Escape $file.Name)+'" /><RegistryValue Root="HKCU" Key="Software\WindowsRetrievalCandidate\1.2.1\Components" Name="'+$cid+'" Value="1" Type="integer" KeyPath="yes"/><RemoveFolder Id="R'+$cid+'" On="uninstall"/></Component>'
 }
 foreach($sub in Get-ChildItem -LiteralPath $dir -Directory | Sort-Object Name){$script:seq++;$result+='<Directory Id="D'+$script:seq+'" Name="'+(Escape $sub.Name)+'">'+(Tree $sub.FullName)+'</Directory>'}
 return $result
}
$tree=Tree $payload
$refs=($ids | ForEach-Object {'<ComponentRef Id="'+$_+'"/>'}) -join ''
$wxs=@"
<?xml version="1.0" encoding="utf-8"?>
<Wix xmlns="http://schemas.microsoft.com/wix/2006/wi">
<Product Id="{A49DCD44-CAB8-4E65-937D-1E2E1C4C8201}" Name="Montage Agent Windows Indexer" Language="1033" Version="1.2.1" Manufacturer="Windows Retrieval Project" UpgradeCode="{F657FA42-24CB-4D60-B410-2692BE564B17}">
<Package InstallerVersion="500" Compressed="yes" InstallScope="perUser" Platform="x64" Description="Montage Agent Windows Indexer"/>
<MediaTemplate EmbedCab="yes"/>
<Condition Message="Requires Windows 10/11 x64 and .NET Framework 4.8. No host features are installed automatically.">Installed OR (VersionNT64 AND VersionNT &gt;= 603)</Condition>
<Property Id="NET48"><RegistrySearch Id="FindNet48" Root="HKLM" Key="SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full" Name="Release" Type="raw" Win64="yes"/></Property><Condition Message=".NET Framework 4.8 is required; no Windows features will be enabled by this installer.">Installed OR NET48 &gt;= &quot;#528040&quot;</Condition><Property Id="ARPNOMODIFY" Value="1"/><Property Id="ARPNOREPAIR" Value="1"/>
<Property Id="INSTALLFOLDER" Secure="yes"/><Property Id="SAVEDINSTALLFOLDER" Secure="yes"><RegistrySearch Id="FindInstallFolder" Root="HKCU" Key="Software\WindowsRetrievalCandidate\1.2.1" Name="InstallFolder" Type="raw" Win64="yes"/></Property><SetProperty Id="INSTALLFOLDER" Value="[SAVEDINSTALLFOLDER]" After="AppSearch" Sequence="both">Installed AND SAVEDINSTALLFOLDER</SetProperty><Directory Id="TARGETDIR" Name="SourceDir"><Directory Id="LocalAppDataFolder"><Directory Id="INSTALLFOLDER" Name="WindowsRetrievalCandidate-1.2.1">$tree</Directory></Directory></Directory>
<DirectoryRef Id="INSTALLFOLDER"><Component Id="EntryShortcut" Guid="*" Win64="yes"><Shortcut Id="CandidateStart" Directory="CandidateMenu" Name="Montage Agent Windows Indexer 1.2.1" Target="[INSTALLFOLDER]Montage Windows Indexer.exe" WorkingDirectory="INSTALLFOLDER"/><RemoveFolder Id="RemoveMenu" Directory="CandidateMenu" On="uninstall"/><RegistryValue Root="HKCU" Key="Software\WindowsRetrievalCandidate\1.2.1" Name="Shortcut" Value="1" Type="integer" KeyPath="yes"/><RegistryValue Root="HKCU" Key="Software\WindowsRetrievalCandidate\1.2.1" Name="InstallFolder" Value="[INSTALLFOLDER]" Type="string"/></Component></DirectoryRef>
<DirectoryRef Id="TARGETDIR"><Directory Id="ProgramMenuFolder"><Directory Id="CandidateMenu" Name="Montage Agent Windows Indexer 1.2.1"/></Directory></DirectoryRef>
<Feature Id="Main" Title="Windows Retrieval v2 candidate" Level="1">$refs<ComponentRef Id="EntryShortcut"/></Feature>
<UI>
<TextStyle Id="Normal" FaceName="Tahoma" Size="9"/><Property Id="DefaultUIFont" Value="Normal"/>
<Dialog Id="WelcomeDlg" Width="370" Height="240" Title="Montage Agent Windows Indexer">
<Control Id="Info" Type="Text" X="20" Y="25" Width="330" Height="125" Text="Install the Montage Agent Windows Indexer for the current user. Set up your local CUDA Python, media tools, and models in the app. Uninstalling preserves your footage and indexes."/>
<Control Id="Install" Type="PushButton" X="200" Y="200" Width="70" Height="20" Default="yes" Text="Install"><Publish Event="EndDialog" Value="Return">1</Publish></Control>
<Control Id="C" Type="PushButton" X="280" Y="200" Width="70" Height="20" Cancel="yes" Text="Cancel"><Publish Event="EndDialog" Value="Exit">1</Publish></Control>
</Dialog>
<Dialog Id="ProgressDlg" Width="370" Height="200" Title="Montage Agent Windows Indexer" Modeless="yes">
<Control Id="Info" Type="Text" TabSkip="no" X="20" Y="30" Width="330" Height="30" Text="Installing or removing candidate-owned files..."/>
<Control Id="Progress" Type="ProgressBar" X="20" Y="90" Width="330" Height="15" ProgressBlocks="yes"><Subscribe Event="SetProgress" Attribute="Progress"/></Control>
</Dialog>
<Dialog Id="ExitDlg" Width="370" Height="200" Title="Montage Agent Windows Indexer">
<Control Id="Info" Type="Text" X="20" Y="30" Width="330" Height="70" Text="Operation completed. Launch the new Montage Agent Windows Indexer 1.2.1 Start menu shortcut. External runtime, model and user data are preserved on removal. See installer/ACCEPTANCE.md for setup and Mac import."/>
<Control Id="Finish" Type="PushButton" X="280" Y="160" Width="70" Height="20" Default="yes" Cancel="yes" Text="Finish"><Publish Event="EndDialog" Value="Return">1</Publish></Control>
</Dialog>
<Dialog Id="FatalDlg" Width="370" Height="200" Title="Installation failed"><Control Id="Info" Type="Text" X="20" Y="30" Width="330" Height="70" Text="Installation did not complete. Inspect the Windows Installer log; do not claim acceptance."/><Control Id="Close" Type="PushButton" X="280" Y="160" Width="70" Height="20" Default="yes" Cancel="yes" Text="Close"><Publish Event="EndDialog" Value="Return">1</Publish></Control></Dialog>
<Property Id="ErrorDialog" Value="ErrorDlg"/>
<Dialog Id="ErrorDlg" Width="370" Height="200" Title="Installer message" ErrorDialog="yes"><Control Id="ErrorText" Type="Text" TabSkip="no" X="20" Y="25" Width="330" Height="100" Text="[ErrorText]"/><Control Id="A" Type="PushButton" X="15" Y="160" Width="46" Height="20" Text="Abort"><Publish Event="EndDialog" Value="ErrorAbort">1</Publish></Control><Control Id="C" Type="PushButton" X="64" Y="160" Width="46" Height="20" Text="Cancel"><Publish Event="EndDialog" Value="ErrorCancel">1</Publish></Control><Control Id="I" Type="PushButton" X="113" Y="160" Width="46" Height="20" Text="Ignore"><Publish Event="EndDialog" Value="ErrorIgnore">1</Publish></Control><Control Id="N" Type="PushButton" X="162" Y="160" Width="46" Height="20" Text="No"><Publish Event="EndDialog" Value="ErrorNo">1</Publish></Control><Control Id="O" Type="PushButton" X="211" Y="160" Width="46" Height="20" Text="Ok"><Publish Event="EndDialog" Value="ErrorOk">1</Publish></Control><Control Id="R" Type="PushButton" X="260" Y="160" Width="46" Height="20" Text="Retry"><Publish Event="EndDialog" Value="ErrorRetry">1</Publish></Control><Control Id="Y" Type="PushButton" X="309" Y="160" Width="46" Height="20" Text="Yes"><Publish Event="EndDialog" Value="ErrorYes">1</Publish></Control></Dialog>
<Dialog Id="FilesInUse" Width="370" Height="240" Title="Close candidate files"><Control Id="Info" Type="Text" X="20" Y="20" Width="330" Height="40" Text="Close applications using these candidate files and retry."/><Control Id="FileList" Type="ListBox" X="20" Y="70" Width="330" Height="100" Property="FileInUseProcess"/><Control Id="R" Type="PushButton" X="120" Y="200" Width="70" Height="20" Default="yes" Text="Retry"><Publish Event="EndDialog" Value="Retry">1</Publish></Control><Control Id="I" Type="PushButton" X="200" Y="200" Width="70" Height="20" Text="Ignore"><Publish Event="EndDialog" Value="Ignore">1</Publish></Control><Control Id="Exit" Type="PushButton" X="280" Y="200" Width="70" Height="20" Cancel="yes" Text="Cancel"><Publish Event="EndDialog" Value="Exit">1</Publish></Control></Dialog>
<Dialog Id="UserExitDlg" Width="370" Height="200" Title="Installation cancelled"><Control Id="Info" Type="Text" X="20" Y="25" Width="330" Height="100" Text="Operation cancelled. No acceptance is claimed."/><Control Id="Close" Type="PushButton" X="280" Y="160" Width="70" Height="20" Default="yes" Cancel="yes" Text="Close"><Publish Event="EndDialog" Value="Return">1</Publish></Control></Dialog><InstallUISequence><Show Dialog="WelcomeDlg" Before="ExecuteAction">NOT Installed</Show><Show Dialog="ProgressDlg" Before="ExecuteAction"/><Show Dialog="ExitDlg" OnExit="success"/><Show Dialog="FatalDlg" OnExit="error"/><Show Dialog="UserExitDlg" OnExit="cancel"/></InstallUISequence><AdminUISequence><Show Dialog="FatalDlg" OnExit="error"/><Show Dialog="UserExitDlg" OnExit="cancel"/><Show Dialog="ExitDlg" OnExit="success"/></AdminUISequence>
</UI>
</Product></Wix>
"@
[IO.File]::WriteAllText((Join-Path $OutputRoot 'Product.generated.wxs'),$wxs,(New-Object Text.UTF8Encoding($false)))
& (Join-Path $WixRoot 'candle.exe') -nologo -arch x64 -out (Join-Path $OutputRoot 'Product.wixobj') (Join-Path $OutputRoot 'Product.generated.wxs')
if($LASTEXITCODE -ne 0){throw 'WiX compile failed'}
& (Join-Path $WixRoot 'light.exe') -nologo -out (Join-Path $OutputRoot 'Windows-Retrieval-1.2.1-x64.msi') (Join-Path $OutputRoot 'Product.wixobj')
if($LASTEXITCODE -ne 0){throw 'WiX link failed'}
Get-FileHash -LiteralPath (Join-Path $OutputRoot 'Windows-Retrieval-1.2.1-x64.msi') -Algorithm SHA256
