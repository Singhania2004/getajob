# Installs or updates getajob in the folder you are in. Paste this into PowerShell:
#
#   irm https://raw.githubusercontent.com/Singhania2004/getajob/main/install.ps1 | iex
#
# It makes a folder "getajob" here with everything inside, and installs uv if it is missing.
# Run it again in the same place to update: only the code is replaced. Your profile, jobs, resumes,
# config.toml and companies.toml are never touched.

& {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'  # the progress bar makes downloads very slow
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

    $source = 'https://github.com/Singhania2004/getajob/archive/refs/heads/main.zip'
    if ($env:GETAJOB_ZIP) { $source = $env:GETAJOB_ZIP }  # a local copy, for testing
    $yours = 'config.toml', 'companies.toml', 'data', 'resume', '.env', '.venv', '.git'

    function Test-Getajob($folder) {
        $file = Join-Path $folder 'pyproject.toml'
        (Test-Path -LiteralPath $file) -and [bool](Select-String -LiteralPath $file -Pattern '^name = "getajob"' -Quiet)
    }

    function Assert-Success($what) {
        if ($LASTEXITCODE -ne 0) { throw "$what did not work; the reason is above. Paste the line again to retry." }
    }

    $here = (Get-Location -PSProvider FileSystem).ProviderPath
    $temp = Join-Path ([IO.Path]::GetTempPath()) ('getajob-' + [guid]::NewGuid().ToString('N'))
    $moved = $false
    try {
        # Pasted inside the getajob folder itself, the line updates that folder.
        $target = if (Test-Getajob $here) { $here } else { Join-Path $here 'getajob' }
        $update = Test-Getajob $target
        if (Test-Path -LiteralPath (Join-Path $target '.git')) {
            throw "$target was made with Git, so update it there with: git pull"
        }
        if (-not $update -and (Test-Path -LiteralPath $target) -and (Get-ChildItem -LiteralPath $target -Force)) {
            throw "$target already exists and holds something else. Go to another folder and paste the line again."
        }
        foreach ($name in 'getajob.exe', 'python.exe', 'pythonw.exe') {
            $program = Join-Path $target ".venv\Scripts\$name"
            if (Test-Path -LiteralPath $program) {
                # Windows does not let a running program be opened for writing.
                try { [IO.File]::Open($program, 'Open', 'ReadWrite', 'None').Close() }
                catch { throw 'getajob is still running. Close its page (Ctrl+C in its window) and any Claude chat in that folder, then paste the line again.' }
            }
        }

        Write-Host "Downloading getajob to $target"
        $null = New-Item -ItemType Directory -Path $temp
        $zip = Join-Path $temp 'getajob.zip'
        if (Test-Path -LiteralPath $source) { Copy-Item -LiteralPath $source -Destination $zip }
        else { Invoke-WebRequest -Uri $source -OutFile $zip -UseBasicParsing }
        Expand-Archive -LiteralPath $zip -DestinationPath (Join-Path $temp 'new')
        $new = (Get-ChildItem -LiteralPath (Join-Path $temp 'new') -Directory | Select-Object -First 1).FullName
        if (-not (Test-Getajob $new)) { throw 'The download is not getajob, so nothing was changed.' }

        if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
            Write-Host 'Installing uv, which brings Python'
            powershell -NoProfile -ExecutionPolicy Bypass -Command 'irm https://astral.sh/uv/install.ps1 | iex'
            Assert-Success 'Installing uv'
            $env:Path = (Join-Path $HOME '.local\bin') + ';' + $env:Path
            if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { throw 'uv is installed. Open a new PowerShell window here and paste the line again.' }
        }

        $null = New-Item -ItemType Directory -Path $target -Force
        $src = Join-Path $target 'src'
        $old = Join-Path $target 'src.old'
        if (Test-Path -LiteralPath $src) {
            # The whole folder is swapped, so that files a new version no longer has are gone.
            if (Test-Path -LiteralPath $old) { Remove-Item -LiteralPath $old -Recurse -Force }
            Move-Item -LiteralPath $src -Destination $old
            $moved = $true
        }
        foreach ($item in Get-ChildItem -LiteralPath $new -Force) {
            $there = Join-Path $target $item.Name
            if ($yours -contains $item.Name) {
                if ($item.Name -eq 'companies.toml' -and -not (Test-Path -LiteralPath $there)) {
                    Copy-Item -LiteralPath $item.FullName -Destination $there
                }
                continue
            }
            Copy-Item -LiteralPath $item.FullName -Destination $target -Recurse -Force
        }
        if ($moved) { Remove-Item -LiteralPath $old -Recurse -Force; $moved = $false }
        $config = Join-Path $target 'config.toml'
        if (-not (Test-Path -LiteralPath $config)) {
            Copy-Item -LiteralPath (Join-Path $target 'config.example.toml') -Destination $config
        }

        Write-Host 'Installing the libraries (several hundred MB the first time)'
        Push-Location -LiteralPath $target
        try {
            uv sync
            Assert-Success 'Installing the libraries'
            if ($update) {
                uv run python -c 'from getajob.config import load_settings; from getajob.core.shortlist import backup; s = load_settings(); s.db_path.exists() and backup(s)'
                Assert-Success 'Backing up the database'
            }
            uv run getajob init
            Assert-Success 'Preparing the database'
        }
        finally { Pop-Location }

        Write-Host ''
        Write-Host $(if ($update) { 'getajob is up to date.' } else { 'getajob is installed.' }) -ForegroundColor Green
        if (-not (Get-Command claude -ErrorAction SilentlyContinue)) {
            Write-Host 'One thing is missing: Claude Code, which reads the jobs and writes the resumes. Install it with'
            Write-Host '  irm https://claude.ai/install.ps1 | iex' -ForegroundColor Cyan
            Write-Host 'then type "claude" once and sign in. It needs a paid Claude plan or an API key.'
        }
        else { Write-Host 'If you have never used Claude Code, type "claude" once and sign in.' }
        Write-Host ''
        Write-Host 'Start it with these, now and every time:'
        Write-Host "  cd `"$target`"" -ForegroundColor Cyan
        Write-Host '  uv run getajob open' -ForegroundColor Cyan -NoNewline; Write-Host '    the page in your browser'
        Write-Host '  claude' -ForegroundColor Cyan -NoNewline; Write-Host '                 or a chat: "build my profile", "find new jobs"'
    }
    catch {
        if ($moved) {
            if (Test-Path -LiteralPath $src) { Remove-Item -LiteralPath $src -Recurse -Force }
            Move-Item -LiteralPath $old -Destination $src
        }
        Write-Host "Stopped: $($_.Exception.Message)" -ForegroundColor Red
    }
    finally {
        if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Recurse -Force }
    }
}
