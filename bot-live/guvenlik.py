"""Twilio webhook imza dogrulama, tek kullanimlik sifreli stream token ve dis arama guvenlik katmani."""

from __future__ import annotations

import base64
from collections import deque
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import threading
import time
from typing import Iterable

from twilio.request_validator import RequestValidator


_VARSAYILAN_DIZIN = os.path.dirname(os.path.abspath(__file__))
VARSAYILAN_POLITIKA_YOLU = os.path.join(_VARSAYILAN_DIZIN, "politika.json")
VARSAYILAN_DURUM_YOLU = os.path.join(_VARSAYILAN_DIZIN, "dis_arama_durum.json")

ZAYIF_SIFRELER = frozenset({"yanki-ara-1234", "123456", "password", "admin"})


def rakamlari_al(numara: str) -> str:
    """Telefon numarasindaki yalnizca rakamlari dondurur."""
    return re.sub(r"\D", "", str(numara or ""))


def numara_anahtari(numara: str) -> str:
    """Tekrar arama ve eslestirme icin kanonik numara anahtari (son 10 rakam veya tumu)."""
    rakam = rakamlari_al(numara)
    if len(rakam) >= 10:
        return rakam[-10:]
    return rakam


def numara_eslesir_mi(num1: str, num2: str) -> bool:
    """Iki telefon numarasini tam rakam eslesmesi veya son 10 rakam ile karsilastirir."""
    r1 = rakamlari_al(num1)
    r2 = rakamlari_al(num2)
    if not r1 or not r2:
        return False
    if r1 == r2:
        return True
    return len(r1) >= 10 and len(r2) >= 10 and r1[-10:] == r2[-10:]


def numara_listede_mi(numara: str, liste: Iterable[str]) -> bool:
    """Verilen numaranin listedeki herhangi bir kayitla eslesip eslesmedigini dondurur."""
    hedef = rakamlari_al(numara)
    if not hedef:
        return False
    for oge in liste:
        if numara_eslesir_mi(hedef, oge):
            return True
    return False


def _numara_listesi_ayristir(ham: str) -> list[str]:
    if not ham:
        return []
    parcalar = re.split(r"[,;\r\n]+", str(ham))
    return [p.strip() for p in parcalar if p and p.strip()]


def _b64u_encode(veri: bytes) -> str:
    return base64.urlsafe_b64encode(veri).decode("ascii").rstrip("=")


def _b64u_decode(metin: str) -> bytes:
    pad = "=" * ((4 - len(metin) % 4) % 4)
    return base64.urlsafe_b64decode((metin + pad).encode("ascii"))


def _json_oku(yol: str, varsayilan: dict) -> dict:
    for enc in ("utf-8-sig", "cp1254"):
        try:
            with open(yol, "r", encoding=enc) as f:
                veri = json.load(f)
                return veri if isinstance(veri, dict) else dict(varsayilan)
        except FileNotFoundError:
            return dict(varsayilan)
        except UnicodeDecodeError:
            continue
        except Exception as e:
            print(f"[GUVENLIK JSON OKUMA HATA] {yol}: {e}", flush=True)
            return dict(varsayilan)
    return dict(varsayilan)


def _json_yaz_atomik(yol: str, veri: dict) -> None:
    dizin = os.path.dirname(os.path.abspath(yol))
    if dizin:
        os.makedirs(dizin, exist_ok=True)
    gecici_yol = yol + ".tmp"
    with open(gecici_yol, "w", encoding="utf-8") as f:
        json.dump(veri, f, ensure_ascii=False, indent=2)
    os.replace(gecici_yol, yol)


def _env_int(ad: str, varsayilan: int) -> int:
    ham = os.environ.get(ad, "").strip()
    if not ham:
        return varsayilan
    try:
        return int(ham)
    except ValueError:
        return varsayilan


def _env_float(ad: str, varsayilan: float) -> float:
    ham = os.environ.get(ad, "").strip()
    if not ham:
        return varsayilan
    try:
        return float(ham)
    except ValueError:
        return varsayilan


def twilio_imza_dogrula(
    url: str,
    form_params: dict,
    signature: str,
    auth_token: str,
) -> bool:
    """Twilio X-Twilio-Signature basligini fail-closed olarak dogrular."""
    temiz_url = str(url or "").strip()
    temiz_imza = str(signature or "").strip()
    temiz_token = str(auth_token or "").strip()
    if not temiz_url or not temiz_imza or not temiz_token:
        return False

    try:
        parametreler = {str(k): str(v) for k, v in (form_params or {}).items()}
        validator = RequestValidator(temiz_token)
        return bool(validator.validate(temiz_url, parametreler, temiz_imza))
    except Exception:
        return False


