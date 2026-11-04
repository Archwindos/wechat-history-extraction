$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path -LiteralPath $compiler)) { throw '找不到 Windows .NET Framework C# 编译器。' }
$source = Join-Path $PSScriptRoot 'ProjectLauncher.cs'
$destination = Join-Path $projectRoot '微信聊天导出.exe'
& $compiler /nologo /target:winexe /platform:anycpu /optimize+ /codepage:65001 "/out:$destination" $source
if ($LASTEXITCODE -ne 0) { throw '启动入口构建失败。' }
Get-Item -LiteralPath $destination | Select-Object FullName,Length
