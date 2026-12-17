$ErrorActionPreference = 'Stop'
$openssl = (Get-Command openssl.exe -ErrorAction SilentlyContinue).Source
if (!$openssl) { $openssl = Join-Path $env:ProgramFiles 'Git\usr\bin\openssl.exe' }
if (!(Test-Path $openssl)) { throw 'Install OpenSSL 3 or Git for Windows first.' }
function Invoke-RelayOpenSSL {
    & $openssl @args
    if ($LASTEXITCODE) { throw 'OpenSSL failed' }
}
$base = Join-Path $env:LOCALAPPDATA aShellRelay
if (Test-Path $base) { throw 'Existing credential directory. Refusing to overwrite.' }
New-Item -ItemType Directory -Path $base | Out-Null
$sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
icacls $base /inheritance:r /grant:r "*${sid}:(OI)(CI)F"
if ($LASTEXITCODE) { throw 'Cannot restrict permissions' }
Push-Location $base
try {
    Invoke-RelayOpenSSL req -x509 -newkey rsa:2048 -nodes -keyout client-ca.key -out client-ca.pem -days 365 -subj '/CN=relay client CA' -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign'
    Invoke-RelayOpenSSL req -newkey rsa:2048 -nodes -keyout client.key -out client.csr -subj '/CN=relay Windows client'
    Set-Content client.ext "basicConstraints=critical,CA:FALSE`nextendedKeyUsage=clientAuth`nkeyUsage=critical,digitalSignature" -Encoding ascii
    Invoke-RelayOpenSSL x509 -req -in client.csr -CA client-ca.pem -CAkey client-ca.key -CAcreateserial -out client.pem -days 365 -extfile client.ext
    Invoke-RelayOpenSSL x509 -in client-ca.pem -outform DER -out .relay-client-ca.der
    Invoke-RelayOpenSSL verify -purpose sslclient -CAfile client-ca.pem client.pem
    Get-FileHash .relay-client-ca.der
    Write-Host "Transfer ONLY $base\.relay-client-ca.der"
} finally { Pop-Location }
