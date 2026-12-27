param([ValidateSet('Start', 'Stop', 'Status')][string]$Action = 'Status')
$ErrorActionPreference = 'Stop'
$venvPython = Join-Path $PSScriptRoot 'venv\Scripts\python.exe'
$statePath = Join-Path $PSScriptRoot 'runtime-state.json'
$serviceUrl = 'http://127.0.0.1:7997'

function Get-OwnedProcess {
    if (-not (Test-Path -LiteralPath $statePath)) { return $null }
    $record = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
    $process = Get-Process -Id $record.pid -ErrorAction SilentlyContinue
    if ($process -and $process.StartTime.ToUniversalTime().Ticks.ToString() -eq $record.startedTicks) {
        return $process
    }
    return $null
}

function Get-Listener {
    @(Get-NetTCPConnection -LocalPort 7997 -State Listen -ErrorAction SilentlyContinue)
}

function Write-Status {
    $process = Get-OwnedProcess
    $listener = @(Get-Listener)
    $state = 'stopped'
    $models = @()
    if ($listener.Count -gt 0) { $state = 'foreign-port' }
    if ($process) {
        $state = 'starting'
        if ($listener.Count -eq 1 -and $listener[0].OwningProcess -eq $process.Id -and
            $listener[0].LocalAddress -eq '127.0.0.1') {
            try {
                $resp = Invoke-RestMethod "$serviceUrl/models" -TimeoutSec 5
                $models = @($resp.data | ForEach-Object { $_.id })
                $state = 'running'
            } catch {
                $state = 'starting'
            }
        }
    }
    [pscustomobject]@{
        state = $state
        pid = $(if ($process) { $process.Id } else { $null })
        url = $serviceUrl
        models = $models
    } | ConvertTo-Json -Compress
}

if ($Action -eq 'Status') { Write-Status; return }
$ownedProcess = Get-OwnedProcess
$listeners = @(Get-Listener)
if ($listeners | Where-Object { -not $ownedProcess -or $_.OwningProcess -ne $ownedProcess.Id }) {
    throw 'Port 7997 belongs to another process; refusing to start or stop it.'
}

if ($Action -eq 'Stop') {
    if ($ownedProcess) {
        $children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId = $($ownedProcess.Id)" -ErrorAction SilentlyContinue)
        Stop-Process -Id $ownedProcess.Id -Force -ErrorAction SilentlyContinue
        foreach ($child in $children) {
            Stop-Process -Id $child.ProcessId -Force -ErrorAction SilentlyContinue
        }
        $ownedProcess.WaitForExit(5000) | Out-Null
    }
    if (Test-Path -LiteralPath $statePath) { Remove-Item -LiteralPath $statePath -Force }
    Write-Status
    return
}

if ($ownedProcess) { Write-Status; return }
if (-not (Test-Path -LiteralPath $venvPython)) { throw "Portable infinity-emb venv missing: $venvPython" }
foreach ($directory in 'hf_cache', 'logs', 'tmp') {
    New-Item -ItemType Directory -Path (Join-Path $PSScriptRoot $directory) -Force | Out-Null
}

