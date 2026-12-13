param(
    [Parameter(Mandatory = $true)][string]$Stage,
    [int]$ParentPid,
    [switch]$RecoverOnly,
    [string]$ExpectedRoot
)

$ErrorActionPreference = 'Stop'
$stagePath = [IO.Path]::GetFullPath($Stage).TrimEnd('\')
$allowedBase = [IO.Path]::GetFullPath($env:ProgramData).TrimEnd('\')
if ([IO.Path]::GetDirectoryName($stagePath) -ine $allowedBase -or
    [IO.Path]::GetFileName($stagePath) -cnotmatch '^ZapretAuto-update-[0-9a-f]{32}$') {
    throw 'Недопустимый каталог обновления'
}

function Assert-NoReparse([string]$path) {
    $current = [IO.Path]::GetFullPath($path)
    while ($current) {
        if (Test-Path -LiteralPath $current) {
            $item = Get-Item -LiteralPath $current -Force
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw "Ссылка в пути: $current"
            }
        }
        $parent = [IO.Path]::GetDirectoryName($current.TrimEnd('\'))
        if (-not $parent -or $parent -eq $current) { break }
        $current = $parent
    }
}

function Write-JsonAtomic([string]$path, $value) {
    $temp = "$path.tmp"
    [IO.File]::WriteAllText($temp, (ConvertTo-Json -InputObject $value -Depth 10), [Text.UTF8Encoding]::new($false))
    if ([IO.File]::Exists($path)) {
        [IO.File]::Replace($temp, $path, "$path.previous")
    } else { [IO.File]::Move($temp, $path) }
}

function Get-ComponentHash([string]$path) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $stream = [IO.File]::OpenRead($path)
        try { return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '') }
        finally { $stream.Dispose() }
    } finally { $sha.Dispose() }
}

function Assert-RelativePath([string]$relative) {
    if ($relative -ne 'ZapretAuto.Backend.exe' -and $relative -notmatch '^_runtime/[A-Za-z0-9._+() @-]+(?:/[A-Za-z0-9._+() @-]+)*$') {
        throw "Недопустимый путь обновления: $relative"
    }
    if (($relative -split '/') | Where-Object { $_ -in @('.', '..') -or $_.EndsWith('.') -or $_.EndsWith(' ') }) {
        throw "Недопустимый компонент пути: $relative"
    }
}

function Assert-ObsoleteFile([string]$target, $entry) {
    $relative = [string]$entry.path
    if ($entry.delete -isnot [bool] -or $relative -cnotlike '_runtime/*' -or
        $relative -in @('_runtime/version.txt', '_runtime/ZapretAuto-index-v2.json') -or
        -not (Test-Path -LiteralPath $target -PathType Leaf) -or
        (Get-Item -LiteralPath $target -Force).Length -ne [long]$entry.size -or
        (Get-ComponentHash $target) -ine $entry.sha256) {
        throw "Устаревший компонент изменён или не подлежит удалению: $relative"
    }
}

