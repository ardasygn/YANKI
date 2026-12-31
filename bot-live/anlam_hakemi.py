"""bot-arama ve bot-aranma icin hafif lokal Anlamsal Soz Kesme Hakemi (Katman 0 kural + Katman 1 ONNX INT8 NLI)."""

from dataclasses import dataclass, field
import json
import os
import re
import threading
import time

__all__ = [
    "HAKEM_MODELLERI",
    "HakemKarari",
    "tr_kucult",
    "kalan_cumleleri_tahmin_et",
    "AnlamHakemi",
]

HAKEM_MODELLERI: dict[str, dict[str, str]] = {
    "minilm": {
        "repo": "onnx-community/multilingual-MiniLMv2-L6-mnli-xnli-ONNX",
        "onnx_file": "onnx/model_int8.onnx",
    },
    "mdeberta": {
        "repo": "Xenova/mDeBERTa-v3-base-xnli-multilingual-nli-2mil7",
        "onnx_file": "onnx/model_int8.onnx",
    },
}

_GURULTU_DESEN = re.compile(r"</?\s*noise\s*>|\[\s*noise\s*\]", flags=re.IGNORECASE)
_KELIME_DESEN = re.compile(r"[a-zçğıöşü0-9]+")
_CUMLE_BOL_DESEN = re.compile(r"(?<=[.!?…])\s+")

_ONAY_TEKIL = frozenset(
    {
        "evet",
        "hıhı",
        "hı",
        "hm",
        "hmm",
        "hmmm",
        "tamam",
        "ok",
        "okey",
        "aynen",
        "anladım",
        "anlıyorum",
        "peki",
        "süper",
        "harika",
        "güzel",
        "olur",
        "tabii",
        "tabi",
        "devam",
        "dinliyorum",
        "he",
        "hee",
        "eyvallah",
        "teşekkürler",
    }
)

_ONAY_COKLU = (
    "devam et",
    "sağ ol",
    "sorun değil",
    "önemli değil",
    "fark etmez",
)

_DEGIL_ISTISNALARI = (
    "değil mi",
    "sorun değil",
    "önemli değil",
    "fark etmez",
)

_KRITIK_IFADELER = (
    "hayır",
    "yok yok",
    "iptal",
    "vazgeçtim",
    "yanlış",
    "değil",
    "dur dur",
    "dur",
    "bekle",
    "kes",
    "boşver",
    "onu demedim",
    "öyle değil",
    "değiştir",
    "sil onu",
    "onu bırak",
)

_EKLE_IFADELER = (
    "bir de",
    "ayrıca",
    "ek olarak",
    "buna ek",
    "peki ya",
    "bir şey daha",
    "bunun yanında",
    "artı",
)

_H_YOKSAY = "Kişi onaylıyor ve memnun."
_H_EKLE = "Kişi yeni bir soru soruyor veya ek bilgi istiyor."
_H_KRITIK = "Kişi itiraz ediyor, reddediyor veya değiştirmek istiyor."


@dataclass
class HakemKarari:
    karar: str  # "YOKSAY" | "EKLE" | "KRITIK_GUNCELLE"
    guven: float
    katman: str  # "katman0" | "katman1_onnx" | "yedek"
    sure_ms: float
    neden: str
    skorlar: dict[str, float] = field(default_factory=dict)


def tr_kucult(metin: str) -> str:
    """Turkce I/İ uyumlu kucuk harfe cevirme."""
    return (metin or "").replace("İ", "i").replace("I", "ı").lower()


def _bool_env(ad: str, varsayilan: bool) -> bool:
    ham = os.environ.get(ad)
    if ham is None or not str(ham).strip():
        return varsayilan
    return str(ham).strip().lower() not in ("0", "false", "hayir", "no")


def _int_env(ad: str, varsayilan: int) -> int:
    ham = os.environ.get(ad)
    if ham is None or not str(ham).strip():
        return varsayilan
    try:
        return int(ham)
    except (TypeError, ValueError):
        return varsayilan


def kalan_cumleleri_tahmin_et(
    tam_metin: str,
    gecen_sn: float,
    hiz_karakter_sn: float = 13.5,
) -> str:
    """Okunan sureye gore sesli yanitin henuz okunmamis kuyruk cumlelerini tahmin eder."""
    metin = (tam_metin or "").strip()
    if not metin:
        return ""
    if gecen_sn <= 0.1:
        return metin

    hiz = max(1.0, float(hiz_karakter_sn))
    okunan = max(0.0, float(gecen_sn)) * hiz
    if okunan >= len(metin):
        return ""

    cumleler = [c.strip() for c in _CUMLE_BOL_DESEN.split(metin) if c.strip()]
    if not cumleler:
        return ""

    konum = 0
    for idx, cumle in enumerate(cumleler):
        cumle_uzunluk = len(cumle)
        esik = konum + 0.7 * cumle_uzunluk
        if okunan < esik:
            return " ".join(cumleler[idx:])
        konum += cumle_uzunluk + 1

    return ""


