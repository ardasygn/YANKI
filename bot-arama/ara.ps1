param(
    [string]$Numara = "",
    [string]$Mesaj = "",
    [string]$Sifre = $env:ARA_SIFRE,
    [string]$Url = "http://127.0.0.1:6931/beni-ara"
)

if (-not $Sifre) {
    throw "ARA_SIFRE bos! Once `$env:ARA_SIFRE = '<guclu-sifreniz>' ayarlayin veya -Sifre parametresi verin."
}

$body = @{ sifre = $Sifre }
if ($Numara) { $body["numara"] = $Numara }
if ($Mesaj)  { $body["mesaj"] = $Mesaj }

Invoke-RestMethod -Uri $Url -Method Post -Body $body