Assert-NoReparse $stagePath
$acl = Get-Acl -LiteralPath $stagePath
if (-not $acl.AreAccessRulesProtected) { throw 'Права каталога обновления не защищены' }
$ownerSid = ([Security.Principal.NTAccount]$acl.Owner).Translate([Security.Principal.SecurityIdentifier]).Value
if ($ownerSid -notin @('S-1-5-18', 'S-1-5-32-544')) { throw 'Недопустимый владелец каталога обновления' }
foreach ($rule in $acl.Access) {
    if ($rule.AccessControlType -eq 'Allow') {
        $sid = $rule.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value
        if ($sid -notin @('S-1-5-18', 'S-1-5-32-544')) {
            throw 'Недопустимые права каталога обновления'
        }
    }
}
if ($RecoverOnly) {
    if (-not $ExpectedRoot) { throw 'ExpectedRoot required' }
    $probe = Join-Path $stagePath 'plan.json'
    Assert-NoReparse $probe
    $candidate = (Get-Content -LiteralPath $probe -Raw -Encoding UTF8 | ConvertFrom-Json).root
    if ([IO.Path]::GetFullPath($candidate).TrimEnd('\') -ine [IO.Path]::GetFullPath($ExpectedRoot).TrimEnd('\')) { return }
}
$lock = [IO.File]::Open((Join-Path $stagePath 'lock'), 'OpenOrCreate', 'ReadWrite', 'None')
$journal = [Collections.Generic.List[object]]::new()
$journalPath = Join-Path $stagePath 'journal.json'
$backupDir = Join-Path $stagePath 'backup'
$parentStopped = $false
$mutex = $null
$mutexHeld = $false
try {
    $planPath = Join-Path $stagePath 'plan.json'
    Assert-NoReparse $planPath
    $plan = Get-Content -LiteralPath $planPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $root = [IO.Path]::GetFullPath([string]$plan.root).TrimEnd('\')
    if ($RecoverOnly) {
        if (-not $ExpectedRoot) { throw 'Не указан корень приложения' }
        $expected = [IO.Path]::GetFullPath($ExpectedRoot).TrimEnd('\')
        if ($root -ine $expected) { return }
    } else {
        if ($ParentPid -le 0) { throw 'Не указан процесс приложения' }
        $sha = [Security.Cryptography.SHA256]::Create()
        try {
            $digest = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($root.ToLowerInvariant()))
        } finally { $sha.Dispose() }
        $mutexName = 'Global\ZapretAuto.Update.' + ([BitConverter]::ToString($digest).Replace('-', '').ToLowerInvariant())
        $mutex = [Threading.Mutex]::new($false, $mutexName)
        try { $mutexHeld = $mutex.WaitOne(60000) } catch [Threading.AbandonedMutexException] { $mutexHeld = $true }
        if (-not $mutexHeld) { throw 'Истекло ожидание другого обновления' }
    }
    Assert-NoReparse $root
    if (-not (Test-Path -LiteralPath (Join-Path $root 'ZapretAuto.exe') -PathType Leaf) -and -not (Test-Path -LiteralPath $journalPath)) {
        throw 'Исполняемый файл приложения не найден'
    }
    if (Test-Path -LiteralPath $journalPath) {
        Assert-NoReparse $journalPath
        $records = Get-Content -LiteralPath $journalPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if (-not $records) { throw 'Empty recovery journal' }
        $recordIndex = 0
        foreach ($record in $records) {
            Assert-RelativePath ([string]$record.path)
            $expectedBackup = Join-Path $backupDir ([string]$recordIndex)
            if ([string]$record.backup -ine $expectedBackup -or $record.existed -isnot [bool]) {
                throw 'Некорректный журнал обновления'
            }
            Assert-NoReparse $expectedBackup
            if ($record.existed -and -not (Test-Path -LiteralPath $expectedBackup -PathType Leaf)) {
                throw 'Резервная копия файла отсутствует'
            }
            $journal.Add($record)
            $recordIndex++
        }
        if (-not $RecoverOnly) {
            [IO.File]::WriteAllText((Join-Path $stagePath 'ready'), 'ready')
            $parent = Get-Process -Id $ParentPid -ErrorAction SilentlyContinue
            if ($parent -and -not $parent.WaitForExit(60000)) { throw 'Приложение не завершилось' }
        }
        $parentStopped = $true
        throw 'Найдена незавершённая установка'
    }
    if ($RecoverOnly) { return }
    $seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $validated = @()
    foreach ($entry in $plan.files) {
        $relative = [string]$entry.path
        $hash = [string]$entry.sha256
        Assert-RelativePath $relative
        if (-not $seen.Add($relative) -or $hash -cnotmatch '^[0-9a-f]{64}$' -or [long]$entry.size -lt 0) {
            throw 'Некорректная запись манифеста'
        }
        $source = Join-Path (Join-Path $stagePath 'files') $hash
        $target = Join-Path $root ($relative.Replace('/', '\'))
        Assert-NoReparse $source
        Assert-NoReparse $target
        if ($entry.delete) {
            Assert-ObsoleteFile $target $entry
        } elseif (-not (Test-Path -LiteralPath $source -PathType Leaf) -or
            (Get-Item -LiteralPath $source).Length -ne [long]$entry.size -or
            (Get-ComponentHash $source) -ine $hash) {
            throw "Повреждён файл обновления: $relative"
        }
        $validated += $entry
    }
    if ($validated.Count -eq 0) { throw 'Нет файлов для обновления' }
    $validated = @($validated | Sort-Object { if ($_.path -eq '_runtime/version.txt') { 1 } else { 0 } })
    [IO.File]::WriteAllText((Join-Path $stagePath 'ready'), 'ready')
    $parent = Get-Process -Id $ParentPid -ErrorAction SilentlyContinue
    if ($parent -and -not $parent.WaitForExit(60000)) { throw 'Приложение не завершилось' }
    $parentStopped = $true
    [IO.Directory]::CreateDirectory($backupDir) | Out-Null
    foreach ($entry in $validated) {
        $relative = [string]$entry.path
        $target = Join-Path $root ($relative.Replace('/', '\'))
        Assert-NoReparse $target
        if ($entry.delete) { Assert-ObsoleteFile $target $entry }
        $backup = Join-Path $backupDir ([string]$journal.Count)
        $existed = Test-Path -LiteralPath $target -PathType Leaf
        if ($existed) { Copy-Item -LiteralPath $target -Destination $backup }
        $journal.Add([pscustomobject]@{path=$relative; existed=$existed; backup=$backup})
        Write-JsonAtomic $journalPath @($journal.ToArray())
        if ($entry.delete) {
            Remove-Item -LiteralPath $target -Force
            continue
        }
        [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target)) | Out-Null
        $temp = "$target.zapretauto-update"
        Assert-NoReparse $temp
        Copy-Item -LiteralPath (Join-Path (Join-Path $stagePath 'files') $entry.sha256) -Destination $temp -Force
        Move-Item -LiteralPath $temp -Destination $target -Force
    }
    [IO.File]::WriteAllText((Join-Path $stagePath 'complete'), 'ok')
    Remove-Item -LiteralPath $journalPath
    $parentStopped = $false
    Start-Process -FilePath (Join-Path $root 'ZapretAuto.exe') -WorkingDirectory $root -WindowStyle Hidden
} catch {
    $failure = $_
    $rollbackOk = $true
    if ($journal -and $parentStopped) {
        for ($i = $journal.Count - 1; $i -ge 0; $i--) {
            $record = $journal[$i]
            $target = Join-Path $root ([string]$record.path).Replace('/', '\')
            try {
                Assert-NoReparse $target
                if ($record.existed) {
                    Copy-Item -LiteralPath $record.backup -Destination $target -Force
                } elseif (Test-Path -LiteralPath $target) {
                    Remove-Item -LiteralPath $target -Force
                }
            } catch { $rollbackOk = $false }
        }
        if ($rollbackOk -and (Test-Path -LiteralPath $journalPath)) {
            Remove-Item -LiteralPath $journalPath -Force
        }
    }
    [IO.File]::WriteAllText((Join-Path $stagePath 'error.txt'), $failure.Exception.ToString(), [Text.UTF8Encoding]::new($false))
    if ($RecoverOnly -and $parentStopped -and $rollbackOk) { return }
    if (-not $RecoverOnly -and $parentStopped -and $rollbackOk -and (Test-Path -LiteralPath (Join-Path $root 'ZapretAuto.exe'))) {
        Start-Process -FilePath (Join-Path $root 'ZapretAuto.exe') -WorkingDirectory $root -WindowStyle Hidden
    }
    throw $failure
} finally {
    $lock.Dispose()
    if ($mutexHeld) { $mutex.ReleaseMutex() }
    if ($mutex) { $mutex.Dispose() }
}
