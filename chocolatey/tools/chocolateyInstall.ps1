$ErrorActionPreference = 'Stop'

# Install memgit via pip
$pipArgs = @('install', 'memgit==0.22.1', '--upgrade', '--disable-pip-version-check',
             '--no-warn-script-location', '--no-input')

# Try pip3 first, then pip
$pip = Get-Command pip3 -ErrorAction SilentlyContinue
if (-not $pip) {
    $pip = Get-Command pip -ErrorAction SilentlyContinue
}
if (-not $pip) {
    throw "Python pip not found. Install Python first: https://www.python.org/downloads/"
}

Write-Host "Installing memgit via pip..."
# pip writes notices to stderr even when it succeeds. Under 'Stop', Windows PowerShell 5.1 turns
# that stderr into a terminating error, which failed the Chocolatey verifier on 0.18.1 to 0.22.1
# after a complete install. Judge pip by its exit code instead.
$ErrorActionPreference = 'Continue'
& $pip.Source @pipArgs 2>&1 | ForEach-Object { Write-Host "$_" }
$pipExit = $LASTEXITCODE
$ErrorActionPreference = 'Stop'
if ($pipExit -ne 0) {
    throw "pip install memgit failed with exit code $pipExit"
}

# Verify install
$memgit = Get-Command memgit -ErrorAction SilentlyContinue
if ($memgit) {
    Write-Host "memgit installed successfully at: $($memgit.Source)"
    Write-Host ""
    Write-Host "Quick start:"
    Write-Host "  memgit init"
    Write-Host "  memgit setup all"
} else {
    # pip installs to Scripts\ which may not be in PATH yet
    Write-Warning "memgit was installed but may not be in PATH yet."
    Write-Warning "Restart your terminal or add Python Scripts to PATH."
}
