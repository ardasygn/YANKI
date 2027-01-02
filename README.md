
# YANKI — Türkçe Gerçek Zamanlı Yapay Zeka Telefon Asistanı

**YANKI**, Twilio telefon altyapısı ile Google Gemini modellerini birleştiren, kişiye özel kalıcı hafızalı, düşük gecikmeli, lokal anlam hakemi destekli ve güvenlik/fatura korumalı Türkçe sesli telefon asistanı projesidir.

---

## Mimariler (3 Mod)

| Klasör | Mimari | Kullanım Senaryosu |
| --- | --- | --- |
| **`bot-live/`** *(Önerilen)* | **FastAPI + Uvicorn + Twilio Media Streams (`wss://`) + Gemini Live API** | Çift yönlü gerçek zamanlı ham ses akışı, doğal insan sesi, `mark` tabanlı akıllı söz kesme, lokal STT + NLI anlam hakemi, interaktif terminal paneli (`panel.ps1`) ve gelişmiş güvenlik/fatura koruması. |
| **`bot-arama/`** | **Flask + Waitress + Twilio TwiML (`<Gather>`) + Gemini API** | Dış arama (bot seni arar) + 0 TL çaldır-kapat geri arama (`/caldir-ara`) + bekleme müziği ve lokal ONNX anlam hakemi. |
| **`bot-aranma/`** | **Flask + Waitress + Twilio TwiML (`<Gather>`) + Gemini API** | Gelen arama (sen botu ararsın) + bekleme müziği ve lokal ONNX anlam hakemi. |

---

## Öne Çıkan Özellikler

- **Kişiye Özel Kalıcı Hafıza (`rehber.json`):**
  - `utf-8-sig` ve Türkçe ANSI (`cp1254`) uyumlu atomik JSON okuma/yazma.
  - Her numara için isim, konuşma tonu ve kalıcı hafıza notları (`isim_kaydet`, `hafiza_ekle`, `hafiza_sil`, `tum_hafizayi_sil` araçlarıyla görüşme sırasında otomatik güncellenir).
- **Akıllı Eşik Tabanlı Söz Kesme (`SOZ_KESME_MODU=akilli`, `SOZ_KESME_SURE_MS=1400`):**
  - `bot-live/ses_isleyici.py` içindeki `MarkTakipci`, Twilio ses oynatmayı tamamlayıp `event="mark"` yansıtana kadar oynatma durumunu hassas izler.
  - Yankı konuşurken gelen kısa eklemeler veya onaylar (`<= 1400 ms`) sözü bölmeden yerelde sıraya alınır; uzun konuşmalarda (`> 1400 ms`) `clear` ile anında söz kesilir ve konuşmanın başı kaybolmadan iletilir.
  - `GONDERIM_MODU=akisli` ve `SESSIZLIK_MS=600` ile sessizlikte Google'a **0 byte** gönderilir (token tasarrufu), konuşma başladığında canlı akış yapılır.
- **Lokal Anlam Hakemi (`minilm` ONNX INT8 + `faster-whisper` `tiny` INT8):**
  - `anlam_hakemi.py` (ONNX INT8 NLI, `HAKEM_MODEL=minilm`, `HAKEM_CPU_THREADS=2`) ve `bot-live/yerel_stt.py` (`faster-whisper` `tiny` INT8 CPU, PyTorch/ffmpeg gerektirmez) tamamen yerelde çalışır.
  - Boş onaylar (`YOKSAY`, ör. "hıhı", "tamam") **0 Gemini token** ile elenir; kritik düzeltmeler (`KRITIK_GUNCELLE`) anında yanıtı kesip günceller; ek sorular (`EKLE`) Yankı cümlesini bitirince sırayla işlenir.
- **0 TL Çaldır-Kapat Geri Arama (`POST /caldir-ara`):**
  - Gelen çağrıyı **hiç açmadan** `<Reject reason="busy"/>` döndürür (arayan operatöründen **0 TL**, Twilio gelen dakikadan **$0.00**).
  - Arayan izinli listedeyse (ve DNC/ret listesinde değilse) `GERI_ARAMA_GECIKME_SN` (varsayılan `3 sn`) sonra Twilio REST API üzerinden geri arar.
- **Güvenlik & Fatura Koruması (`bot-live/guvenlik.py`, `politika.json`):**
  - **Twilio İmza Doğrulaması (`TWILIO_IMZA_DOGRULA=true`):** Webhook uçlarında `X-Twilio-Signature` HMAC-SHA1 doğrulaması (fail-closed, geçersiz imzada `403`).
  - **Tek Kullanımlık Şifreli Stream Token (`STREAM_TOKEN_SECRET`):** TwiML `<Stream>` parametrelerinde düz metin telefon numarası taşınmaz; zaman damgalı, XOR-şifreli, HMAC-imzalı ve replay korumalı token kullanılır.
  - **Kontrollü Dış Arama:** En az 12 karakter güçlü `ARA_SIFRE`, fail-closed izin listesi (`izinli_numaralar` / `IZINLI_NUMARALAR`), merkezi ret/DNC listesi (`ret_listesi` / `/ret-ekle`), IP/saatlik hız limitleri, tekrar arama bekleme süresi, günlük arama kotası ve günlük USD maliyet tavanı (`CallDuration` ile güncel maliyet takibi).

