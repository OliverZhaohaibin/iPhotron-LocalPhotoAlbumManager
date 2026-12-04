# 📸 iPhotron
> Ein von macOS *Fotos* inspirierter, ordnerbasierter Foto-Manager für Windows, macOS und Linux mit Live Photo, Karten und intelligenten Alben.

![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)
![Language](https://img.shields.io/badge/language-Python%203.12%2B-blue)
![Framework](https://img.shields.io/badge/framework-PySide6%20(Qt6)-orange)
![License](https://img.shields.io/badge/license-MIT-green)
[![GitHub Repo](https://img.shields.io/badge/github-iPhotron-181717?logo=github)](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager)

**Sprachen / Languages:**  
[![English](https://img.shields.io/badge/English-Click-blue?style=flat)](../../README.md) | [![中文简体](https://img.shields.io/badge/中文简体-点击-red?style=flat)](README_zh-CN.md) | [![Deutsch](https://img.shields.io/badge/Deutsch-Klick-yellow?style=flat)](README_de.md)

---

## ☕ Unterstützung

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-Entwicklung%20unterstützen-yellow?style=for-the-badge&logo=buy-me-a-coffee&logoColor=white)](https://buymeacoffee.com/oliverzhao)
[![PayPal](https://img.shields.io/badge/PayPal-Entwicklung%20unterstützen-blue?style=for-the-badge&logo=paypal&logoColor=white)](https://www.paypal.com/donate/?hosted_button_id=AJKMJMQA8YHPN)

## 📥 Download & Installation

<!-- project-release:start -->

[![Für Windows herunterladen](https://img.shields.io/badge/⬇️%20Download-Windows%20(.exe)-blue?style=for-the-badge&logo=windows)](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/v7.0.0/iPhotron-7.0.0-windows-x64-setup.exe)
[![Für Linux herunterladen (.deb)](https://img.shields.io/badge/⬇️%20Download-Linux%20(.deb)-orange?style=for-the-badge&logo=linux&logoColor=white)](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/v7.0.0/iphotron_7.0.0_amd64.deb)
[![Für Linux herunterladen (.AppImage)](https://img.shields.io/badge/⬇️%20Download-Linux%20(.AppImage)-brightgreen?style=for-the-badge&logo=linux&logoColor=white)](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/v7.0.0/iPhotron-7.0.0-x86_64.AppImage)
[![Für Linux herunterladen (.flatpak)](https://img.shields.io/badge/⬇️%20Download-Linux%20(.flatpak)-purple?style=for-the-badge&logo=flatpak&logoColor=white)](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/v7.0.0/com.github.OliverZhaohaibin.iPhotron-7.0.0-x86_64.flatpak)

[![Kartenerweiterung — Windows](https://img.shields.io/badge/Kartenerweiterung-Windows%20(zip)-blue?style=for-the-badge)](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/v5.0.0/extension.zip)
[![Kartenerweiterung — Linux](https://img.shields.io/badge/Kartenerweiterung-Linux%20(tar.xz)-orange?style=for-the-badge)](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/v5.0.0/extension.tar.xz)
[![People & Pets Modelle — Alle Plattformen](https://img.shields.io/badge/People%20%26%20Pets%20Modelle%20%E2%80%94%20Alle%20Plattformen-ZIP-green?style=for-the-badge)](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/People%26Pets-models-v2/iphotron-recognition-models-v2.zip)

Falls Download oder Installation in der App fehlschlagen, nutzen Sie diese manuellen Downloads.
Die **People-&-Pets-Modell-ZIP ist für Windows, macOS und Linux identisch**.
Öffnen Sie in den Einstellungen People & Pets Models und wählen Sie **Install from File…**.
Die Karten-Schaltflächen laden die Archive direkt herunter: **extension.zip für Windows** und **extension.tar.xz für Linux**.
Wählen Sie das passende Archiv unter Einstellungen → Map Extension → **Install from File…**.
Unter macOS wird die Kartenerweiterung mit der App geliefert und automatisch vorbereitet;
die Kartenarchive sind plattformspezifisch.
Siehe [Hilfe zur Karteninstallation](../misc/MAP_EXTENSION_INSTALLATION.md).


**💡 Schnellinstallation:** Klicken Sie auf die Schaltflächen oben, um das neueste Installationsprogramm direkt herunterzuladen.

**Neueste stabile Version:** v7.0.0. Die folgende Funktionsdokumentation
beschreibt den aktuellen Entwicklungszweig. Als Unreleased markierte Funktionen
sind möglicherweise nicht in den obigen v7.0.0-Installern enthalten.

- **Windows:** Führen Sie das `.exe`-Installationsprogramm direkt aus.
- **Linux:** Installationsbefehl:

```bash
sudo apt install ./iphotron_7.0.0_amd64.deb
```

- **Linux (AppImage):** Datei ausführbar machen und direkt starten:

```bash
chmod +x iPhotron-7.0.0-x86_64.AppImage
./iPhotron-7.0.0-x86_64.AppImage
```

- **Linux (Flatpak):** Bundle mit Flatpak installieren:

```bash
flatpak install --user ./com.github.OliverZhaohaibin.iPhotron-7.0.0-x86_64.flatpak
```

<!-- project-release:end -->

Veröffentlichte Flatpak-Bundles können die bisherige Anwendungsidentität
verwenden. Der aktuelle Flatpak-Builder verwendet
`io.github.oliverzhaohaibin.iPhotron`; Hinweise enthält der
[Flatpak-Migrationsleitfaden](../misc/BUILD_FLATPAK.md#migration-from-the-v668-legacy-id).

**Für Entwickler:**

```bash
pip install -e .
```

---

## 🚀 Schnellstart

```bash
iphoto-gui
```

Oder direkt ein bestimmtes Album öffnen:

```bash
iphoto-gui /fotos/LondonReise
```

---

## 🌟 Star-Verlauf

<a href="https://www.star-history.com/?repos=OliverZhaohaibin%2FiPhotron-LocalPhotoAlbumManager&type=date&legend=bottom-right">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager&type=date&theme=dark&legend=bottom-right&sealed_token=Lc1mEAZl71QksVWnIyQYzFqd7tdPL2k1R9gQrEO-qQNiQMfrYgwsdrFiWvaChH3Iuyimi_hZTg0bbigPlPFx8N09refu-FvmiY1Gg64fn7pD4mcLmFLZyw" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager&type=date&legend=bottom-right&sealed_token=Lc1mEAZl71QksVWnIyQYzFqd7tdPL2k1R9gQrEO-qQNiQMfrYgwsdrFiWvaChH3Iuyimi_hZTg0bbigPlPFx8N09refu-FvmiY1Gg64fn7pD4mcLmFLZyw" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager&type=date&legend=bottom-right&sealed_token=Lc1mEAZl71QksVWnIyQYzFqd7tdPL2k1R9gQrEO-qQNiQMfrYgwsdrFiWvaChH3Iuyimi_hZTg0bbigPlPFx8N09refu-FvmiY1Gg64fn7pD4mcLmFLZyw" />
 </picture>
</a>

## 🚀 Product Hunt
<p align="center">
  <a href="https://www.producthunt.com/products/iphotron/launches/iphotron?embed=true&amp;utm_source=badge-featured&amp;utm_medium=badge&amp;utm_campaign=badge-iphotron" target="_blank" rel="noopener noreferrer">
    <img alt="iPhotron - A macOS Photos–style photo manager for Windows | Product Hunt" width="250" height="54" src="https://api.producthunt.com/widgets/embed-image/v1/featured.svg?post_id=1067965&amp;theme=light&amp;t=1772225909629">
  </a>
</p>

<p align="center">
  <span style="color:#FF6154;"><strong>Bitte unterstütze uns mit einem Upvote</strong></span> •
  <span style="color:#FF6154;"><strong>Folgen</strong></span> •
  <span style="color:#FF6154;"><strong>Im Forum diskutieren</strong></span>
</p>

---

## 🌟 Überblick

**iPhotron** ist ein **ordnerbasierter Foto-Manager**, inspiriert von macOS *Fotos*.  
Es behält Ihre Ordner als Albumstruktur bei, kombiniert ordnerlokale Manifeste
mit einer bibliotheksweiten `.iPhoto/global_index.db` und trennt wiederaufbaubare
Cache-Fakten von dauerhaften Benutzerentscheidungen, während Bearbeitungen von
den Original-Mediendateien getrennt bleiben.

Wichtige Highlights:
- 🗂 Ordnerbasiertes Design — jeder Ordner *ist* ein Album, kein Import erforderlich.
- ⚙️ Ordnerlokale Manifeste speichern Album-Metadaten wie Cover, Favoriten und Reihenfolge.
- ⚡ **SQLite-gestützte globale Datenbank** für schnelle session-gestützte Abfragen auf massiven Bibliotheken.
- 🖼 Bedarfsgesteuertes Gallery-Scrolling mit dünn besetzten asynchronen Fenstern, Micro-Thumbnail-Fallback und speicherbewusstem Full-Thumbnail-Prefetching.
- 🧠 Intelligentes inkrementelles Scannen mit persistentem SQLite-Index.
- 🎥 Vollständige **Live Photo**-Paarungs- und Wiedergabeunterstützung.
- 🗺 Optionale Kartenansicht, die GPS-Metadaten über alle Fotos und Videos visualisiert und ohne Maps Extension sauber zurückfällt.
- 👥 Optionales People-Scanning mit Face Clusters, Namen, Covern, versteckten Personen und Mehrpersonen-Gruppen.
- 🐾 Optionales Pets-Scanning mit Katzen-/Hundeerkennung, Tier-Identitätsclustern, Namen, Covern, versteckten und angepinnten Tieren.
![Main interface](../picture/mainview.png)
![Preview interface](../picture/preview.png)
---

## 🗺 Maps Extension

Die Offline-OBF-Kartenlaufzeit von iPhotron wird als selbstenthaltene
**maps extension** unter `src/maps/tiles/extension/` bereitgestellt. Genau
dieses Verzeichnislayout wird von der lokalen Entwicklung, von Paket-Builds
und von plattformspezifischen Installationsartefakten verwendet.
Die App bleibt auch ohne diese Extension nutzbar; kartenspezifische Ansichten
und Panels verwenden die Runtime-Verfügbarkeitsgrenze, um sauberes
Fallback-Verhalten anzuzeigen.

Die Extension enthält derzeit:
- Offline-Kartendaten in `World_basemap_2.obf`
- OsmAnd-Ressourcen unter `misc/`, `poi/`, `rendering_styles/`, `routing/`
  und weiteren Laufzeit-Ressourcenverzeichnissen
- Offline-Suchdaten unter `search/geonames.sqlite3`
- plattformspezifische native Binärdateien unter `bin/`
  - Windows: `osmand_render_helper.exe`, `osmand_native_widget.dll`,
    `OsmAndCore_shared.dll`, `OsmAndCoreTools_shared.dll` und die benötigten Qt-DLLs
  - Linux: `osmand_render_helper`, `osmand_native_widget.so`,
    `libOsmAndCore_shared.so` und `libOsmAndCoreTools_shared.so`
  - macOS: `osmand_render_helper`, `osmand_native_widget.dylib` und kopierte
    nicht-systemeigene Mach-O-Abhängigkeiten

Hinweise zur Kartenlaufzeit:
- iPhotron kann den helper-basierten OBF-Renderer und das native OsmAnd-Widget verwenden, sobald die jeweilige Plattformlaufzeit vorhanden ist.
- Wenn neben diesem Repository ein `PySide6-OsmAnd-SDK/`-Checkout existiert, können Linux und macOS dessen Widget-Builds aus `tools/osmand_render_helper_native/dist-*` bevorzugen.
- Das native Linux-Widget verwendet den XCB- + Desktop-OpenGL-Pfad, wenn XCB bereits vom Benutzer, Launcher oder der Laufzeit ausgewählt wurde. iPhotron erzwingt keinen Wechsel einer Wayland-Sitzung zu XCB; nur bei bereits gesetztem `QT_QPA_PLATFORM=xcb` werden die Standardwerte `QT_OPENGL=desktop` und `QT_XCB_GL_INTEGRATION=xcb_glx` ergänzt.
- Unter macOS verwendet die Legacy-OpenGL-Karte `QOpenGLWindow + createWindowContainer()`, um Kompositionsprobleme von `QOpenGLWidget` in transparenten Hauptfenstern zu vermeiden. Medienvorschauen nutzen standardmäßig den Metal-fähigen QRhi-Pfad, außer `IPHOTO_RHI_BACKEND=opengl` ist gesetzt.

| Ohne Maps Extension | Mit Maps Extension |
| --- | --- |
| ![Ohne Maps Extension](../picture/without_extension.png) | ![Mit Maps Extension](../picture/maps_extension.png) |

Die Extension wird im Upstream-Teilprojekt
[PySide6-OsmAnd-SDK](https://github.com/OliverZhaohaibin/PySide6-OsmAnd-SDK)
gebaut. Dieses Repository enthält die vendorten OsmAnd-Quellen, Buildskripte
für Windows, Linux und macOS, die native Qt-Widget-Bridge und die Preview-App,
aus denen die hier verwendete Laufzeit erzeugt wird.

Den vollständigen Workflow "maps extension aus dem Side-Project in dieses
Repository übernehmen" findest du in [Development](../development.md). Hinweise
zu Nuitka, Runtime-Synchronisierung und Windows-Installer stehen in
[Executable Build](../misc/BUILD_EXE.md).

## ✨ Funktionen

### 🗺 Standortansicht
Zeigt Ihre Foto-Fußabdrücke auf einer interaktiven Karte und gruppiert nahe gelegene Fotos nach GPS-Metadaten.
![Location interface](../picture/map1.png)
![Location interface](../picture/map2.png)

### 🎞 Live Photo-Unterstützung
Paart nahtlos HEIC/JPG- und MOV-Dateien mithilfe von Apples `ContentIdentifier`.  
Ein "LIVE"-Badge erscheint auf Standbildern — klicken Sie, um das Bewegungsvideo inline abzuspielen.
![Live interface](../picture/live.png)

### 🧩 Intelligente Alben
Die Seitenleiste bietet eine automatisch generierte **Grundbibliothek**, die Fotos in Gruppen einteilt:
`Alle Fotos`, `Videos`, `Live Photos`, `Favoriten` und `Kürzlich gelöscht`.

### 👥🐾 People, Pets, Face Clusters & Gruppen
Die optionale People-Pipeline erkennt Gesichter, erstellt Face Clusters und
zeigt sie als People-Karten an. Personen können benannt, doppelte Cluster
zusammengeführt, versteckt oder wieder eingeblendet werden; ausgewählte Cover
bleiben über erneute Scans hinweg erhalten.

Die unabhängige Pets-Pipeline erkennt Katzen und Hunde mit YOLOX, erzeugt
DINOv2-Embeddings und zeigt Tier-Identitätskarten im selben Dashboard. Tiere
können benannt, zusammengeführt, ausgeblendet und angepinnt werden. Öffnen Sie
die Galerie eines Haustiers über seine Karte oder den Eintrag in der
Seitenleiste und wählen Sie **Als Cover festlegen** für ein Foto mit passender
Tiererkennung.
Deutliche People-/Gesichtskonflikte unterdrücken normalerweise eine doppelte
Tiererkennung. Die Laufzeit behält jedoch einen deutlich größeren
Tierkörper-Erkennungsrahmen bei, der ein kleineres menschliches Gesicht enthält,
damit ein von einer Person gehaltenes Tier nicht verworfen wird.

Personen- und Haustierkarten lassen sich per Ziehen neu anordnen. Wählen Sie
**Neue Gruppe** im Kontextmenü einer Karte, um Fotos anzuzeigen, auf denen die
ausgewählten Personen und Haustiere gemeinsam vorkommen. Gruppenkarten
unterstützen eigene Cover und lassen sich per Ziehen sortieren. Gruppen ohne
Anheftung können aufgelöst werden.

Das Face Scanning nutzt die optionalen `ai-demo`-Abhängigkeiten. Die zentrale
Fotoverwaltung bleibt auch ohne AI-Laufzeit nutzbar. People-Zustand bleibt
hinter der Library-Session-Grenze dauerhaft erhalten, damit Namen, Cover,
versteckte Personen, Gruppen und manuelle Gesichtsanmerkungen erneute Scans
überstehen. Das Pets-Scanning verwendet das optionale `pets-ai`-Extra. Bei
fehlenden Abhängigkeiten oder Modellen bleiben betroffene Fotos zur Erkennung
vorgemerkt und die übrige Anwendung bleibt nutzbar.
![People and groups interface](<../picture/People & Group.png>)

### ⚡ Gallery für große Bibliotheken
Die Gallery verwendet dünn besetzte asynchrone SQL-Fenster, statt beim Öffnen
einer Sammlung die gesamte Bibliothek zu materialisieren. Fotos und Videos
können bereits während des Scans erscheinen, sobald ihre Vorschaubilder bereit
sind. Die Scroll-Absicht steuert getrennte Warteschlangen für sichtbare,
nahe Guard- und spekulative Thumbnails. Schnelle Scroll-Bursts halten die
Eingabe reaktionsfähig und nutzen vorgewärmte Micro-Thumbnails, während
Full-Thumbnails außerhalb des GUI-Threads dekodiert werden. Speicher- und
Worker-Budgets passen sich Plattform und RAM an;
generation-basierte Stornierung verhindert Updates aus veralteten Viewports.

### 🖼 Immersive Detailansicht
Ein eleganter Foto-/Videobetrachter mit Filmstreifen-Navigator, schwebendem
Wiedergabebalken und plattformgewähltem GPU-Pfad: QRhi/Metal unter macOS,
OpenGL-backed QRhi unter Windows und Linux.

### 🎨 Nicht-destruktive Fotobearbeitung
Eine umfassende Bearbeitungssuite mit **Anpassen**- und **Zuschneiden**-Modi:

#### Anpassen-Modus
- **Lichtanpassungen:** Brillanz, Belichtung, Lichter, Schatten, Helligkeit, Kontrast, Schwarzpunkt
- **Farbanpassungen:** Sättigung, Lebendigkeit, Farbstich (Weißabgleichkorrektur)
- **Schwarzweiß:** Intensität, Neutraltöne, Ton, Körnung mit künstlerischen Film-Voreinstellungen
- **Farbkurven:** RGB- und kanalbasierter (R/G/B) Kurven-Editor mit ziehbaren Kontrollpunkten für präzise Tonanpassungen
- **Selektive Farbe:** Zielt auf sechs Farbbereiche (Rot/Gelb/Grün/Cyan/Blau/Magenta) mit unabhängigen Farbton-/Sättigungs-/Helligkeitskontrollen
- **Tonwerte:** 5-Punkt-Eingangs-Ausgangs-Tonzuordnung mit Histogramm-Hintergrund und kanalbasierter Steuerung
- **Master-Schieberegler:** Jeder Abschnitt verfügt über einen intelligenten Master-Schieberegler, der Werte auf mehrere Feinabstimmungssteuerungen verteilt
- **Live-Miniaturansichten:** Echtzeit-Vorschaustreifen, die den Effektbereich für jede Anpassung zeigen

![edit interface](../picture/editview.png)
![edit interface](../picture/professionaltools.png)

#### Zuschneiden-Modus
- **Perspektivkorrektur:** Vertikale und horizontale Trapezverzerrungsanpassungen
- **Ausrichten-Werkzeug:** ±45° Drehung mit Sub-Grad-Präzision
- **Spiegeln (Horizontal):** Horizontale Spiegelungsunterstützung
- **Interaktives Zuschneiderechteck:** Ziehbare Griffe, Kantenfang und Seitenverhältnisbeschränkungen
- **Schwarzrand-Prävention:** Automatische Validierung stellt sicher, dass nach Perspektivtransformationen keine schwarzen Kanten erscheinen
  
![crop interface](../picture/cropview.png)
Alle Bearbeitungen werden über die Edit-Session-Oberfläche in
`.ipo`-Sidecar-Dateien gespeichert und bewahren die Originalfotos unberührt.

### ℹ️ Schwebendes Info-Panel
Schalten Sie ein schwebendes Metadaten-Panel um, das EXIF,
Kamera-/Objektivinformationen, Belichtung, Blende, Brennweite, Abmessungen,
Dateigröße und Aufnahmezeit anzeigt. Für Assets mit Erkennungsdaten zeigen das
Panel und das Bild-Overlay Gesichts- und Tierannotationen; Erkennungen können
über den jeweils zuständigen Dienst entfernt oder einer anderen/neuen Identität
zugewiesen werden.

Auch Standortwerkzeuge sind integriert: Assets mit GPS-Daten können eine
eingebettete Karte anzeigen, und Assets ohne Standort können über den
"Assign a Location"-Suchfluss einen Ort auswählen und bestätigen. Die Auswahl
wird immer in der lokalen Bibliotheksdatenbank gespeichert. Wenn ExifTool
verfügbar ist, schreibt iPhotron die GPS-Daten zusätzlich best-effort in die
Originaldatei zurück und warnt, wenn dieser Schreibvorgang fehlschlägt. Wenn
die maps extension fehlt, bietet das Panel den Downloadpfad an, statt still zu
scheitern.

| Info-Panel mit Karte | Schwebendes Info-Panel in der Detailansicht |
| --- | --- |
| ![Info-Panel mit Karte](../picture/info.png) | ![Schwebendes Info-Panel in der Detailansicht](../picture/info2.png) |

### 💬 Umfangreiche Interaktionen
- Ziehen und Ablegen von Dateien direkt aus dem Explorer/Finder in Alben.
- Mehrfachauswahl und Kontextmenüs für Kopieren, In Ordner anzeigen, Verschieben, Löschen, Wiederherstellen.
- Sanfte Miniaturansichts-Übergänge und macOS-ähnliche Album-Navigation.

---

## 📚 Dokumentation

Detaillierte technische Dokumentation (auf Englisch):

[![Architecture](https://img.shields.io/badge/📐_Architecture-blue?style=for-the-badge)](../architecture.md)
[![Development](https://img.shields.io/badge/🧰_Development-green?style=for-the-badge)](../development.md)
[![Executable Build](https://img.shields.io/badge/🧱_Executable_Build-purple?style=for-the-badge)](../misc/BUILD_EXE.md)
[![Security](https://img.shields.io/badge/🔒_Security-red?style=for-the-badge)](../security.md)
[![Changelog](https://img.shields.io/badge/📋_Changelog-orange?style=for-the-badge)](../CHANGELOG.md)

| Dokument | Beschreibung |
|----------|-------------|
| [Architecture](../architecture.md) | Aktuelle vNext library-scoped modular monolith Architektur, Modulgrenzen, Legacy-Quarantäne, Datenfluss und wichtige Designentscheidungen |
| [Development](../development.md) | Entwicklungsumgebung, Abhängigkeiten, Debugging und der maps-extension-Workflow für Windows, Linux und macOS |
| [Pets Runtime](../misc/PETS_RECOGNITION_RUNTIME.md) | Aktueller Vertrag für Tiermodelle, Scan-Planung, Persistenz, Mutationssicherheit und People-&-Pets-Komposition |
| [Executable Build](../misc/BUILD_EXE.md) | Nuitka-Paketierung, AOT, QRhi-Shader-Assets, maps-extension-Synchronisierung und Plattformlaufzeit-Hinweise |
| [AppImage Build](../misc/BUILD_APPIMAGE.md) | Kanonischer Linux-Workflow vom Standalone-Bundle zum AppImage |
| [Flatpak Build](../misc/BUILD_FLATPAK.md) | Kanonischer x86_64-Standalone-Wrapper für ein Flatpak-Bundle |
| [Security](../security.md) | Berechtigungen, Verschlüsselung, Datenspeicherorte, Bedrohungsmodell |
| [Changelog](../CHANGELOG.md) | Alle Versionshinweise und Änderungen |

---

## 🧩 Externe Werkzeuge

| Werkzeug | Zweck |
|----------|-------|
| **ExifTool** | Liest EXIF-, GPS-, QuickTime- und Live-Photo-Metadaten und schreibt GPS-Daten bei expliziten Assign-Location-Aktionen. |
| **FFmpeg / FFprobe** | Erzeugt Video-Miniaturansichten und analysiert Videoinformationen. |
| **InsightFace / ONNXRuntime + `buffalo_s`-Modelle** | Optionales People Face Scanning mit einem beschreibbaren Cache, explizitem Override oder bereitgestellten/gebündelten Modellen. |
| **YOLOX + DINOv2 / ONNX Runtime** | Optionales Pets-Scanning mit Benutzer-Cache, explizitem Override oder bereitgestellten/gebündelten Modellen. YOLOX kann mit Integritätsprüfung heruntergeladen werden; das aktuelle DINOv2-Artefakt muss vorab bereitgestellt werden. |

> FFmpeg/FFprobe müssen im System-`PATH` verfügbar sein. Installieren Sie
> ExifTool zusätzlich, wenn zugewiesene GPS-Koordinaten in Originaldateien
> zurückgeschrieben werden sollen.
> Die AI-Erkennungslaufzeiten sind optional; für Source-Builds können sie mit
> `pip install -e ".[recognition]"` installiert werden. Offline-Pakete sollten
> `extension/models` mitliefern.

Python-Abhängigkeiten wie `Pillow` und `reverse-geocoder` werden über
`pyproject.toml` automatisch installiert.

---

## 📄 Lizenz

**MIT-Lizenz © 2025**  
Erstellt von **Haibin Zhao (OliverZhaohaibin)**  

> *iPhotron — Ein ordnerbasiertes, menschenlesbares und vollständig wiederaufbaubares Fotosystem.*  
> *Keine erzwungenen Importe. Kein proprietärer Lock-in. Nur Ihre Fotos, elegant organisiert.*
