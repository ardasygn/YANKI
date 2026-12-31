$ErrorActionPreference = "Stop"

# 1) Sanal ortam yoksa olustur
if (-not (Test-Path ".\venv\Scripts\python.exe")) {
    python -m venv venv
}

# 2) Gerekli paketleri kur (FastAPI + Uvicorn + WebSockets + Twilio + Gemini Live + Lokal STT/Hakem)
.\venv\Scripts\python.exe -m pip install fastapi "uvicorn[standard]" websockets twilio google-genai python-multipart "audioop-lts; python_version >= '3.13'" onnxruntime tokenizers numpy faster-whisper

# 3) Google Gemini API anahtari
$env:GEMINI_API_KEY = "BURAYA_GEMINI_API_KEY"

# 4) Twilio + Live ses ve guvenlik ayarlari
$env:TWILIO_ACCOUNT_SID = "BURAYA_TWILIO_ACCOUNT_SID"
$env:TWILIO_AUTH_TOKEN  = "BURAYA_TWILIO_AUTH_TOKEN"
$env:TWILIO_FROM_NUMBER = "+1XXXXXXXXXX"
$env:PUBLIC_URL         = "https://yanki.example.com"
$env:VARSAYILAN_NUMARA  = "+905001112233"
if (-not $env:PORT) {
    $env:PORT = "6931"
}

# Guvenlik: Twilio webhook imza dogrulama, tek kullanimlik sifreli stream token ve guclu dis arama sifresi
$env:TWILIO_IMZA_DOGRULA = "true"
if (-not $env:ARA_SIFRE) {
    $araBytes = New-Object byte[] 16
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($araBytes)
    $env:ARA_SIFRE = ([System.BitConverter]::ToString($araBytes) -replace "-", "").ToLowerInvariant()
}
if (-not $env:STREAM_TOKEN_SECRET) {
    $tokBytes = New-Object byte[] 32
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($tokBytes)
    $env:STREAM_TOKEN_SECRET = ([System.BitConverter]::ToString($tokBytes) -replace "-", "").ToLowerInvariant()
}

# Kontrollu dis arama ve fatura koruma limitleri
$env:IZINLI_NUMARALAR          = "+905001112233"
$env:GUNLUK_ARAMA_LIMITI       = "20"
$env:GUNLUK_MALIYET_TAVANI_USD = "3.0"
$env:TEKRAR_ARAMA_BEKLEME_SN   = "30"

# Ses ve dusuk gecikme ayarlari
$env:LIVE_MODEL          = ""
$env:LIVE_VOICE          = "Aoede"
$env:SES_FILTRE          = "true"
$env:TOKEN_TASARRUF_MODU = "true"
$env:GONDERIM_MODU       = "akisli"
$env:SESSIZLIK_MS        = "600"
$env:KONUSMA_ESIK_RMS    = "450"
$env:BEKLEME_MUZIK       = "true"
$env:SOZ_KESME_MODU      = "akilli"
$env:SOZ_KESME_SURE_MS   = "1400"
$env:CALDIR_ARA_AKTIF      = "true"
$env:GERI_ARAMA_GECIKME_SN = "3"
$env:LIVE_ANLAM_HAKEMI     = "true"
$env:HAKEM_MODEL           = "minilm"
$env:LIVE_STT_MODEL        = "tiny"
$env:HAKEM_CPU_THREADS     = "2"

# 5) Tek pencerede interaktif kontrol panelini ve gomulu Uvicorn sunucusunu baslat
.\venv\Scripts\python.exe panel.py
