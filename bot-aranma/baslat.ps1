$ErrorActionPreference = "Stop"

# 1) Sanal ortam yoksa oluştur
if (-not (Test-Path ".\venv\Scripts\python.exe")) {
    python -m venv venv
}

# 2) Gerekli paketleri kur (anthropic yerine google-genai + hafif ONNX hakem)
.\venv\Scripts\python.exe -m pip install flask twilio waitress google-genai onnxruntime tokenizers numpy

# 3) Google Gemini API anahtarı ve Anlamsal Soz Kesme Hakemi
$env:GEMINI_API_KEY     = "BURAYA_GEMINI_API_KEY"
$env:ANLAM_HAKEMI_AKTIF = "true"
$env:HAKEM_MODEL        = "minilm"
$env:HAKEM_CPU_THREADS  = "2"

# 4) Botu Waitress ile başlat (Twilio gelen arama adresi: http://SUNUCU_IP_VEYA_DOMAIN:6931/voice)
Write-Host "Yanki bot-aranma (gelen arama) baslatiliyor..." -ForegroundColor Green
.\venv\Scripts\python.exe -m waitress --host=0.0.0.0 --port=6931 app:app
