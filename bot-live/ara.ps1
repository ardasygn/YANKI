param(
    [string]$Numara = "",
    [string]$Mesaj = "",
    [string]$Sifre = $env:ARA_SIFRE,
    [string]$Url = "http://127.0.0.1:6931/beni-ara"
)

if ([string]::IsNullOrWhiteSpace($Sifre)) {
    throw "Arama sifresi bos! Once `$env:ARA_SIFRE ortam degiskenini ayarlayin veya -Sifre parametresi ile en az 12 karakterli guclu sifre girin."
}

$body = @{ sifre = $Sifre }
if ($Numara) { $body["numara"] = $Numara }
if ($Mesaj)  { $body["mesaj"] = $Mesaj }

Invoke-RestMethod -Uri $Url -Method Post -Body $body
