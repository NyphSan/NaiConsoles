param([Parameter(Mandatory)][string]$Marketplace,[switch]$Rollback)
$ErrorActionPreference='Stop'
$root=Split-Path $PSScriptRoot
$target=Join-Path $Marketplace 'plugins/nai-sidebar-preview'
$packageVersion=(Get-Content "$root/plugins/nai-sidebar-preview/plugin.json" -Raw | ConvertFrom-Json).version
if($packageVersion -notmatch '^\d+\.\d+\.\d+$'){throw 'Invalid package version'}
$backup=Join-Path $root "var/sidebar-before-$packageVersion"
if (!(Test-Path "$target/plugin.json") -or (Get-Content "$target/plugin.json" -Raw|ConvertFrom-Json).name -ne 'nai-sidebar-preview'){throw 'Unexpected marketplace'}
if(!$Rollback -and !(Test-Path $backup)){Copy-Item -LiteralPath $target -Destination $backup -Recurse}
$source=if($Rollback){$backup}else{"$root/plugins/nai-sidebar-preview"}
if(!(Test-Path "$source/plugin.json")){throw 'Missing source'}

$version=(Get-Content "$source/plugin.json" -Raw | ConvertFrom-Json).version
if($version -notmatch '^\d+\.\d+\.\d+$'){throw 'Invalid version'}
$files=@('plugin.json','mcp.json','server.py','ui/index.html','ui/icon.svg')
if(Test-Path "$source/desktop.py"){$files+='desktop.py'}
function Test-NaiFiles($folder){
    foreach($file in $files){
        $dest=Join-Path $folder $file
        if(!(Test-Path -LiteralPath $dest -PathType Leaf)){return $false}
        if((Get-FileHash -LiteralPath $dest).Hash -ne (Get-FileHash -LiteralPath (Join-Path $source $file)).Hash){return $false}
    }
    return $true
}
function Get-NaiActiveRoot {
    $all=codex mcp list --json | ConvertFrom-Json
    if($LASTEXITCODE){throw 'Could not read plugin status'}
    $row=$all | Where-Object {$_.name -eq 'nai_sidebar_preview' -and $_.enabled}
    if($row){return $row.transport.cwd}
}
$active=Get-NaiActiveRoot
$already=$active -and (Test-NaiFiles $active)
if(!$already -and $active -and ((Split-Path $active -Leaf) -eq $version)){
    throw 'Installed version has different files. Increment the version before installing.'
}
if(!(Test-NaiFiles $target)){Copy-Item "$source/*" -Destination $target -Recurse -Force}
if(!$already){
    codex plugin add nai-sidebar-preview@nai-preview-local
    if($LASTEXITCODE){throw 'Plugin registration failed'}
    $active=Get-NaiActiveRoot
}
if(!$active -or !(Test-NaiFiles $active)){throw 'Installed files do not match release'}
$marker=Join-Path $root 'var/desktop-release.json'
if(!$already -or !(Test-Path $marker)){
    $id=[guid]::NewGuid().ToString()
    $tmp="$marker.$id.tmp"
    $metadata=@{release=$id;version=$version} | ConvertTo-Json -Compress
    [IO.File]::WriteAllText($tmp,$metadata,[Text.UTF8Encoding]::new($false))
    if(Test-Path $marker){[IO.File]::Replace($tmp,$marker,"$marker.previous")}else{[IO.File]::Move($tmp,$marker)}
}
Write-Output "Verified NaiConsoles $version"