---

## Hızlı Kurulum

### 1) Önkoşullar
- Python 3.12+ (Windows için PowerShell 5.1+)
- Google Gemini API anahtarı (`GEMINI_API_KEY`)
- Twilio hesabı (`TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER`)
  - **Twilio Console → Voice → Settings → Geo Permissions:** Aramayı hedeflediğiniz ülkeleri (ör. **Turkey +90**) işaretleyin.
  - Deneme (Trial) hesaplarında aranacak numaraları **Verified Caller IDs** altına ekleyin.
- `bot-live` için HTTPS/WSS tüneli (ör. `cloudflared tunnel --url http://127.0.0.1:6931` veya kendi HTTPS ters vekiliniz).

### 2) Ayarları Doldurun
İlgili klasördeki başlatma betiğinde (`baslat.ps1` veya `panel.ps1`) yer tutucu değerleri kendi bilgilerinizle değiştirin:
- `$env:GEMINI_API_KEY = "BURAYA_GEMINI_API_KEY"`
- `$env:TWILIO_ACCOUNT_SID = "BURAYA_TWILIO_ACCOUNT_SID"`
- `$env:TWILIO_AUTH_TOKEN = "BURAYA_TWILIO_AUTH_TOKEN"`
- `$env:TWILIO_FROM_NUMBER = "+1XXXXXXXXXX"`
- `$env:PUBLIC_URL = "https://yanki.example.com"`
- `$env:VARSAYILAN_NUMARA = "+905001112233"` / `$env:IZINLI_NUMARALAR = "+905001112233"` (ve `bot-live/politika.json`)

> **Güvenlik Notu:** Gerçek API anahtarlarınızı, Twilio tokenlarınızı ve kişisel telefon numaralarınızı hiçbir zaman herkese açık depolara commit etmeyin.

### 3) Başlatma

**Seçenek A — `bot-live` İnteraktif Terminal Paneli (Önerilen):**
```powershell
cd bot-live
./panel.ps1
```

**Seçenek B — `bot-live` Sunucu Modu:**
```powershell
cd bot-live
./baslat.ps1
```
Başka bir PowerShell penceresinden dış arama tetiklemek için:
```powershell
cd bot-live
$env:ARA_SIFRE = "<baslat.ps1-tarafindan-uretilen-sifre>"
./ara.ps1 -Numara "+905001112233" -Mesaj "Merhaba, kısa bir test araması yapıyorum."
```

**Seçenek C — `bot-arama` (Dış Arama) veya `bot-aranma` (Gelen Arama):**
```powershell
cd bot-arama   # veya cd bot-aranma
./baslat.ps1
```

---

## Twilio Webhook Ayarı

Twilio Console → **Phone Numbers → Manage → Active Numbers** → numaranız → **Voice Configuration**:

- **A call comes in (HTTP POST):**
  - **0 TL Çaldır-Kapat + Geri Arama (Önerilen):** `https://yanki.example.com/caldir-ara`
  - **Doğrudan Cevaplama:** `https://yanki.example.com/voice`
- **Call status changes (HTTP POST):**
  - `https://yanki.example.com/durum`

*(Not: `bot-live` Media Streams için adres mutlaka `https://` olmalıdır. `bot-arama` / `bot-aranma` TwiML modunda `http(s)://<SUNUCU_IP_VEYA_DOMAIN>:6931/...` kullanılabilir.)*

---

## Test Komutları

Bağımlılıklar kurulu ortamda (gerçek API kotası harcamadan mock oturumlarla):

```powershell
# bot-live kapsamlı güvenlik, ses işleyici, mark barge-in, yerel STT/hakem ve /caldir-ara testleri
cd bot-live
python -m unittest -v test_bot_live.py

# bot-arama lokal anlamsal söz kesme hakemi testleri
cd ..\bot-arama
python -m unittest -v test_anlam_hakemi.py
```

Detaylı `bot-live` yapılandırma seçenekleri için [bot-live/README.md](bot-live/README.md) dosyasına bakın.

---

## Katkıda Bulunanlar
- Arda Saygın ([@ardasygn](https://github.com/ardasygn))
- Halil Efe Şahan ([@HalilEfeS](https://github.com/HalilEfeS))
