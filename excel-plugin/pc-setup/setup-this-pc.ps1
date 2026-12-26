# Tessallite Excel add-in - one-time setup of a Windows PC (Bug-10633).
#
# Called by 1-setup-this-pc.cmd from the add-in share. The share holds:
#   addin\manifest.xml               the add-in manifest (its SourceLocation names the server)
#   pc-setup.json                    the deployment's public gateway URL (no credentials)
# For a local development authority only:
#   certs\tessallite-local-ca.crt    the server's certificate authority (public part only)
#   certs\tessallite-local-ca.crl    the authority's revocation list (Bug-12149)
#
# Every step is verified after it runs; "ok" is printed only from the verification,
# never from the exit code of the tool that made the change. The script exits 1 on
# the first failed step.
#
# The certificate authority is identified by its THUMBPRINT, never by its name: two
# Tessallite servers can each have a CA called "Tessallite Local Dev CA", and a
# name-based check or delete confuses them. The revocation list is identified the
# same way, by the SHA-1 hash Windows files it under.
$ErrorActionPreference = 'Stop'
$share = Split-Path -Parent $MyInvocation.MyCommand.Path
$manifest = Join-Path $share 'addin\manifest.xml'
$configFile = Join-Path $share 'pc-setup.json'
$caFile = Join-Path $share 'certs\tessallite-local-ca.crt'
$crlFile = Join-Path $share 'certs\tessallite-local-ca.crl'
$catalogId = '{6f1c2a52-7d3e-4b1a-9a57-2e0b7c3d9a11}'

function Fail([string]$message) {
    Write-Host "   FAILED - $message"
    exit 1
}

# --- 1. Read the server address from the add-in manifest -------------------
Write-Host '== 1. Read the add-in server address from the shared manifest'
if (-not (Test-Path -LiteralPath $manifest)) { Fail "no manifest at $manifest" }
try {
    $sourceUrl = ([xml](Get-Content -LiteralPath $manifest -Raw)).OfficeApp.DefaultSettings.SourceLocation.DefaultValue
    $addinUri = [Uri]$sourceUrl
    if (-not $addinUri.IsAbsoluteUri -or $addinUri.Scheme -ne 'https') {
        throw 'SourceLocation must be an absolute HTTPS URL'
    }
} catch { Fail "cannot read SourceLocation from ${manifest}: $($_.Exception.Message)" }
$server = $addinUri.Host
Write-Host "   ok - add-in host $($addinUri.Scheme)://$($addinUri.Authority)"
if (-not (Test-Path -LiteralPath $configFile)) {
    Fail "no public gateway configuration at $configFile. Copy pc-setup.example.json to pc-setup.json and set GATEWAY_XMLA_PUBLIC_URL to the deployment's configured public gateway URL."
}
try {
    $config = Get-Content -LiteralPath $configFile -Raw | ConvertFrom-Json
    $gatewayUri = [Uri]$config.GATEWAY_XMLA_PUBLIC_URL
    if (-not $gatewayUri.IsAbsoluteUri -or $gatewayUri.Scheme -ne 'https' -or
        $gatewayUri.UserInfo -or $gatewayUri.Query -or $gatewayUri.Fragment) {
        throw 'GATEWAY_XMLA_PUBLIC_URL must be an absolute HTTPS URL without credentials, a query or a fragment'
    }
    $gatewayUrl = $gatewayUri.GetLeftPart([UriPartial]::Authority) + '/health'
} catch { Fail "cannot read the public gateway URL from ${configFile}: $($_.Exception.Message)" }
Write-Host "   ok - gateway HTTPS check $gatewayUrl"

# --- 2. The server name resolves ------------------------------------------
Write-Host "== 2. Can this PC reach the Tessallite server `"$server`"?"
try { [void][Net.Dns]::GetHostAddresses($server) } catch {
    Fail "`"$server`" does not resolve. Ask your administrator for its address and add a line '<address>  $server' to C:\Windows\System32\drivers\etc\hosts as Administrator, then run this script again."
}
Write-Host '   ok'

