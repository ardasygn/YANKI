$ErrorActionPreference = "Stop"

# 1) Sanal ortam yoksa oluştur
if (-not (Test-Path ".\venv\Scripts\python.exe")) {
    python -m venv venv
}

# 2) Gerekli paketleri kur (anthropic yerine google-genai + hafif ONNX hakem)
.\venv\Scripts\python.exe -m pip install flask twilio waitress google-genai onnxruntime tokenizers numpy

# 3) Google Gemini API anahtarı
$env:GEMINI_API_KEY = "BURAYA_GEMINI_API_KEY"

# 4) Twilio dis arama ayarlari
$env:TWILIO_ACCOUNT_SID = "BURAYA_TWILIO_ACCOUNT_SID"
$env:TWILIO_AUTH_TOKEN  = "BURAYA_TWILIO_AUTH_TOKEN"
$env:TWILIO_FROM_NUMBER = "+1XXXXXXXXXX"
$env:PUBLIC_URL         = "http://SUNUCU_IP_VEYA_DOMAIN:6931"
$env:VARSAYILAN_NUMARA  = "+905001112233"
$env:ARA_SIFRE          = "BURAYA_GUCLU_SIFRE"
$env:ANLAM_HAKEMI_AKTIF          = "true"
$env:HAKEM_MODEL                 = "minilm"
$env:HAKEM_CPU_THREADS           = "2"
$env:TWILIO_IMZA_DOGRULA         = "true"
$env:CALDIR_ARA_AKTIF            = "true"
$env:GERI_ARAMA_GECIKME_SN       = "3"
$env:CALDIR_ARA_IZINLI_NUMARALAR = "+905001112233"
$env:CALDIR_ARA_BEKLEME_SN       = "45"

# 5) Sunucu ayağa kalkınca otomatik olarak tek sefer arama başlat
$aramaIsi = Start-Job -ArgumentList $env:ARA_SIFRE -ScriptBlock {
    param($sifre)
    $hazir = $false
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 500
        try {
            $null = Invoke-WebRequest -Uri "http://127.0.0.1:6931/" -UseBasicParsing -TimeoutSec 2
            $hazir = $true
            break
        } catch {
        }
    }
    if ($hazir) {
        try {
            Invoke-RestMethod -Uri "http://127.0.0.1:6931/beni-ara" -Method Post -Body @{ sifre = $sifre }
        } catch {
        }
    }
}

# 6) Botu Waitress ile başlat
Write-Host "Yanki bot-arama (dis arama) baslatiliyor, hazir olunca otomatik arayacak..." -ForegroundColor Green
try {
    .\venv\Scripts\python.exe -m waitress --host=0.0.0.0 --port=6931 app:app
} finally {
    if ($aramaIsi) {
        Stop-Job $aramaIsi -ErrorAction SilentlyContinue
        Remove-Job $aramaIsi -Force -ErrorAction SilentlyContinue
    }
}
