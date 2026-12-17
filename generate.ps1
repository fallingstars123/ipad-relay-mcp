# First-time setup: .\generate.ps1
# Yearly client certificate renewal, with no change on the iPad: .\generate.ps1 -Renew
# Undo the most recent renewal: .\generate.ps1 -Rollback
param([switch]$Renew, [switch]$Rollback)
if ($Renew -and $Rollback) { throw 'Use -Renew or -Rollback, not both.' }
$ErrorActionPreference = 'Stop'
$openssl = (Get-Command openssl.exe -ErrorAction SilentlyContinue).Source
if (!$openssl) { $openssl = Join-Path $env:ProgramFiles 'Git\usr\bin\openssl.exe' }
if (!(Test-Path $openssl)) { throw 'Install OpenSSL 3 or Git for Windows first.' }
# SHA-256 through .NET directly. Get-FileHash lives in a script module that Windows PowerShell 5.1
# cannot load when it inherits PowerShell 7's PSModulePath (for example when started from pwsh,
# an IDE or an agent), so it is avoided. Nothing here changes PowerShell's own configuration.
function Get-RelaySha256([string]$Path) {
    $full = (Resolve-Path -LiteralPath $Path).ProviderPath
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try { $bytes = $sha.ComputeHash([System.IO.File]::ReadAllBytes($full)) } finally { $sha.Dispose() }
    ([System.BitConverter]::ToString($bytes)) -replace '-', ''
}

function Invoke-RelayOpenSSL {
    & $openssl @args
    if ($LASTEXITCODE) { throw 'OpenSSL failed' }
}
function Test-ValidFor([string]$Cert, [int]$Days) {
    & $openssl x509 -in $Cert -noout -checkend ($Days * 86400) | Out-Null
    return ($LASTEXITCODE -eq 0)
}
function New-ClientCert([string]$Key, [string]$Cert) {
    Invoke-RelayOpenSSL req -newkey rsa:2048 -nodes -keyout $Key -out client.csr -subj '/CN=relay Windows client'
    Set-Content client.ext "basicConstraints=critical,CA:FALSE`nextendedKeyUsage=clientAuth`nkeyUsage=critical,digitalSignature" -Encoding ascii
    Invoke-RelayOpenSSL x509 -req -in client.csr -CA client-ca.pem -CAkey client-ca.key -CAcreateserial -out $Cert -days 365 -extfile client.ext
    Invoke-RelayOpenSSL verify -purpose sslclient -CAfile client-ca.pem $Cert
}
function Test-KeyMatchesCert([string]$Key, [string]$Cert) {
    $fromKey = (& $openssl pkey -in $Key -pubout) -join "`n"
    $fromCert = (& $openssl x509 -in $Cert -noout -pubkey) -join "`n"
    return ($fromKey -and $fromKey -eq $fromCert)
}
$base = Join-Path $env:LOCALAPPDATA aShellRelay

if ($Rollback) {
    Push-Location $base
    try {
        $latest = Get-ChildItem -Filter 'client.pem.*.bak' | Sort-Object Name -Descending | Select-Object -First 1
        if (!$latest) { throw "No renewal backup found in $base." }
        $stamp = $latest.Name.Substring('client.pem.'.Length).Replace('.bak', '')
        $oldKey = "client.key.$stamp.bak"
        if (!(Test-Path $oldKey)) { throw "Backup $oldKey is missing; nothing was changed." }
        if (!(Test-KeyMatchesCert $oldKey $latest.Name)) { throw 'The backup key and certificate do not match; nothing was changed.' }
        Invoke-RelayOpenSSL verify -purpose sslclient -CAfile client-ca.pem $latest.Name
        $undo = Get-Date -Format yyyyMMdd-HHmmss
        Move-Item client.key "client.key.$undo.rolledback"
        Move-Item client.pem "client.pem.$undo.rolledback"
        Move-Item $oldKey client.key
        Move-Item $latest.Name client.pem
        Write-Host "Restored the client certificate from $stamp. The replaced files end in .$undo.rolledback"
    } finally { Pop-Location }
    return
}

if ($Renew) {
    foreach ($f in 'client-ca.key', 'client-ca.pem') {
        if (!(Test-Path (Join-Path $base $f))) { throw "Missing $f in $base. Run .\generate.ps1 without -Renew for first-time setup." }
    }
    Push-Location $base
    try {
        if (!(Test-ValidFor client-ca.pem 30)) {
            throw "The client CA expires within 30 days. Move $base aside, run .\generate.ps1 and pair the iPad again."
        }
        if (!(Test-ValidFor client-ca.pem 365)) {
            Write-Warning 'The client CA expires within a year. The new certificate stops working when the CA does.'
            Invoke-RelayOpenSSL x509 -in client-ca.pem -noout -enddate
        }
        try {
            New-ClientCert client.new.key client.new.pem
            if (!(Test-KeyMatchesCert client.new.key client.new.pem)) { throw 'The new key and certificate do not match.' }
        } catch {
            Remove-Item client.new.key, client.new.pem -ErrorAction SilentlyContinue
            throw "Renewal failed before any file was replaced: $_"
        }
        $stamp = Get-Date -Format yyyyMMdd-HHmmss
        $moved = @()
        try {
            foreach ($f in 'client.key', 'client.pem') {
                if (Test-Path $f) { Move-Item $f "$f.$stamp.bak"; $moved += $f }
            }
            Move-Item client.new.key client.key
            Move-Item client.new.pem client.pem
        } catch {
            # Roll back: put the previous files back so the existing pairing keeps working.
            foreach ($f in 'client.key', 'client.pem') {
                if ($moved -contains $f) { Move-Item "$f.$stamp.bak" $f -Force }
            }
            Remove-Item client.new.key, client.new.pem -ErrorAction SilentlyContinue
            throw "Renewal failed while swapping files; the previous certificate was restored: $_"
        }
        Invoke-RelayOpenSSL x509 -in client.pem -noout -enddate
        Write-Host "Renewed the client certificate. Nothing changes on the iPad. Old files end in .$stamp.bak"
        Write-Host 'Test with: python check_mcp.py   Undo with: .\generate.ps1 -Rollback'
    } finally { Pop-Location }
    return
}

if (Test-Path $base) { throw 'Existing credential directory. Refusing to overwrite. To renew the client certificate, run .\generate.ps1 -Renew' }
New-Item -ItemType Directory -Path $base | Out-Null
$sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
icacls $base /inheritance:r /grant:r "*${sid}:(OI)(CI)F"
if ($LASTEXITCODE) { throw 'Cannot restrict permissions' }
Push-Location $base
try {
    # The CA lasts 10 years so the client certificate can be renewed without re-pairing the iPad.
    Invoke-RelayOpenSSL req -x509 -newkey rsa:2048 -nodes -keyout client-ca.key -out client-ca.pem -days 3650 -subj '/CN=relay client CA' -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign'
    New-ClientCert client.key client.pem
    Invoke-RelayOpenSSL x509 -in client-ca.pem -outform DER -out .relay-client-ca.der
    Write-Host "SHA256 $(Get-RelaySha256 .relay-client-ca.der)  .relay-client-ca.der"
    Write-Host "Transfer ONLY $base\.relay-client-ca.der"
} finally { Pop-Location }
