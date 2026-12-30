# 只创建表情包卡片，不打开窗口。用临时数据目录测试后台任务、鼠标拖动、手写输入和失败重试。
# powershell -NoProfile -STA -ExecutionPolicy Bypass -File bot_setup\tests\test_panel_meme_frequency.ps1
$ErrorActionPreference = 'Stop'
$panel = Join-Path $PSScriptRoot '..\bot-panel.ps1'
$text = [IO.File]::ReadAllText($panel, [Text.Encoding]::UTF8)
function Section([string]$first, [string]$next) {
    $i = $text.IndexOf($first, [StringComparison]::Ordinal)
    if ($i -lt 0) { throw "没找到 $first" }
    $j = $text.IndexOf($next, $i, [StringComparison]::Ordinal)
    if ($j -lt 0) { throw "没找到 $next" }
    [scriptblock]::Create($text.Substring($i, $j - $i))
}
function Expect([string]$label, $got, $expected) {
    if ([string]$got -ne [string]$expected) { throw "$label ($got != $expected)" }
}
function Wait-Frequency {
    $until = [DateTime]::Now.AddSeconds(12)
    while ($script:MfBusy -and [DateTime]::Now -lt $until) {
        Complete-Jobs
        Start-Sleep -Milliseconds 15
    }
    Expect '后台请求完成' $script:MfBusy $false
}
function Click-Save {
    $mfSave.GetType().GetMethod('OnClick', [Reflection.BindingFlags]'Instance, NonPublic').Invoke($mfSave, @([EventArgs]::Empty))
}
function Move-Slider([string]$eventName, [int]$x) {
    $ev = New-Object Windows.Forms.MouseEventArgs('Left', 1, $x, 15, 0)
    $mfSlider.GetType().GetMethod($eventName, [Reflection.BindingFlags]'Instance, NonPublic').Invoke($mfSlider, @($ev.PSObject.BaseObject))
}

Add-Type -AssemblyName System.Windows.Forms, System.Drawing
. (Section '$UiSource = @' '# 编译一次后缓存')
Add-Type -TypeDefinition $UiSource -ReferencedAssemblies System.Windows.Forms, System.Drawing
$Dpi = 1
$python = Get-ChildItem "$PSScriptRoot\..\..\AstrBot-Data\instances\*\venv\Scripts\python.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $python) { $python = Get-Item (Get-Command python.exe -ErrorAction Stop).Source }
$Core = ''
. (Section 'function Px(' '# 状态查询：AstrBot')
. (Section '$MemeFrequencyBody = @' '# 一键启动 / 停止（逻辑')
$py = $python.FullName.Replace("'", "''")
$MemeFrequencyBody = $MemeFrequencyBody.Replace("Join-Path `$AstrInstance 'venv\Scripts\python.exe'", "'$py'")
$MemeFrequencyTool = (Resolve-Path "$PSScriptRoot\..\tools\meme_frequency.py").Path
$previousData = $env:KAJU_DATA
$sandbox = Join-Path ([IO.Path]::GetTempPath()) ("kaju test " + [guid]::NewGuid().ToString('N'))
$folder = Join-Path $sandbox 'self\meme_manager'
$file = Join-Path $folder 'auto_frequency.json'
$env:KAJU_DATA = $sandbox
$tips = New-Object System.Windows.Forms.ToolTip
try {
    . (Section '$memeCard = New-Card' '$form.Controls.AddRange(@($botCard')
    . (Section '$script:MfSaved = $null' '#  表情包：选图')
    Update-MemeFrequency
    Start-MemeFrequency
    Wait-Frequency
    Expect '读取失败时禁止修改' $mfInput.Enabled $false
    Expect '读取失败可以重试' $mfSave.Text '重试'
    Expect '缺少测试目录时禁止写入' ($script:MfError -match '找不到表情包目录') $true
    [void][IO.Directory]::CreateDirectory($folder)
    Click-Save
    Wait-Frequency
    Expect '读取初始值' $mfInput.Text '35'
    Expect '滑块初始值' $mfSlider.Value 35
    Expect '没有修改时禁止保存' $mfSave.Enabled $false
    Move-Slider 'OnMouseDown' 0
    Expect '按下到最左' $mfInput.Text '0'
    Move-Slider 'OnMouseMove' $mfSlider.Width
    Move-Slider 'OnMouseUp' $mfSlider.Width
    Expect '拖动到最右' $mfInput.Text '100'
    Expect '拖动不写配置' $script:MfSaved 35
    foreach ($invalid in @('', '-2', '101', '12.5', 'abc')) {
        $mfInput.Text = $invalid
        Expect "不接受 $invalid" $mfSave.Enabled $false
    }
    [IO.Directory]::Delete($folder)
    $mfInput.Text = '51'
    Expect '手写联动' $mfSlider.Value 51
    Click-Save
    Expect '防止重复保存' $mfSave.Enabled $false
    Wait-Frequency
    Expect '失败保留生效值' $script:MfSaved 35
    Expect '保留未保存输入' $mfInput.Text 51
    Expect '中文错误信息' ($script:MfError -match '找不到表情包目录') $true
    Expect '允许重试' $mfSave.Enabled $true
    [void][IO.Directory]::CreateDirectory($folder)
    Click-Save
    Wait-Frequency
    Expect '重试后保存成功' $script:MfSaved 51
    $mfInput.Text = '0'
    Click-Save
    Wait-Frequency
    Expect '保存 0%' $script:MfSaved 0
    $mfInput.Text = '100'
    $enter = New-Object Windows.Forms.KeyEventArgs('Enter')
    $mfInput.GetType().GetMethod('OnKeyDown', [Reflection.BindingFlags]'Instance, NonPublic').Invoke($mfInput, @($enter.PSObject.BaseObject))
    Wait-Frequency
    Expect '回车保存 100%' $script:MfSaved 100
    Expect '保存写入测试目录' ([IO.File]::ReadAllText($file) | ConvertFrom-Json).percent 100
    Expect '结束后没有后台任务' $script:Jobs.Count 0
    foreach ($scale in @(1, 1.25, 1.5, 1.75, 2)) {
        if ($scale -ne 1) {
            $memeCard.Dispose()
            $Dpi = $scale
            . (Section '$memeCard = New-Card' '$form.Controls.AddRange(@($botCard')
        }
        foreach ($ctrl in $memeCard.Controls) {
            Expect "缩放 $scale 不越界" $memeCard.ClientRectangle.Contains($ctrl.Bounds) $true
            foreach ($other in $memeCard.Controls) {
                if ($ctrl -ne $other) {
                    Expect "缩放 $scale 互不重叠" $ctrl.Bounds.IntersectsWith($other.Bounds) $false
                }
            }
        }
    }
    'OK: meme frequency panel'
} finally {
    $script:Pool.Close()
    $script:Pool.Dispose()
    if ($memeCard) { $memeCard.Dispose() }
    $tips.Dispose()
    $env:KAJU_DATA = $previousData
    if ([IO.File]::Exists($file)) { [IO.File]::Delete($file) }
    foreach ($dir in @($folder, (Join-Path $sandbox 'self'), $sandbox)) {
        if ([IO.Directory]::Exists($dir)) { [IO.Directory]::Delete($dir) }
    }
}
