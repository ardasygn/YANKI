# Yankı `bot-live` (Mimari 4 — Twilio Media Streams + Gemini Live API)

Bu klasörde Twilio **ne STT ne TTS yapar**; yalnızca ham sesi WebSocket (`wss://`) üzerinden aktarır. Konuşma anlama, doğal insan sesi üretme, **Twilio `mark` tabanlı doğru söz kesme (barge-in)**, düşük gecikmeli canlı ses akışı ve `rehber.json` hafıza araçları doğrudan **Gemini Live API** üzerinde çalışır.

### Öne Çıkan Özellikler
- **Sınırsız kotada doğrulanmış 3 modelle otomatik yedekleme:**
  1. `gemini-2.5-flash-native-audio-latest`
  2. `gemini-3.8-live`
  3. `gemini-4-live`
- **Güvenlik Katmanı (`guvenlik.py`):**
  - **Twilio Webhook İmza Doğrulaması (`TWILIO_IMZA_DOGRULA=true`):** `/voice`, `/webhook`, `/incoming`, `POST /` ve `/durum` uçlarında `X-Twilio-Signature` HMAC-SHA1 imzası doğrulanır; geçersiz/eksik imza `403` ile reddedilir.
  - **Zaman Damgalı Tek Kullanımlık Şifreli Stream Token (`STREAM_TOKEN_SECRET`):** `/voice` TwiML `<Stream>` içine düz metin telefon numarası yazılmaz; yalnızca şifreli ve tek kullanımlık `stream_token` gönderilir. `/media-stream` geçersiz, süresi dolmuş veya tekrar kullanılan tokenları `1008` ile kapatır.
- **Kontrollü Dış Arama & Fatura Koruması (`politika.json` + `dis_arama_durum.json`):**
  - Açılışta otomatik arama varsayılan olarak kapalıdır (`$env:OTOMATIK_ARA = "false"`).
  - En az 12 karakterli güçlü `$env:ARA_SIFRE` zorunludur (sabit zamanlı doğrulama).
  - **İzin Listesi (`izinli_numaralar` / `IZINLI_NUMARALAR`)** ve **Merkezi Ret / DNC Listesi (`ret_listesi` / `RET_LISTESI`)** kontrol edilir; ret listesindeki numara izinli listede olsa bile `403` ile engellenir.
  - **Hız Limitleri & Tekrar Arama Koruması:** IP başına dakikalık (`IP_DAKIKA_LIMIT=5`), genel saatlik (`GENEL_SAAT_LIMIT=20`), numara bazlı tekrar arama bekleme (`TEKRAR_ARAMA_BEKLEME_SN=300`), günlük arama kotası (`GUNLUK_ARAMA_LIMITI=20`) ve günlük maliyet tavanı (`GUNLUK_MALIYET_TAVANI_USD=3.0`) uygulanır (`429`). `/durum` webhook'undaki `CallDuration` ile gerçek çağrı maliyeti güncellenir.
  - **Yönetim Uçları (şifre korumalı):** `POST /ret-ekle` (numarayı merkezi ret listesine ekler), `GET /arama-durumu` (günlük kota, maliyet ve aktif listeleri JSON döner).
- **Doğru `mark` Tabanlı Akıllı Söz Kesme & Düşük Gecikme (`ses_isleyici.py`):**
  - `MarkTakipci`, Gemini `turn_complete` gönderdikten sonra bile Twilio ses oynatmayı bitirip `event="mark"` yansıtana kadar oynatma durumunu takip eder.
  - **Akıllı Söz Kesme / Sıraya Alma (`SOZ_KESME_MODU=akilli`, `SOZ_KESME_SURE_MS=1400`):** Yankı konuşurken gelen kısa eklemeler veya onay sözleri (~3 kelimeye kadar, `<= 1400 ms`) Yankı'nın sözünü kesmeden yerelde sıraya alınır ve Yankı cümlesini bitirir bitirmez (`mark` onayıyla) gönderilir; bu sayede yankı/kısa tepkilerden doğan **sonsuz kesilme döngüsü önlenir**. Arayan 1400 ms'den uzun konuşmaya devam ederse `clear` ile Yankı'yı keser ve konuşmanın başından itibaren korunan tüm sesi eksiksiz iletir. İstenirse `siraya_al` (asla kesmez, sıraya alır), `kes` (160 ms'de anında keser) veya `yoksay` (Yankı konuşurken mikrofonu yoksayar) seçilebilir.
  - **Lokal Anlam Hakemi (`LIVE_ANLAM_HAKEMI=true`, `yerel_stt.py` + `anlam_hakemi.py`):** Yankı konuşurken sıraya alınan kısa sesler lokal `faster-whisper` (`LIVE_STT_MODEL=tiny`, INT8 CPU) + ONNX NLI (`HAKEM_MODEL=minilm`, `HAKEM_CPU_THREADS=2`) ile değerlendirilir: boş onaylar (`YOKSAY`) 0 Gemini token ile atılır, kritik düzeltmeler (`KRITIK_GUNCELLE`) anında `clear` + birleşik bağlamla iletilir, ek sorular (`EKLE`) Yankı bitirince sırayla gönderilir.
  - **Çaldır-Kapat Geri Arama (`POST /caldir-ara`, `CALDIR_ARA_AKTIF=true`, `GERI_ARAMA_GECIKME_SN=3`):** Çağrıyı hiç açmadan `<Reject reason="busy"/>` döndürür (arayan 0 TL, Twilio gelen $0.00); izinli/DNC dışı numarayı 3 sn sonra Twilio üzerinden geri arar.
  - Varsayılan **`GONDERIM_MODU=akisli`** ve **`SESSIZLIK_MS=600`** ile sessizlikte Google'a **0 byte** gönderilir (token tasarrufu), konuşma başladığında ses anlık olarak canlı akıtılır ve 600 ms sessizlikte tur hızla tamamlanır.