# --- 3. Trust the server's certificate authority and install its revocation list --
# The task pane trusts the user store, but TESSALLITE.* formulas (custom functions)
# validate TLS against the machine Root store only, so the CA goes there.
# Windows clients that enforce revocation checking (Schannel after a Windows update,
# WinHTTP, the Analysis Services client, Npgsql) refuse a certificate whose revocation
# status they cannot obtain. The server publishes its revocation list over HTTP; a
# copy in the machine CA store keeps the check passing when that address is
# unreachable from this PC (Bug-12149).
function Install-LocalTrust {
    Write-Host '== 3. Trust the Tessallite certificate authority and its revocation list (machine store)'
    if (-not (Test-Path -LiteralPath $crlFile)) {
        Fail "no revocation list at $crlFile. Copy tessallite-local-ca.crl from the server's tessallite\infra\certs folder into the share's certs folder, then run this script again."
    }
    try {
        $ca = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2 $caFile
    } catch { Fail "cannot read ${caFile}: $($_.Exception.Message)" }
    $thumb = $ca.Thumbprint
    $machinePath = "Cert:\LocalMachine\Root\$thumb"
    $crlHash = (Get-FileHash -LiteralPath $crlFile -Algorithm SHA1).Hash
    $crlPath = "HKLM:\SOFTWARE\Microsoft\SystemCertificates\CA\CRLs\$crlHash"
    Write-Host "   certificate $($ca.Subject), thumbprint $thumb"
    Write-Host "   revocation list hash $crlHash"
    $installs = @()
    if (Test-Path -LiteralPath $machinePath) {
        Write-Host '   certificate already in the machine store'
    } else {
        # The elevated process may not see the share, so it installs a local copy.
        $tempCa = Join-Path $env:TEMP "tessallite-ca-$thumb.crt"
        Copy-Item -LiteralPath $caFile -Destination $tempCa -Force
        $installs += @{ Store = 'Root'; Path = $tempCa }
    }
    if (Test-Path -LiteralPath $crlPath) {
        Write-Host '   revocation list already in the machine store'
    } else {
        $tempCrl = Join-Path $env:TEMP "tessallite-ca-$crlHash.crl"
        Copy-Item -LiteralPath $crlFile -Destination $tempCrl -Force
        $installs += @{ Store = 'CA'; Path = $tempCrl }
    }
    # Invoke the native tool directly: cmd.exe expands percent variables even inside
    # quotes, so a temporary path must never pass through a command shell (Bug-12317).
    function Install-MachineCertificate([string]$store, [string]$file) {
        $certutil = Join-Path ([Environment]::SystemDirectory) 'certutil.exe'
        Start-Process -FilePath $certutil -ArgumentList @('-addstore', $store, ('"{0}"' -f $file)) -Verb RunAs -Wait -PassThru
    }
    foreach ($install in $installs) {
        Write-Host "   accept the administrator prompt to add $(Split-Path -Leaf $install.Path) to the machine $($install.Store) store"
        try {
            $p = Install-MachineCertificate $install.Store $install.Path
            Write-Host "   certutil exit code $($p.ExitCode)"
        } catch { Write-Host "   the administrator prompt was declined or failed: $($_.Exception.Message)" }
    }
    if (-not (Test-Path -LiteralPath $machinePath)) {
        Fail "the certificate with thumbprint $thumb is NOT in the machine Root store. Accept the administrator prompt and run this script again."
    }
    if (-not (Test-Path -LiteralPath $crlPath)) {
        Fail "the revocation list with hash $crlHash is NOT in the machine CA store. Accept the administrator prompt and run this script again."
    }
    Write-Host '   ok (verified in the machine store)'
}

if (Test-Path -LiteralPath $caFile) {
    Install-LocalTrust
} elseif (Test-Path -LiteralPath $crlFile) {
    Fail "revocation list supplied without its authority at $caFile"
} else {
    Write-Host '== 3. No local authority supplied. Using existing Windows trust.'
}

