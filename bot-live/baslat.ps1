$ErrorActionPreference = "Stop"

# 1) Sanal ortam yoksa oluştur
if (-not (Test-Path ".\venv\Scripts\python.exe")) {
    python -m venv venv
}

# 2) Gerekli paketleri kur (FastAPI + Uvicorn + WebSockets + Twilio + Gemini Live + Lokal STT/Hakem)
.\venv\Scripts\python.exe -m pip install fastapi "uvicorn[standard]" websockets twilio google-genai python-multipart "audioop-lts; python_version >= '3.13'" onnxruntime tokenizers numpy faster-whisper

# 3) Google Gemini API anahtarı
$env:GEMINI_API_KEY = "BURAYA_GEMINI_API_KEY"

# 4) Twilio + Live ses ve guvenlik ayarlari
$env:TWILIO_ACCOUNT_SID = "BURAYA_TWILIO_ACCOUNT_SID"
$env:TWILIO_AUTH_TOKEN  = "BURAYA_TWILIO_AUTH_TOKEN"
$env:TWILIO_FROM_NUMBER = "+1XXXXXXXXXX"
# ONEMLI: Twilio Media Streams icin mutlaka https:// (wss://) gerekir, ham http://SUNUCU_IP:6931 calismaz!
# Ornek: cloudflared tunnel --url http://127.0.0.1:6931  -> aldigin https://xxxx.trycloudflare.com adresini yaz.
$env:PUBLIC_URL         = "https://yanki.example.com"
$env:VARSAYILAN_NUMARA  = "+905001112233"

# Guvenlik: Twilio webhook imza dogrulama, tek kullanimlik sifreli stream token ve guclu dis arama sifresi
$env:TWILIO_IMZA_DOGRULA = "true"
if (-not $env:ARA_SIFRE) {
    $araBytes = New-Object byte[] 16
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($araBytes)
    $env:ARA_SIFRE = ([System.BitConverter]::ToString($araBytes) -replace "-", "").ToLowerInvariant()
    Write-Host "  Oturum sifresi uretildi -> `$env:ARA_SIFRE = `"$($env:ARA_SIFRE)`"" -ForegroundColor Cyan
}
if (-not $env:STREAM_TOKEN_SECRET) {
    $tokBytes = New-Object byte[] 32
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($tokBytes)
    $env:STREAM_TOKEN_SECRET = ([System.BitConverter]::ToString($tokBytes) -replace "-", "").ToLowerInvariant()
}

# Kontrollu dis arama ve fatura koruma limitleri
$env:IZINLI_NUMARALAR         = "+905001112233"
$env:GUNLUK_ARAMA_LIMITI      = "20"
$env:GUNLUK_MALIYET_TAVANI_USD = "3.0"
$env:TEKRAR_ARAMA_BEKLEME_SN  = "30"

# Ses ve dusuk gecikme ayarlari
$env:LIVE_MODEL          = ""        # Bos birakirsan varsayilan sira: gemini-2.5-preview-12-2025 -> gemini-2.5-latest -> gemini-3.8-live -> gemini-4-live
$env:LIVE_VOICE          = "Aoede"   # Secenekler: Aoede, Puck, Charon, Kore, Fenrir, Zephyr
$env:SES_FILTRE          = "true"    # Hafif DSP temizlik (90Hz High-Pass + Soft AGC)
$env:TOKEN_TASARRUF_MODU = "true"    # Sessizlikte Google'a 0 byte gonderir
$env:GONDERIM_MODU       = "akisli"  # "akisli" (dusuk gecikmeli canli akis) veya "toplu"
$env:SESSIZLIK_MS        = "600"     # Cumle bitti sayilmasi icin sessizlik suresi (ms)
$env:SOZ_KESME_MODU      = "akilli"  # "akilli" (kisa ekleme siraya, >esik soz kes), "siraya_al", "kes", "yoksay"
$env:SOZ_KESME_SURE_MS   = "1400"    # Akilli mod esigi (ms, ~3 kelime)
$env:CALDIR_ARA_AKTIF      = "true"   # /caldir-ara ucuna gelen aramayi acmadan mesgule alir, 3 sn sonra geri arar
$env:GERI_ARAMA_GECIKME_SN = "3"      # Caldir-kapat geri arama bekleme suresi (sn)
$env:LIVE_ANLAM_HAKEMI     = "true"   # Lokal faster-whisper (tiny) + ONNX NLI (minilm) anlam hakemi
$env:HAKEM_MODEL           = "minilm" # ONNX NLI modeli ("minilm" veya "mdeberta")
$env:LIVE_STT_MODEL        = "tiny"   # faster-whisper modeli ("tiny" veya "base")
$env:HAKEM_CPU_THREADS     = "2"      # Lokal hakem & STT CPU cekirdek limiti (1..4)
$env:KONUSMA_ESIK_RMS    = "450"     # Yerel ses algilama esigi (kisik ses icin dusurulebilir)
$env:BEKLEME_MUZIK       = "true"    # Konusma bitince dusunme sirasinda bekleme melodisi calar
$env:OTOMATIK_ARA        = "false"   # Guvenlik geregi varsayilan kapali; acmak icin "true" yapin

# 5) İsteğe bağlı: sunucu açılınca otomatik 1 kez arama başlat (varsayilan kapali)
$aramaIsi = $null
if ($env:OTOMATIK_ARA -eq "true") {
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
}

# 6) Botu Uvicorn ile başlat (HTTP + WebSocket, temiz konsol modu)
try {
    .\venv\Scripts\python.exe -m uvicorn app:app --host 0.0.0.0 --port 6931 --no-access-log --log-level warning --no-use-colors
} finally {
    if ($aramaIsi) {
        Stop-Job $aramaIsi -ErrorAction SilentlyContinue
        Remove-Job $aramaIsi -Force -ErrorAction SilentlyContinue
    }
}
