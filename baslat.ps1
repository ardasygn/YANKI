$ErrorActionPreference = "Stop"

# 1) Sanal ortam yoksa oluştur
if (-not (Test-Path ".\venv\Scripts\python.exe")) {
    python -m venv venv
}

# 2) Gerekli paketleri kur (anthropic yerine google-genai)
.\venv\Scripts\python.exe -m pip install flask twilio waitress google-genai

# 3) Google Gemini API anahtarı
$env:GEMINI_API_KEY = "BURAYA_GEMINI_API_KEY"

# 4) Botu Waitress ile başlat (portu Twilio/ngrok ayarına göre düzenle)
Write-Host "Yanki botu başlatılıyor..." -ForegroundColor Green
.\venv\Scripts\python.exe -m waitress --host=0.0.0.0 --port=6931 app:app