# --- 4. The server's HTTPS certificate is trusted, with revocation checking on ---
# curl.exe uses Windows Schannel with revocation checking, the strictest client on
# this PC; a server it accepts is also accepted by Excel, WinHTTP and the gateway
# clients. A missing or unreachable revocation source fails here, not in Excel.
Write-Host '== 4. Check the add-in host and the gateway over HTTPS (revocation checking on)'
$curl = Join-Path $env:SystemRoot 'System32\curl.exe'
if (-not (Test-Path -LiteralPath $curl)) { Fail "Windows curl.exe not found at $curl (Windows 10 1803 or later is required)" }
foreach ($url in @($sourceUrl, $gatewayUrl)) {
    # Windows PowerShell turns a native program's stderr into a terminating
    # error under 'Stop'; curl's own exit code decides the outcome here.
    $ErrorActionPreference = 'Continue'
    $out = (& $curl --silent --show-error --output NUL --write-out '%{http_code}' --max-time 15 $url 2>&1 | ForEach-Object { "$_" }) -join ' '
    $code = $LASTEXITCODE
    $ErrorActionPreference = 'Stop'
    if ($code -ne 0) { Fail "$url -> curl exit code $code ($out)" }
    if ("$out" -ne '200') { Fail "$url -> HTTP $out (expected 200)" }
    Write-Host "   ok - $url -> 200"
}

# --- 5. Register the share as a trusted add-in catalogue for Excel ----------
Write-Host '== 5. Register the shared folder as a trusted add-in catalogue for Excel'
$addinFolder = Join-Path $share 'addin'
$catalogs = 'HKCU:\Software\Microsoft\Office\16.0\WEF\TrustedCatalogs'
$key = "$catalogs\$catalogId"
# Excel shows one shared folder in its menu. When two are marked for the menu
# (Flags = 1), Excel deletes every trusted folder of the user at its next start,
# without a message (Bug-19618). Another folder's mark is never changed here.
if ($addinFolder.StartsWith('\\') -and (Test-Path -LiteralPath $catalogs)) {
    $marked = @(Get-ChildItem -LiteralPath $catalogs | Where-Object { $_.PSChildName -ne $catalogId } |
        ForEach-Object { Get-ItemProperty -LiteralPath $_.PSPath } |
        Where-Object { "$($_.Url)".StartsWith('\\') -and $_.Flags -eq 1 })
    if ($marked) {
        # An entry from an earlier run must not stay marked beside the other one.
        if (Test-Path -LiteralPath $key) { Set-ItemProperty -LiteralPath $key -Name Flags -Value 0 -Type DWord }
        if ($marked | Where-Object { $_.Url.TrimEnd('\') -eq $addinFolder }) {
            Write-Host "   ok - $addinFolder is already a trusted folder in Excel"
            exit 0
        }
        Fail (@(
            "Excel can show only one shared folder in its add-ins menu. On this PC that is already $($marked[0].Url)"
            'That folder stays as it is. To use Tessallite, do one of these:'
            "(a) Ask your administrator to copy $manifest into that folder under a new name, for example tessallite.xml."
            '(b) In Excel, open File > Options > Trust Center > Trust Center Settings > Trusted Add-in Catalogs and clear'
            '    Show in Menu for that folder. Close Excel and run this script again.'
            '    Excel then removes the add-ins of that folder, also those you already use.'
            '    Choose (a) if you still need them.'
        ) -join "`n   ")
    }
}
New-Item -Path $key -Force | Out-Null
New-ItemProperty -Path $key -Name Id -Value $catalogId -PropertyType String -Force | Out-Null
New-ItemProperty -Path $key -Name Url -Value $addinFolder -PropertyType String -Force | Out-Null
New-ItemProperty -Path $key -Name Flags -Value 1 -PropertyType DWord -Force | Out-Null
$saved = Get-ItemProperty -Path $key
if ($saved.Url -ne $addinFolder -or $saved.Flags -ne 1) { Fail "catalogue registry values did not persist under $key" }
Write-Host "   ok - $addinFolder"
exit 0
