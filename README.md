<div align="center">

# 🧲 ClusterMap

**Diskini kümelerine kadar gör. Dosyalarını istediğin yere taşı.**

Windows NTFS için şeffaf bir disk haritası, sürükle-bırak dosya yerleştirici ve birleştirme (defrag) motoru.

![Python](https://img.shields.io/badge/Python-3.12%20%7C%203.13-3776AB?logo=python&logoColor=white)
![PySide6](https://img.shields.io/badge/Qt-PySide6-41CD52?logo=qt&logoColor=white)
![Windows](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D6?logo=windows&logoColor=white)
![Linux](https://img.shields.io/badge/Linux-simülasyon-FCC624?logo=linux&logoColor=black)
![License](https://img.shields.io/badge/lisans-MIT-green)

<img src="docs/img/main.png" alt="ClusterMap ana ekranı" width="100%">

</div>

---

## ✨ Neden ClusterMap?

Klasik birleştiriciler bir kara kutudur: "Başlat"a basarsın, saatlerce bekler ve ne olduğunu hiç görmezsin.
ClusterMap diskteki **her kümeyi** renkli bir ızgaraya yansıtır. Hangi dosyanın nerede durduğunu, ne kadar parçalandığını ve nereye taşındığını canlı olarak gösterir.

| Önce | Sonra (3 Fazlı Akıllı Optimizasyon) |
| :---: | :---: |
| <img src="docs/img/map_before.png" width="100%"> | <img src="docs/img/map_after.png" width="100%"> |
| Dağınık, 40 parçalı dosya | Klasörler halinde dizilmiş, boş alan tek blokta |

> Renkler üst klasörleri gösterir (TreeSize gibi): 🟦 Games · 🟩 Media · 🟪 Design · 🟥 Sistem & Kilitli …
> Harita satırları diskin dış halkasından (hızlı) iç halkasına (yavaş) doğru ilerler.

## 🚀 Özellikler

- 🗺️ **Küme haritası:** Boş alan, MFT/sistem bölgeleri, kilitli ve parçalı dosyalar ile klasör veya dosya türü grupları tek ekranda görünür. Yakınlaştırıp kaydırabilirsin.
- 🖱️ **Sürükle-bırak yerleştirme:** Tablodan bir dosyayı ya da efsaneden bütün bir klasörü haritada istediğin satıra bırakabilirsin.
  - **Yer Aç ve Yerleştir:** Hedefteki taşınabilir dosyalar kenara çekilir, kilitli olanlara dokunulmaz.
  - **En Yakın Boşluk:** Komşu dosyalar bozulmadan en yakın boş alana yerleştirilir.
- 🧠 **Üç optimizasyon modu:**
  - **3 Fazlı Akıllı:** Büyük klasörler dış halkaya, küçük dosyalar boyut sırasıyla iç bölgeye dizilir.
  - **Grup & Bölge:** Her üst klasöre kendi bölgesi verilir.
  - **Hızlı Parça Birleştirme:** Yalnızca parçalı dosyalar birleştirilir.
- 👁️ **Önizleme:** Algoritma önce kuru çalıştırılır ve sonucu haritada gösterilir. Diske tek bayt yazılmaz.
- ⚡ **Okuma hızı tahmini:** Bir şeyi sürüklerken bırakacağın konumun MB/s tahmini görünür. Gerçek, önbelleksiz okuma hızını da ölçebilirsin.
- 📡 **Canlı izleyici:** NTFS bitmap'i izlenir; başka bir program (örneğin Windows Defrag) diske yazarken değişiklikler haritada canlı görünür.
- 🧪 **Simülasyon diski (`SIM:`):** Yönetici izni gerekmez ve gerçek diske hiç dokunulmaz. Denemek için ideal.

## 🧠 3 Fazlı Akıllı Optimizasyon nasıl çalışır?

```mermaid
flowchart LR
    A[🔍 Tara] --> B[📐 Planla<br/>son yerleşimi<br/>önceden hesapla]
    B --> C[1️⃣ Küçük dosyaları<br/>dış halkadan tahliye et]
    C --> D[2️⃣ Büyük klasörleri<br/>64 MB dilimlerle<br/>dış halkaya diz]
    D --> E[3️⃣ Küçük dosyaları<br/>boyut sırasıyla<br/>iç bölgeye paketle]
    E --> F[🧹 Kalan boşlukları<br/>doldur]
```

Algoritma gereksiz taşımadan kaçınacak şekilde tasarlandı:

- **Yerinde olana dokunmaz.** Zaten sıralı duran bir dosya, araya birkaç küçük dosya girmiş olsa bile yerinde bırakılır. Optimizasyonu ikinci kez çalıştırmak hiçbir şey taşımaz.
- **Kısa yoldan kaydırır.** Birkaç küme kayması gereken büyük bir dosya diskin öbür ucuna park edilmez; önündeki boşluğa doğru parça parça kaydırılır.
- **Kilitli dosyaların etrafından dolanır.** 64 MB'tan büyük dosyalar, kilitli sistem dosyalarının arasına dilim dilim yerleştirilir.

| Ölçüm (32 GB simülasyon) | Önce | Sonra |
| --- | ---: | ---: |
| 3 Fazlı plan süresi (CPU) | 50 sn | **2,5 sn** |
| Birden fazla kez taşınan dosya | 7.655 | **3.664** |
| Grup & Bölge hataları | 437 | **0** |
| İkinci çalıştırmada taşınan veri | 4.212 dosya | **0** |

## 🛡️ Güvenlik

ClusterMap **diske asla ham sektör yazmaz**. Tüm sorgular ve taşımalar, Windows'un resmi NTFS birleştirme API'si üzerinden yapılır (`kernel32.dll` → `DeviceIoControl`):

`FSCTL_GET_NTFS_VOLUME_DATA` · `FSCTL_GET_VOLUME_BITMAP` · `FSCTL_GET_RETRIEVAL_POINTERS` · `FSCTL_MOVE_FILE`

Bu API ile her taşıma dosya sistemi tarafından atomik olarak yapılır. İşlem yarıda kesilse bile dosya bozulmaz.

- 🔒 **Varsayılan olarak salt okunur.** Gerçek sürücülerde tarama ve görüntüleme serbesttir. Optimize etme, yerleştirme, paketleme ve Çöp Kutusu'nu boşaltma ise üst çubuktaki **"Salt Okunur"** düğmesi kapatılana kadar engellenir.
- ✅ **Her yazmadan önce onay istenir.**
- 💾 **SSD uyarısı:** SSD'de dosya konumunun hıza etkisi yoktur. Taşıma yalnızca gereksiz yazma demektir, bu yüzden önce uyarılırsın.
- ⏹️ **`Esc` ile güvenli durdurma:** O anki taşıma tamamlanır, ardından iş durur.

### Desteklenen sürücüler

| Sürücü | Destek |
| --- | --- |
| NTFS HDD | ✅ Tam destek: tarama, görüntüleme, optimize etme, yerleştirme |
| NTFS SSD | 👁️ Tarama ve görüntüleme; taşımadan önce uyarı |
| NTFS, türü bilinmiyor | ⚠️ "Tür bilinmiyor" olarak gösterilir (USB köprüleri, RAID). Taşımadan önce uyarı verilir |
| FAT32 / exFAT / ReFS | ⛔ Listelenir ama devre dışıdır, yalnızca NTFS desteklenir |

## 📦 Kurulum

**Gereksinimler:** Windows 10/11 x64 (Linux'ta yalnızca simülasyon), Python 3.12 veya 3.13, [`uv`](https://docs.astral.sh/uv/) (önerilir) ya da `pip`.

```powershell
git clone https://github.com/Eyokurt/ClusterMap.git
cd ClusterMap
uv venv --python 3.12
uv pip install -e ".[dev]"
```

| Komut | Ne yapar |
| --- | --- |
| `.\run.bat` | Simülasyon modunda açar (yönetici izni gerekmez) |
| `.\run_as_admin.bat` | Gerçek NTFS sürücüleri için yönetici olarak açar |
| `uv run pytest -v` | Testleri çalıştırır |

### 🐧 Linux / macOS

Gerçek disk özellikleri Windows'un NTFS API'sine bağlıdır. Diğer sistemlerde uygulama yalnızca `SIM:` diskiyle çalışır; gerçek sürücüler listelenmez ve hiçbir aygıt açılmaz.

```bash
uv sync --extra dev
uv run python -m clustermap
uv run pytest
```

Testlerin bir kısmı `windows_only`, bir kısmı `linux_only` olarak işaretlidir (bkz. `tests/conftest.py`). Her grup diğer platformda atlanır.

## ⌨️ Kısayollar

| Tuş | İşlem |
| --- | --- |
| `F5` | Seçili sürücüyü tara |
| `Esc` | Çalışan işi güvenle durdur |
| `Ctrl+F` | Dosya filtresine atla |
| Fare tekerleği / sağ tıkla sürükle | Haritayı yakınlaştır / kaydır |

## 🤝 Katkıda bulunanlar

- [@Eyokurt](https://github.com/Eyokurt)
- [@mertemr](https://github.com/mertemr): salt okunur mod, yazma güvenliği, Linux simülasyonu

## 📄 Lisans

MIT. Ayrıntılar için [LICENSE](LICENSE) dosyasına bak.