- **Doğal ses seçenekleri (`$env:LIVE_VOICE`):** `Aoede`, `Puck`, `Charon`, `Kore`, `Fenrir`, `Zephyr`
- **Kalıcı hafıza:** Mevcut `Isim-TelNo` formatındaki `rehber.json` ve 4 araç (`isim_kaydet`, `hafiza_ekle`, `hafiza_sil`, `tum_hafizayi_sil`) aynen çalışır.

---

## Kurulum & Çalıştırma (3 Adım)

### 1) Ücretsiz HTTPS / WSS Tüneli Aç (Zorunlu)
Twilio Media Streams yalnızca **`https://` / `wss://`** adreslerine bağlanır. Ayrı bir PowerShell penceresinde **Cloudflare Quick Tunnel** başlat:

```powershell
# Kurulum (1 kez):
winget install Cloudflare.cloudflared

# Tüneli aç (kapatma, açık kalsın):
cloudflared tunnel --url http://127.0.0.1:6931
```
*(Alternatif: `ngrok http 6931`)*

Çıktıda verilen **`https://xxxx-xxxx.trycloudflare.com`** adresini kopyala.

### 2) `baslat.ps1` Dosyasını Kontrol Et ve Başlat
- `$env:TWILIO_ACCOUNT_SID`, `$env:TWILIO_AUTH_TOKEN`, `$env:PUBLIC_URL` ve `$env:IZINLI_NUMARALAR` ayarlarını kontrol et (`politika.json` ile birlikte çalışır).
- İstersen önceden kendi güçlü şifreni belirle (`$env:ARA_SIFRE = "..."`, en az 12 karakter); boş bırakırsan `baslat.ps1` oturum başında rastgele 32 karakterli güçlü şifre üretir ve ekrana yazar.
- İstersen `$env:LIVE_VOICE` (`Aoede`, `Charon`, `Puck` vb.), `$env:GONDERIM_MODU` (`akisli` / `toplu`), `$env:SESSIZLIK_MS` (`600`), `$env:SOZ_KESME_MODU` (`akilli` / `siraya_al` / `kes` / `yoksay`) veya `$env:SOZ_KESME_SURE_MS` (`1400`) değerlerini özelleştir.
- Başlat:
  ```powershell
  ./baslat.ps1
  ```

### 3) Arama Yap / Yönet / Aranma Ayarı
- **Bot seni arasın (Dış arama):** Başka bir PowerShell penceresinde önce `$env:ARA_SIFRE` değişkenini ayarla (veya `-Sifre` ver), ardından:
  ```powershell
  $env:ARA_SIFRE = "<baslat.ps1-sifreniz>"
  ./ara.ps1
  # veya farklı izinli numara + özel açılış mesajı:
  ./ara.ps1 -Numara "+905001112233" -Mesaj "Selam Kullanici, kısa bir hatırlatma için aradım."
  ```
- **Merkezi ret (DNC) listesine numara ekle / günlük durumu gör:**
  ```powershell
  Invoke-RestMethod -Uri "http://127.0.0.1:6931/ret-ekle" -Method Post -Body @{ sifre = $env:ARA_SIFRE; numara = "+905551112233" }
  Invoke-RestMethod -Uri "http://127.0.0.1:6931/arama-durumu?sifre=$env:ARA_SIFRE" -Method Get
  ```
- **Sen botu ara (Gelen arama):** Twilio Console → Active Numbers → numaran → **Voice Configuration → A call comes in**:
  - Doğrudan cevaplasın: `https://yanki.example.com/voice` (`HTTP POST`)
  - Çaldır-kapat (0 TL) + 3 sn sonra bot seni geri arasın: `https://yanki.example.com/caldir-ara` (`HTTP POST`)