def _ifade_gecer_mi(bosluklu_metin: str, ifadeler: tuple[str, ...]) -> str | None:
    for ifade in ifadeler:
        if f" {ifade} " in bosluklu_metin:
            return ifade
    return None


def _saf_onay_mi(temiz_metin: str) -> bool:
    kalan = f" {temiz_metin} "
    for ifade in _ONAY_COKLU:
        kalan = kalan.replace(f" {ifade} ", " ")
    kelimeler = [k for k in kalan.split() if k]
    return all(k in _ONAY_TEKIL for k in kelimeler)


class AnlamHakemi:
    """Katman 0 hizli Turkce kurallar + Katman 1 lokal ONNX INT8 NLI anlamsal soz kesme hakemi."""

    def __init__(
        self,
        aktif: bool | None = None,
        model_profil: str | None = None,
        cpu_threads: int | None = None,
        cache_dir: str | None = None,
        oto_indir: bool | None = None,
    ) -> None:
        self.aktif: bool = _bool_env("ANLAM_HAKEMI_AKTIF", True) if aktif is None else bool(aktif)

        ham_profil = (
            model_profil
            if model_profil is not None
            else os.environ.get("HAKEM_MODEL", "minilm")
        )
        temiz_profil = (ham_profil or "minilm").strip().lower()
        self.model_profil: str = temiz_profil if temiz_profil in HAKEM_MODELLERI else "minilm"

        ham_threads = (
            cpu_threads if cpu_threads is not None else _int_env("HAKEM_CPU_THREADS", 2)
        )
        self.cpu_threads: int = max(1, min(4, int(ham_threads)))

        if cache_dir is not None:
            self.cache_dir: str = str(cache_dir)
        else:
            env_cache = (os.environ.get("HAKEM_CACHE_DIR") or "").strip()
            self.cache_dir = env_cache or os.path.join(
                os.path.dirname(os.path.abspath(__file__)), ".hakem_model"
            )

        self.oto_indir: bool = (
            _bool_env("HAKEM_OTO_INDIR", True) if oto_indir is None else bool(oto_indir)
        )

        self._yukleme_lock = threading.Lock()
        self._cikarim_lock = threading.Lock()
        self._arka_plan_basladi = False
        self._hazir = False
        self._son_hata = ""

        self._session = None
        self._tokenizer = None
        self._np = None
        self._input_names: list[str] = []
        self._ent_idx: int = 0
        self._neu_idx: int = 1
        self._con_idx: int = 2

    @property
    def hazir_mi(self) -> bool:
        return self._hazir

    def durum_ozeti(self) -> dict:
        bilgi = HAKEM_MODELLERI[self.model_profil]
        return {
            "aktif": self.aktif,
            "hazir": self._hazir,
            "model_profil": self.model_profil,
            "repo": bilgi["repo"],
            "cpu_threads": self.cpu_threads,
            "cache_dir": self.cache_dir,
            "oto_indir": self.oto_indir,
            "son_hata": self._son_hata,
        }

    def arka_planda_hazirla(self) -> None:
        """Sunucu acilisini bloklamadan modeli tek bir daemon thread icinde hazirlar."""
        if not self.aktif or self._hazir:
            return
        with self._yukleme_lock:
            if self._arka_plan_basladi or self._hazir:
                return
            self._arka_plan_basladi = True

        def _calistir() -> None:
            try:
                self.hazirla(senkron=True)
            except Exception as e:
                self._son_hata = str(e)
                print(f"[HAKEM HATA] Arka plan yukleme basarisiz: {e}", flush=True)

        t = threading.Thread(target=_calistir, name="anlam-hakemi-yukle", daemon=True)
        t.start()

    def _dosya_indir_atomik(self, url: str, hedef_yol: str) -> None:
        import requests

        os.makedirs(os.path.dirname(hedef_yol), exist_ok=True)
        gecici_yol = hedef_yol + ".tmp"
        try:
            with requests.get(
                url,
                stream=True,
                timeout=60,
                headers={"User-Agent": "YankiAnlamHakemi/1.0"},
            ) as yanit:
                yanit.raise_for_status()
                with open(gecici_yol, "wb") as f:
                    for parca in yanit.iter_content(chunk_size=1024 * 256):
                        if parca:
                            f.write(parca)
            os.replace(gecici_yol, hedef_yol)
        except Exception:
            try:
                if os.path.exists(gecici_yol):
                    os.remove(gecici_yol)
            except OSError:
                pass
            raise

    def _model_dosyalarini_sagla(self) -> tuple[str, str, str] | None:
        bilgi = HAKEM_MODELLERI[self.model_profil]
        repo = bilgi["repo"]
        onnx_uzak = bilgi["onnx_file"]

        hedef_dizin = os.path.join(self.cache_dir, self.model_profil)
        dosyalar = [
            ("config.json", "config.json"),
            ("tokenizer.json", "tokenizer.json"),
            (onnx_uzak, "model_int8.onnx"),
        ]

        yerel_yollar: list[str] = []
        for uzak_yol, yerel_ad in dosyalar:
            tam_yol = os.path.join(hedef_dizin, yerel_ad)
            yerel_yollar.append(tam_yol)
            if os.path.isfile(tam_yol) and os.path.getsize(tam_yol) > 0:
                continue
            if not self.oto_indir:
                self._son_hata = f"Model dosyasi eksik ve oto_indir kapali: {tam_yol}"
                return None
            url = f"https://huggingface.co/{repo}/resolve/main/{uzak_yol}"
            print(f"[HAKEM INDIR] {self.model_profil}/{yerel_ad} indiriliyor...", flush=True)
            self._dosya_indir_atomik(url, tam_yol)

        return yerel_yollar[0], yerel_yollar[1], yerel_yollar[2]

    @staticmethod
    def _etiket_indekslerini_coz(config_veri: dict) -> tuple[int, int, int]:
        id2label = config_veri.get("id2label") or {}
        ent_idx = None
        neu_idx = None
        con_idx = None

        for k, v in id2label.items():
            try:
                idx = int(k)
            except (TypeError, ValueError):
                continue
            ad = str(v or "").strip().lower()
            if "entail" in ad:
                ent_idx = idx
            elif "neutral" in ad:
                neu_idx = idx
            elif "contradict" in ad:
                con_idx = idx

        if ent_idx is None:
            ent_idx = 0
        if neu_idx is None:
            neu_idx = 1
        if con_idx is None:
            con_idx = 2
        return ent_idx, neu_idx, con_idx

    def hazirla(self, senkron: bool = True) -> bool:
        """ONNX INT8 oturumunu, tokenizer'i ve etiket eslemesini yukler."""
        if not self.aktif:
            return False
        if not senkron:
            self.arka_planda_hazirla()
            return self._hazir

        with self._yukleme_lock:
            if self._hazir:
                return True
            try:
                import numpy as np
                import onnxruntime as ort
                from tokenizers import Tokenizer
            except ImportError as e:
                self._son_hata = f"Eksik bagimlilik: {e}"
                return False

            try:
                yollar = self._model_dosyalarini_sagla()
                if yollar is None:
                    return False
                config_yol, tokenizer_yol, onnx_yol = yollar

                with open(config_yol, "r", encoding="utf-8") as f:
                    config_veri = json.load(f)
                self._ent_idx, self._neu_idx, self._con_idx = self._etiket_indekslerini_coz(
                    config_veri
                )

                tokenizer = Tokenizer.from_file(tokenizer_yol)
                tokenizer.enable_truncation(max_length=256)

                pad_id = config_veri.get("pad_token_id")
                pad_token = "<pad>"
                for aday in ("<pad>", "[PAD]"):
                    tid = tokenizer.token_to_id(aday)
                    if tid is not None:
                        pad_token = aday
                        if pad_id is None:
                            pad_id = tid
                        break
                if pad_id is None:
                    pad_id = 0
                tokenizer.enable_padding(pad_id=int(pad_id), pad_token=pad_token)

                opts = ort.SessionOptions()
                opts.intra_op_num_threads = self.cpu_threads
                opts.inter_op_num_threads = 1
                opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

                session = ort.InferenceSession(
                    onnx_yol,
                    sess_options=opts,
                    providers=["CPUExecutionProvider"],
                )

                self._np = np
                self._tokenizer = tokenizer
                self._session = session
                self._input_names = [inp.name for inp in session.get_inputs()]
                self._hazir = True
                self._son_hata = ""
                print(
                    f"[HAKEM HAZIR] profil={self.model_profil} threads={self.cpu_threads} "
                    f"girdiler={self._input_names}",
                    flush=True,
                )
                return True
            except Exception as e:
                self._son_hata = str(e)
                print(f"[HAKEM HATA] Yuklenemedi ({self.model_profil}): {e}", flush=True)
                return False

    def _katman0_degerlendir(
        self,
        ham: str,
        temiz_kelimeler: list[str],
        temiz_metin: str,
        t0: float,
    ) -> HakemKarari | None:
        soru_var = "?" in ham

        # 0a) Bos / gurultu
        if not temiz_kelimeler:
            return HakemKarari(
                karar="YOKSAY",
                guven=0.99,
                katman="katman0",
                sure_ms=(time.perf_counter() - t0) * 1000.0,
                neden="bos_veya_gurultu",
                skorlar={"YOKSAY": 0.99, "EKLE": 0.0, "KRITIK_GUNCELLE": 0.0},
            )

        # "değil mi", "sorun değil", "önemli değil", "fark etmez" istisnalarini maskele
        celiski_metin = f" {temiz_metin} "
        for istisna in _DEGIL_ISTISNALARI:
            celiski_metin = celiski_metin.replace(f" {istisna} ", " ")

        kritik_eslesme = _ifade_gecer_mi(celiski_metin, _KRITIK_IFADELER)

        # 0b) Saf kisa onay / backchannel (1-3 kelime, ? yok, celiski yok)
        if (
            1 <= len(temiz_kelimeler) <= 3
            and not soru_var
            and kritik_eslesme is None
            and _saf_onay_mi(temiz_metin)
        ):
            return HakemKarari(
                karar="YOKSAY",
                guven=0.96,
                katman="katman0",
                sure_ms=(time.perf_counter() - t0) * 1000.0,
                neden="kisa_onay_backchannel",
                skorlar={"YOKSAY": 0.96, "EKLE": 0.03, "KRITIK_GUNCELLE": 0.01},
            )

        # 0c) Acik duzeltme / iptal / celiski
        if kritik_eslesme is not None:
            return HakemKarari(
                karar="KRITIK_GUNCELLE",
                guven=0.95,
                katman="katman0",
                sure_ms=(time.perf_counter() - t0) * 1000.0,
                neden=f"acik_celiski:{kritik_eslesme}",
                skorlar={"YOKSAY": 0.01, "EKLE": 0.04, "KRITIK_GUNCELLE": 0.95},
            )

        # 0d) Acik ekleme (celiski yok)
        ekle_eslesme = _ifade_gecer_mi(f" {temiz_metin} ", _EKLE_IFADELER)
        if ekle_eslesme is not None:
            return HakemKarari(
                karar="EKLE",
                guven=0.92,
                katman="katman0",
                sure_ms=(time.perf_counter() - t0) * 1000.0,
                neden=f"acik_ekleme:{ekle_eslesme}",
                skorlar={"YOKSAY": 0.03, "EKLE": 0.92, "KRITIK_GUNCELLE": 0.05},
            )

        return None

    def degerlendir(
        self,
        onceki_istek: str,
        hazir_yanit: str,
        yeni_soz: str,
        katman0_atla: bool = False,
    ) -> HakemKarari:
        """Yeni sozun onceki istek/yanit baglaminda YOKSAY, EKLE veya KRITIK_GUNCELLE kararini verir."""
        t0 = time.perf_counter()
        ham = _GURULTU_DESEN.sub("", str(yeni_soz or "")).strip()
        kucuk = tr_kucult(ham)
        temiz_kelimeler = _KELIME_DESEN.findall(kucuk)
        temiz_metin = " ".join(temiz_kelimeler)

        if not katman0_atla:
            k0 = self._katman0_degerlendir(ham, temiz_kelimeler, temiz_metin, t0)
            if k0 is not None:
                return k0

        # Bos metin her kosulda YOKSAY
        if not temiz_kelimeler:
            return HakemKarari(
                karar="YOKSAY",
                guven=0.99,
                katman="yedek",
                sure_ms=(time.perf_counter() - t0) * 1000.0,
                neden="bos_metin",
                skorlar={"YOKSAY": 0.99, "EKLE": 0.0, "KRITIK_GUNCELLE": 0.0},
            )

        # Model hazir degilse veya hakem kapaliysa asla cokme -> guvenli yedek
        if not self.aktif or not self._hazir or self._session is None or self._tokenizer is None:
            return HakemKarari(
                karar="EKLE",
                guven=0.5,
                katman="yedek",
                sure_ms=(time.perf_counter() - t0) * 1000.0,
                neden="model_hazir_degil_yedek",
                skorlar={"YOKSAY": 0.0, "EKLE": 0.5, "KRITIK_GUNCELLE": 0.0},
            )

        try:
            np = self._np
            onceki = (onceki_istek or "").strip()[:160]
            yanit = (hazir_yanit or "").strip()[:200]
            yeni_kisa = ham[:200]

            p0 = f"{onceki}. {yanit}".strip(". ").strip() or yeni_kisa
            h0 = yeni_kisa

            ciftler = [
                (p0, h0),
                (yeni_kisa, _H_YOKSAY),
                (yeni_kisa, _H_EKLE),
                (yeni_kisa, _H_KRITIK),
            ]

            with self._cikarim_lock:
                kodlar = self._tokenizer.encode_batch(ciftler)
                feeds = {
                    "input_ids": np.asarray([e.ids for e in kodlar], dtype=np.int64),
                    "attention_mask": np.asarray(
                        [e.attention_mask for e in kodlar], dtype=np.int64
                    ),
                }
                if "token_type_ids" in self._input_names:
                    feeds["token_type_ids"] = np.asarray(
                        [e.type_ids for e in kodlar], dtype=np.int64
                    )

                logits = self._session.run(None, feeds)[0]

            # Sayisal kararli softmax
            kaydirilmis = logits - np.max(logits, axis=-1, keepdims=True)
            ustel = np.exp(kaydirilmis)
            olasiliklar = ustel / np.sum(ustel, axis=-1, keepdims=True)

            ent = self._ent_idx
            con = self._con_idx

            p_contra_direct = float(olasiliklar[0, con])
            z_yoksay = float(olasiliklar[1, ent] / (olasiliklar[1, ent] + olasiliklar[1, con] + 1e-9))
            z_ekle = float(olasiliklar[2, ent] / (olasiliklar[2, ent] + olasiliklar[2, con] + 1e-9))
            z_kritik = float(olasiliklar[3, ent] / (olasiliklar[3, ent] + olasiliklar[3, con] + 1e-9))

            soru_var = "?" in ham
            kelime_sayisi = len(temiz_kelimeler)

            skor_yoksay = z_yoksay
            if soru_var or kelime_sayisi > 5:
                skor_yoksay *= 0.25

            if soru_var:
                skor_ekle = min(1.0, z_ekle * 0.85)
                skor_kritik = min(1.0, max(z_kritik, 0.50 * z_kritik + 0.45 * p_contra_direct))
            else:
                skor_ekle = min(1.0, z_ekle * 0.76)
                skor_kritik = min(1.0, max(z_kritik, 0.45 * z_kritik + 0.85 * p_contra_direct))

            # Kisa acik onay ifadelerinde konu farki kaynakli sahte celiskiyi bastir
            if skor_yoksay >= 0.58 and z_kritik < 0.50 and not soru_var and kelime_sayisi <= 5:
                skor_kritik = z_kritik

            skorlar = {
                "YOKSAY": round(skor_yoksay, 4),
                "EKLE": round(skor_ekle, 4),
                "KRITIK_GUNCELLE": round(skor_kritik, 4),
            }

            sirali = sorted(
                (("YOKSAY", skor_yoksay), ("EKLE", skor_ekle), ("KRITIK_GUNCELLE", skor_kritik)),
                key=lambda x: x[1],
                reverse=True,
            )
            en_iyi_karar, en_iyi_skor = sirali[0]
            ikinci_skor = sirali[1][1]

            if abs(en_iyi_skor - ikinci_skor) <= 1e-4 and len(temiz_kelimeler) > 3:
                en_iyi_karar = "EKLE"
                en_iyi_skor = skor_ekle

            return HakemKarari(
                karar=en_iyi_karar,
                guven=round(float(en_iyi_skor), 4),
                katman="katman1_onnx",
                sure_ms=(time.perf_counter() - t0) * 1000.0,
                neden=(
                    f"onnx_{self.model_profil} "
                    f"(c0={p_contra_direct:.2f}, zy={z_yoksay:.2f}, ze={z_ekle:.2f}, zk={z_kritik:.2f})"
                ),
                skorlar=skorlar,
            )
        except Exception as e:
            self._son_hata = str(e)
            return HakemKarari(
                karar="EKLE",
                guven=0.5,
                katman="yedek",
                sure_ms=(time.perf_counter() - t0) * 1000.0,
                neden=f"onnx_hata_yedek:{str(e)[:80]}",
                skorlar={"YOKSAY": 0.0, "EKLE": 0.5, "KRITIK_GUNCELLE": 0.0},
            )
