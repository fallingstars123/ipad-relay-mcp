# First-time setup: .\generate.ps1
# Yearly client certificate renewal, with no change on the iPad: .\generate.ps1 -Renew
param([switch]$Renew)
$ErrorActionPreference = 'Stop'
$openssl = (Get-Command openssl.exe -ErrorAction SilentlyContinue).Source
if (!$openssl) { $openssl = Join-Path $env:ProgramFiles 'Git\usr\bin\openssl.exe' }
if (!(Test-Path $openssl)) { throw 'Install OpenSSL 3 or Git for Windows first.' }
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
$base = Join-Path $env:LOCALAPPDATA aShellRelay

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
        New-ClientCert client.new.key client.new.pem
        $stamp = Get-Date -Format yyyyMMdd-HHmmss
        foreach ($f in 'client.key', 'client.pem') {
            if (Test-Path $f) { Move-Item $f "$f.$stamp.bak" }
        }
        Move-Item client.new.key client.key
        Move-Item client.new.pem client.pem
        Invoke-RelayOpenSSL x509 -in client.pem -noout -enddate
        Write-Host "Renewed the client certificate. Nothing changes on the iPad. Old files end in .$stamp.bak"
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
    Get-FileHash .relay-client-ca.der
    Write-Host "Transfer ONLY $base\.relay-client-ca.der"
} finally { Pop-Location }