class StreamTokenYoneticisi:
    """Zaman damgali, XOR-sifreli, HMAC-imzali ve tek kullanimlik WebSocket stream token yoneticisi."""

    def __init__(self, secret: str, ttl_sn: float = 60.0) -> None:
        temiz_secret = str(secret or "").strip()
        if not temiz_secret:
            raise ValueError("Stream token gizli anahtari bos olamaz.")
        self._secret_bytes = temiz_secret.encode("utf-8")
        self.ttl_sn = max(0.0, float(ttl_sn))
        self._lock = threading.Lock()
        self._kullanilan_noncelar: dict[str, int] = {}

    def _keystream_uret(self, ts_ms: int, nonce_hex: str, uzunluk: int) -> bytes:
        if uzunluk <= 0:
            return b""
        temel = hmac.new(
            self._secret_bytes,
            f"enc:{ts_ms}:{nonce_hex}".encode("utf-8"),
            hashlib.sha256,
        ).digest()
        if uzunluk <= len(temel):
            return temel[:uzunluk]

        bloklar = bytearray(temel)
        sayac = 1
        while len(bloklar) < uzunluk:
            bloklar.extend(hashlib.sha256(temel + sayac.to_bytes(4, "big")).digest())
            sayac += 1
        return bytes(bloklar[:uzunluk])

    def _mac_hesapla(self, govde: str) -> bytes:
        return hmac.new(
            self._secret_bytes,
            f"mac:{govde}".encode("utf-8"),
            hashlib.sha256,
        ).digest()

    def uret(self, payload: dict) -> str:
        """Taze milisaniye zaman damgasi ve 16-byte nonce ile tek kullanimlik sifreli token uretir."""
        ts_ms = int(time.time() * 1000)
        nonce_bytes = secrets.token_bytes(16)
        nonce_hex = nonce_bytes.hex()

        veri = dict(payload or {})
        veri["ts"] = ts_ms
        duz_metin = json.dumps(veri, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        keystream = self._keystream_uret(ts_ms, nonce_hex, len(duz_metin))
        sifreli = bytes(a ^ b for a, b in zip(duz_metin, keystream))

        nonce_b64 = _b64u_encode(nonce_bytes)
        cipher_b64 = _b64u_encode(sifreli)
        govde = f"{ts_ms}.{nonce_b64}.{cipher_b64}"
        sig_b64 = _b64u_encode(self._mac_hesapla(govde))
        return f"{govde}.{sig_b64}"

    def dogrula_ve_tuket(self, token: str) -> tuple[bool, dict | str]:
        """Tokeni dogrular, tazeligini ve tek kullanimlik durumunu kontrol eder, cozer ve tuketir."""
        temiz_token = str(token or "").strip()
        if not temiz_token:
            return False, "Token eksik."

        parcalar = temiz_token.split(".")
        if len(parcalar) != 4 or any(not p for p in parcalar):
            return False, "Token formati gecersiz."

        ts_str, nonce_b64, cipher_b64, sig_b64 = parcalar
        if not ts_str.isdigit():
            return False, "Token zaman damgasi gecersiz."
        ts_ms = int(ts_str)

        govde = f"{ts_str}.{nonce_b64}.{cipher_b64}"
        beklenen_sig = self._mac_hesapla(govde)
        try:
            gelen_sig = _b64u_decode(sig_b64)
        except Exception:
            return False, "Token imzasi gecersiz."

        if not hmac.compare_digest(beklenen_sig, gelen_sig):
            return False, "Token imzasi dogrulanamadi."

        now_ms = int(time.time() * 1000)
        ttl_ms = int(self.ttl_sn * 1000)
        if abs(now_ms - ts_ms) > ttl_ms:
            return False, "Token suresi dolmus."

        try:
            nonce_bytes = _b64u_decode(nonce_b64)
            sifreli = _b64u_decode(cipher_b64)
        except Exception:
            return False, "Token verisi bozuk."

        if len(nonce_bytes) != 16:
            return False, "Token nonce uzunlugu gecersiz."
        nonce_hex = nonce_bytes.hex()

        with self._lock:
            suresi_dolanlar = [
                k for k, eski_ts in self._kullanilan_noncelar.items()
                if abs(now_ms - eski_ts) > ttl_ms
            ]
            for k in suresi_dolanlar:
                self._kullanilan_noncelar.pop(k, None)

            if nonce_hex in self._kullanilan_noncelar:
                return False, "Token daha once kullanildi"

            self._kullanilan_noncelar[nonce_hex] = ts_ms

        try:
            keystream = self._keystream_uret(ts_ms, nonce_hex, len(sifreli))
            duz_metin = bytes(a ^ b for a, b in zip(sifreli, keystream))
            payload = json.loads(duz_metin.decode("utf-8"))
        except Exception:
            return False, "Token icerigi cozulemedi."

        if not isinstance(payload, dict) or payload.get("ts") != ts_ms:
            return False, "Token icerigi tutarsiz."

        return True, payload


class DisAramaKoruma:
    """Dis aramalarda sifre, ret listesi (DNC), izin listesi, hiz limiti, tekrar arama ve maliyet korumasi."""

    ZAYIF_SIFRELER = ZAYIF_SIFRELER

    def __init__(
        self,
        politika_yolu: str | None = None,
        durum_yolu: str | None = None,
        izinli_numaralar_env: str | None = None,
        ret_listesi_env: str | None = None,
        gunluk_arama_limiti: int | None = None,
        gunluk_maliyet_tavani_usd: float | None = None,
        tekrar_arama_bekleme_sn: int | None = None,
        ip_dakika_limit: int | None = None,
        genel_saat_limit: int | None = None,
    ) -> None:
        self.politika_yolu = politika_yolu or VARSAYILAN_POLITIKA_YOLU
        self.durum_yolu = durum_yolu or VARSAYILAN_DURUM_YOLU
        self._izinli_env_override = izinli_numaralar_env
        self._ret_env_override = ret_listesi_env

        self.gunluk_arama_limiti = (
            int(gunluk_arama_limiti)
            if gunluk_arama_limiti is not None
            else _env_int("GUNLUK_ARAMA_LIMITI", 20)
        )
        self.gunluk_maliyet_tavani_usd = (
            float(gunluk_maliyet_tavani_usd)
            if gunluk_maliyet_tavani_usd is not None
            else _env_float("GUNLUK_MALIYET_TAVANI_USD", 3.0)
        )
        self.tekrar_arama_bekleme_sn = (
            int(tekrar_arama_bekleme_sn)
            if tekrar_arama_bekleme_sn is not None
            else _env_int("TEKRAR_ARAMA_BEKLEME_SN", 300)
        )
        self.ip_dakika_limit = (
            int(ip_dakika_limit)
            if ip_dakika_limit is not None
            else _env_int("IP_DAKIKA_LIMIT", 5)
        )
        self.genel_saat_limit = (
            int(genel_saat_limit)
            if genel_saat_limit is not None
            else _env_int("GENEL_SAAT_LIMIT", 20)
        )

        self._lock = threading.Lock()
        self._ip_istekleri: dict[str, deque[float]] = {}
        self._genel_istekler: deque[float] = deque()

    @staticmethod
    def sifre_dogrula(gelen_sifre: str, beklenen_sifre: str) -> tuple[bool, str]:
        """Sabit zamanli sifre dogrulamasi; bos, kisa (<12) ve varsayilan zayif sifreleri reddeder."""
        beklenen = str(beklenen_sifre or "")
        gelen = str(gelen_sifre or "")

        if not beklenen.strip():
            return False, "Sunucu arama sifresi ayarlanmamis."
        if len(beklenen) < 12 or beklenen.strip().lower() in ZAYIF_SIFRELER:
            return (
                False,
                "Sunucu arama sifresi zayif veya varsayilan degerde; en az 12 karakter guclu sifre kullanin.",
            )
        if not gelen.strip():
            return False, "Arama sifresi eksik."
        if len(gelen) < 12 or gelen.strip().lower() in ZAYIF_SIFRELER:
            return False, "Gecersiz veya zayif sifre."
        if not hmac.compare_digest(gelen.encode("utf-8"), beklenen.encode("utf-8")):
            return False, "Yetkisiz istek: sifre hatali."
        return True, "OK"

    @staticmethod
    def _bugun_str() -> str:
        return time.strftime("%Y-%m-%d")

    def _politika_yukle_kilitsiz(self) -> dict:
        ham = _json_oku(self.politika_yolu, {"izinli_numaralar": [], "ret_listesi": []})
        izinli = ham.get("izinli_numaralar", [])
        ret = ham.get("ret_listesi", [])
        if not isinstance(izinli, list):
            izinli = []
        if not isinstance(ret, list):
            ret = []
        return {
            "izinli_numaralar": [str(n).strip() for n in izinli if str(n).strip()],
            "ret_listesi": [str(n).strip() for n in ret if str(n).strip()],
        }

    def _politika_kaydet_kilitsiz(self, politika: dict) -> None:
        _json_yaz_atomik(self.politika_yolu, politika)

    def _birlesik_listeler_kilitsiz(self) -> tuple[list[str], list[str]]:
        politika = self._politika_yukle_kilitsiz()
        izinli_env = (
            self._izinli_env_override
            if self._izinli_env_override is not None
            else os.environ.get("IZINLI_NUMARALAR", "")
        )
        ret_env = (
            self._ret_env_override
            if self._ret_env_override is not None
            else os.environ.get("RET_LISTESI", "")
        )

        izinli: list[str] = []
        for no in list(politika["izinli_numaralar"]) + _numara_listesi_ayristir(izinli_env):
            if not numara_listede_mi(no, izinli):
                izinli.append(no)

        ret: list[str] = []
        for no in list(politika["ret_listesi"]) + _numara_listesi_ayristir(ret_env):
            if not numara_listede_mi(no, ret):
                ret.append(no)

        return izinli, ret

    def _durum_yukle_kilitsiz(self) -> dict:
        bugun = self._bugun_str()
        varsayilan = {
            "tarih": bugun,
            "gunluk_arama_sayisi": 0,
            "gunluk_maliyet_usd": 0.0,
            "son_aramalar": {},
            "aramalar": {},
        }
        durum = _json_oku(self.durum_yolu, varsayilan)
        son_aramalar = durum.get("son_aramalar", {})
        if not isinstance(son_aramalar, dict):
            son_aramalar = {}

        if durum.get("tarih") != bugun:
            now = time.time()
            saklama_sn = max(self.tekrar_arama_bekleme_sn, 86400)
            temiz_son = {
                k: float(v)
                for k, v in son_aramalar.items()
                if isinstance(v, (int, float)) and (now - float(v)) <= saklama_sn
            }
            return {
                "tarih": bugun,
                "gunluk_arama_sayisi": 0,
                "gunluk_maliyet_usd": 0.0,
                "son_aramalar": temiz_son,
                "aramalar": {},
            }

        aramalar = durum.get("aramalar", {})
        if not isinstance(aramalar, dict):
            aramalar = {}

        return {
            "tarih": bugun,
            "gunluk_arama_sayisi": int(durum.get("gunluk_arama_sayisi", 0) or 0),
            "gunluk_maliyet_usd": float(durum.get("gunluk_maliyet_usd", 0.0) or 0.0),
            "son_aramalar": son_aramalar,
            "aramalar": aramalar,
        }

    def _durum_kaydet_kilitsiz(self, durum: dict) -> None:
        _json_yaz_atomik(self.durum_yolu, durum)

    def izin_ve_limit_kontrol(
        self,
        hedef_no: str,
        istemci_ip: str,
        tahmini_maliyet_usd: float = 0.25,
    ) -> tuple[bool, int, str]:
        """Dis arama oncesi DNC, izin listesi, hiz limiti, tekrar arama ve gunluk kota/maliyet kontrolu."""
        with self._lock:
            izinli_numaralar, ret_listesi = self._birlesik_listeler_kilitsiz()

            # a) Merkezi ret / DNC listesi (izinli listede olsa bile engellenir)
            if numara_listede_mi(hedef_no, ret_listesi):
                return False, 403, "Hedef numara merkezi ret (DNC) listesinde; arama engellendi."

            # b) Izin listesi (fail-closed: bos ise veya numara yoksa reddedilir)
            if not izinli_numaralar or not numara_listede_mi(hedef_no, izinli_numaralar):
                return False, 403, "Hedef numara izinli arama listesinde (allowlist) degil."

            # c) IP bazli (dakikalik) ve genel (saatlik) kayan pencere hiz limitleri
            now = time.time()
            ip_anahtar = str(istemci_ip or "bilinmeyen").strip() or "bilinmeyen"
            ip_kuyruk = self._ip_istekleri.setdefault(ip_anahtar, deque())
            while ip_kuyruk and (now - ip_kuyruk[0]) >= 60.0:
                ip_kuyruk.popleft()
            if self.ip_dakika_limit <= 0 or len(ip_kuyruk) >= self.ip_dakika_limit:
                return (
                    False,
                    429,
                    f"IP bazli hiz limiti asildi ({self.ip_dakika_limit} istek/dakika).",
                )

            while self._genel_istekler and (now - self._genel_istekler[0]) >= 3600.0:
                self._genel_istekler.popleft()
            if self.genel_saat_limit <= 0 or len(self._genel_istekler) >= self.genel_saat_limit:
                return (
                    False,
                    429,
                    f"Genel saatlik dis arama hiz limiti asildi ({self.genel_saat_limit} istek/saat).",
                )

            ip_kuyruk.append(now)
            self._genel_istekler.append(now)

            # d) Numara bazli tekrar arama bekleme suresi (anti-redial cooldown)
            durum = self._durum_yukle_kilitsiz()
            anahtar = numara_anahtari(hedef_no)
            son_ts = durum["son_aramalar"].get(anahtar)
            if son_ts is not None and self.tekrar_arama_bekleme_sn > 0:
                gecen = now - float(son_ts)
                if gecen < self.tekrar_arama_bekleme_sn:
                    kalan = max(1, int(math.ceil(self.tekrar_arama_bekleme_sn - gecen)))
                    return (
                        False,
                        429,
                        f"Bu numara yakin zamanda arandi; tekrar aramak icin {kalan} sn bekleyin.",
                    )

            # e) Gunluk arama sayisi kotasi ve gunluk maliyet tavani
            if durum["gunluk_arama_sayisi"] >= self.gunluk_arama_limiti:
                return (
                    False,
                    429,
                    f"Gunluk dis arama limiti asildi ({durum['gunluk_arama_sayisi']}/{self.gunluk_arama_limiti}).",
                )

            tahmini = max(0.0, float(tahmini_maliyet_usd))
            mevcut_maliyet = float(durum["gunluk_maliyet_usd"])
            if self.gunluk_maliyet_tavani_usd <= 0 or (mevcut_maliyet + tahmini) > (
                self.gunluk_maliyet_tavani_usd + 1e-9
            ):
                return (
                    False,
                    429,
                    f"Gunluk maliyet tavani asildi (${mevcut_maliyet:.2f} + ${tahmini:.2f} > ${self.gunluk_maliyet_tavani_usd:.2f}).",
                )

            return True, 200, "OK"

    def arama_kaydet(
        self,
        hedef_no: str,
        call_sid: str,
        istemci_ip: str,
        tahmini_maliyet_usd: float = 0.25,
    ) -> None:
        """Baslatilan dis aramayi atomik olarak dis_arama_durum.json dosyasina kaydeder."""
        with self._lock:
            durum = self._durum_yukle_kilitsiz()
            now = time.time()
            tahmini = max(0.0, float(tahmini_maliyet_usd))

            durum["gunluk_arama_sayisi"] = int(durum["gunluk_arama_sayisi"]) + 1
            durum["gunluk_maliyet_usd"] = round(float(durum["gunluk_maliyet_usd"]) + tahmini, 6)

            anahtar = numara_anahtari(hedef_no)
            if anahtar:
                durum["son_aramalar"][anahtar] = now

            sid = str(call_sid or f"local-{int(now * 1000)}").strip()
            durum["aramalar"][sid] = {
                "numara": str(hedef_no or "").strip(),
                "ip": str(istemci_ip or "").strip(),
                "baslangic_ts": now,
                "tahmini_maliyet_usd": tahmini,
                "gercek_maliyet_usd": None,
                "sure_sn": None,
            }
            self._durum_kaydet_kilitsiz(durum)

    def arama_maliyeti_guncelle(
        self,
        call_sid: str,
        sure_sn: int,
        dk_ucret_usd: float = 0.25,
    ) -> float:
        """Twilio /durum CallDuration degerine gore gunluk maliyeti atomik olarak gunceller."""
        sure = max(0, int(sure_sn or 0))
        dk_ucret = max(0.0, float(dk_ucret_usd))
        gercek_maliyet = round(math.ceil(sure / 60.0) * dk_ucret, 6) if sure > 0 else 0.0

        with self._lock:
            durum = self._durum_yukle_kilitsiz()
            sid = str(call_sid or "").strip()
            kayit = durum["aramalar"].get(sid) if sid else None

            if isinstance(kayit, dict):
                if kayit.get("gercek_maliyet_usd") is not None:
                    onceki = float(kayit["gercek_maliyet_usd"])
                else:
                    onceki = float(kayit.get("tahmini_maliyet_usd", 0.0))
                fark = gercek_maliyet - onceki
                durum["gunluk_maliyet_usd"] = round(
                    max(0.0, float(durum["gunluk_maliyet_usd"]) + fark), 6
                )
                kayit["gercek_maliyet_usd"] = gercek_maliyet
                kayit["sure_sn"] = sure
            else:
                durum["gunluk_maliyet_usd"] = round(
                    float(durum["gunluk_maliyet_usd"]) + gercek_maliyet, 6
                )
                if sid:
                    durum["aramalar"][sid] = {
                        "numara": "",
                        "ip": "",
                        "baslangic_ts": time.time(),
                        "tahmini_maliyet_usd": 0.0,
                        "gercek_maliyet_usd": gercek_maliyet,
                        "sure_sn": sure,
                    }

            self._durum_kaydet_kilitsiz(durum)
            return gercek_maliyet

    def izinli_ekle(self, numara: str) -> bool:
        """Numarayi politika.json izinli_numaralar listesine atomik olarak ekler."""
        temiz = str(numara or "").strip()
        if len(rakamlari_al(temiz)) < 7:
            return False
        with self._lock:
            politika = self._politika_yukle_kilitsiz()
            if numara_listede_mi(temiz, politika["izinli_numaralar"]):
                return False
            politika["izinli_numaralar"].append(temiz)
            self._politika_kaydet_kilitsiz(politika)
            return True

    def izinli_cikar(self, numara: str) -> bool:
        """Eslesen numara(lar)i politika.json izinli_numaralar listesinden atomik olarak cikarir."""
        temiz = str(numara or "").strip()
        if not rakamlari_al(temiz):
            return False
        with self._lock:
            politika = self._politika_yukle_kilitsiz()
            kalan = [n for n in politika["izinli_numaralar"] if not numara_eslesir_mi(n, temiz)]
            if len(kalan) == len(politika["izinli_numaralar"]):
                return False
            politika["izinli_numaralar"] = kalan
            self._politika_kaydet_kilitsiz(politika)
            return True

    def politika_getir(self) -> dict:
        """politika.json ve ortam degiskenlerindeki izinli/ret listelerini tekillestirilmis olarak dondurur."""
        with self._lock:
            izinli, ret = self._birlesik_listeler_kilitsiz()
            return {
                "izinli_numaralar": izinli,
                "ret_listesi": ret,
            }

    def ret_ekle(self, numara: str) -> bool:
        """Numarayi merkezi ret (DNC) listesine atomik olarak ekler."""
        temiz = str(numara or "").strip()
        if not rakamlari_al(temiz):
            return False
        with self._lock:
            politika = self._politika_yukle_kilitsiz()
            if not numara_listede_mi(temiz, politika["ret_listesi"]):
                politika["ret_listesi"].append(temiz)
                self._politika_kaydet_kilitsiz(politika)
            return True

    def ret_cikar(self, numara: str) -> bool:
        """Numarayi merkezi ret (DNC) listesinden cikarir."""
        temiz = str(numara or "").strip()
        if not rakamlari_al(temiz):
            return False
        with self._lock:
            politika = self._politika_yukle_kilitsiz()
            kalan = [n for n in politika["ret_listesi"] if not numara_eslesir_mi(n, temiz)]
            if len(kalan) == len(politika["ret_listesi"]):
                return False
            politika["ret_listesi"] = kalan
            self._politika_kaydet_kilitsiz(politika)
            return True

    def durum_ozeti(self) -> dict:
        """Gunluk kota, maliyet ve aktif politika listelerinin ozetini dondurur."""
        with self._lock:
            izinli, ret = self._birlesik_listeler_kilitsiz()
            durum = self._durum_yukle_kilitsiz()
            return {
                "tarih": durum["tarih"],
                "gunluk_arama_sayisi": durum["gunluk_arama_sayisi"],
                "gunluk_arama_limiti": self.gunluk_arama_limiti,
                "gunluk_maliyet_usd": round(float(durum["gunluk_maliyet_usd"]), 4),
                "gunluk_maliyet_tavani_usd": self.gunluk_maliyet_tavani_usd,
                "tekrar_arama_bekleme_sn": self.tekrar_arama_bekleme_sn,
                "ip_dakika_limit": self.ip_dakika_limit,
                "genel_saat_limit": self.genel_saat_limit,
                "izinli_numaralar": izinli,
                "ret_listesi": ret,
                "kayitli_arama_sayisi": len(durum.get("aramalar", {})),
            }