$hfHome = Join-Path $PSScriptRoot 'hf_cache'
$settings = @{
    HF_HOME = $hfHome
    HUGGINGFACE_HUB_CACHE = (Join-Path $hfHome 'hub')
    TRANSFORMERS_CACHE = (Join-Path $hfHome 'hub')
    SENTENCE_TRANSFORMERS_HOME = (Join-Path $hfHome 'st')
    TEMP = (Join-Path $PSScriptRoot 'tmp')
    TMP = (Join-Path $PSScriptRoot 'tmp')
    PYTHONUTF8 = '1'
    TOKENIZERS_PARALLELISM = 'false'
    INFINITY_ANONYMOUS_USAGE_STATS = '0'
}
function Test-CachedWeights($repo) {
    try {
        $rev = (Get-Content -LiteralPath (Join-Path $repo 'refs/main') -Raw -ErrorAction Stop).Trim()
        if ($rev -notmatch '^[0-9a-f]{40}$') { return $false }
        $snapshot = Join-Path $repo "snapshots/$rev"
        if (-not (Test-Path -LiteralPath (Join-Path $snapshot 'config.json') -PathType Leaf)) { return $false }
        foreach ($name in 'model.safetensors', 'pytorch_model.bin') {
            $path = Join-Path $snapshot $name
            if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { continue }
            $file = [IO.File]::OpenRead($path)
            try {
                # Both BAAI models have single-file weights over 2 GiB.
                if ($file.Length -lt 2GB) { continue }
                $reader = [IO.BinaryReader]::new($file)
                if ($name -eq 'pytorch_model.bin') {
                    if ($reader.ReadUInt32() -eq 0x04034b50) {
                        [void]$file.Seek(-22, 'End')
                        if ($reader.ReadUInt32() -eq 0x06054b50) { return $true }
                    }
                } else {
                    $size = $reader.ReadInt64()
                    if ($size -le 0 -or $size -gt 16MB) { continue }
                    $header = [Text.Encoding]::UTF8.GetString($reader.ReadBytes($size)) | ConvertFrom-Json -ErrorAction Stop
                    $end = 0L
                    foreach ($tensor in $header.PSObject.Properties) {
                        if ($tensor.Name -ne '__metadata__') {
                            $end = [Math]::Max($end, [long]$tensor.Value.data_offsets[1])
                        }
                    }
                    if ($file.Position + $end -eq $file.Length) { return $true }
                }
            } finally { $file.Dispose() }
        }
    } catch { return $false }
    return $false
}

if ($env:KAJU_HF_ONLINE -eq '1') {
    $settings['HF_HUB_OFFLINE'] = '0'
    $settings['TRANSFORMERS_OFFLINE'] = '0'
} elseif ((Test-CachedWeights (Join-Path $hfHome 'st/models--BAAI--bge-m3')) -and
          (Test-CachedWeights (Join-Path $hfHome 'hub/models--BAAI--bge-reranker-v2-m3'))) {
    $settings['HF_HUB_OFFLINE'] = '1'
    $settings['TRANSFORMERS_OFFLINE'] = '1'
}
if (-not $env:HF_ENDPOINT) {
    $settings['HF_ENDPOINT'] = 'https://hf-mirror.com'
}

$previous = @{}
try {
    foreach ($key in $settings.Keys) {
        $previous[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
        [Environment]::SetEnvironmentVariable($key, $settings[$key], 'Process')
    }
    $started = Start-Process -FilePath (Join-Path $PSScriptRoot 'runtime-launch.cmd') `
        -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru
} finally {
    foreach ($key in $previous.Keys) {
        [Environment]::SetEnvironmentVariable($key, $previous[$key], 'Process')
    }
}

# Initial model download + CUDA load can take up to a few minutes on first start.
for ($attempt = 0; $attempt -lt 600; $attempt++) {
    if ($started.HasExited) {
        throw 'infinity-emb exited during startup; inspect local_embed/logs/server.stderr.log.'
    }
    try {
        $resp = Invoke-RestMethod "$serviceUrl/models" -TimeoutSec 2
        if ($resp -and $resp.data.Count -ge 2) {
            $listener = @(Get-Listener)
            if ($listener.Count -eq 1 -and $listener[0].LocalAddress -eq '127.0.0.1') {
                $serverProcess = Get-Process -Id $listener[0].OwningProcess
                [pscustomobject]@{
                    pid = $serverProcess.Id
                    startedTicks = $serverProcess.StartTime.ToUniversalTime().Ticks.ToString()
                } | ConvertTo-Json | Set-Content -LiteralPath $statePath -Encoding ASCII
                Write-Status
                return
            }
        }
    } catch {
        Start-Sleep -Milliseconds 1000
    }
}
throw 'infinity-emb did not become ready within 600s; inspect local_embed/logs/server.stderr.log.'
