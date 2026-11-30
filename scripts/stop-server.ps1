<#
  이 저장소에서 떠 있는 mailmgr 서버를 끈다. serve.cmd가 새 서버를 켜기 전에 부른다.
  (docs/design-docs/initial-build-design.md "서버 다시 켜기")

  1. 명령줄에 이 저장소의 .venv\Scripts\mailmgr.exe 와 serve 가 함께 있는 프로세스를 찾는다.
     uv run 이 띄우면 mailmgr.exe -> .venv python.exe -> 기본 python.exe 가 모두 이 명령줄을 갖는다.
     다른 저장소, run, qa eval 같은 다른 명령의 프로세스는 건드리지 않는다.
  2. 그 서버의 포트로 POST /api/server/shutdown 을 보내 정상 종료를 요청하고 15초 기다린다.
  3. 남아 있으면 가장 바깥 프로세스부터 taskkill /T /F 로 묶음째 끈다.

  옛 서버가 떠 있으면 uv 가 .venv\Scripts\mailmgr.exe 를 바꾸지 못해
  "다른 프로세스가 파일을 사용 중" (os error 32) 으로 실패한다. 그래서 uv 보다 먼저 끈다.
#>
param(
    [string]$Repo = (Split-Path -Parent $PSScriptRoot),
    [int]$WaitSeconds = 15
)

$ErrorActionPreference = "Stop"
$exe = [System.IO.Path]::GetFullPath((Join-Path $Repo ".venv\Scripts\mailmgr.exe"))

function Get-ServerProcess {
    @(Get-CimInstance Win32_Process | Where-Object {
        $_.CommandLine -and
        $_.CommandLine.IndexOf($exe, [StringComparison]::OrdinalIgnoreCase) -ge 0 -and
        $_.CommandLine -match '(?i)mailmgr\.exe"?\s+serve(\s|$)'
    })
}

function Get-ServerPort([string]$CommandLine) {
    if ($CommandLine -match '--port[=\s]+(\d+)') { return [int]$Matches[1] }
    if ($env:MAILMGR_PORT) { return [int]$env:MAILMGR_PORT }
    return 8765
}

function Request-Shutdown([int]$Port) {
    try {
        $request = [System.Net.WebRequest]::Create("http://127.0.0.1:$Port/api/server/shutdown")
        $request.Method = "POST"
        $request.Proxy = $null          # 회사 프록시를 거치지 않는다
        $request.Timeout = 5000
        $request.ContentLength = 0
        $request.GetResponse().Close()
        return $true
    } catch {
        return $false
    }
}

$found = Get-ServerProcess
if ($found.Count -eq 0) { exit 0 }

$ports = @($found | ForEach-Object { Get-ServerPort $_.CommandLine } | Sort-Object -Unique)
Write-Host "실행 중인 mailmgr 서버를 끕니다(포트 $($ports -join ', '))."
foreach ($port in $ports) { [void](Request-Shutdown $port) }

$deadline = (Get-Date).AddSeconds($WaitSeconds)
while ((Get-Date) -lt $deadline -and (Get-ServerProcess).Count -gt 0) { Start-Sleep -Milliseconds 300 }

$left = Get-ServerProcess
if ($left.Count -gt 0) {
    Write-Host "정상 종료가 $WaitSeconds 초 안에 끝나지 않아 강제로 끕니다."
    $ids = @($left | ForEach-Object { $_.ProcessId })
    $roots = @($left | Where-Object { $ids -notcontains $_.ParentProcessId })
    foreach ($root in $roots) { & taskkill.exe /PID $root.ProcessId /T /F | Out-Null }
    $deadline = (Get-Date).AddSeconds(5)
    while ((Get-Date) -lt $deadline -and (Get-ServerProcess).Count -gt 0) { Start-Sleep -Milliseconds 300 }
}

if ((Get-ServerProcess).Count -gt 0) {
    Write-Host "서버를 끄지 못했습니다. 서버 창에서 Ctrl+C로 끈 뒤 다시 실행하세요." -ForegroundColor Red
    exit 1
}
Write-Host "이전 서버를 껐습니다."
exit 0
