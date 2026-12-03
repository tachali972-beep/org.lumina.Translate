Name:           lumina-translate
Version:        2.0.2
Release:        1%{?dist}
Summary:        Fast desktop translator, OCR image studio, and dictionary

License:        GPL-3.0-or-later
URL:            https://github.com/tachali972-beep/org.lumina.Translate
Source0:        %{url}/archive/refs/tags/%{version}.tar.gz

BuildArch:      noarch

BuildRequires:  desktop-file-utils
BuildRequires:  libappstream-glib
BuildRequires:  python3-devel

Requires:       python3
Requires:       python3-pyqt6
Requires:       python3-requests
Requires:       python3-urllib3
Requires:       python3-pillow
Requires:       python3-pytesseract
Requires:       python3-evdev
Requires:       python3-gtts
Requires:       python3-beautifulsoup4
Requires:       wl-clipboard
Requires:       tesseract
Requires:       tesseract-langpack-eng
Requires:       tesseract-langpack-ara

Recommends:     python3-pymupdf
Recommends:     python3-openpyxl
Recommends:     ffmpeg-free

%description
Lumina Translate is a fast, modern Linux desktop translator, OCR image
translator, batch document translator, and dictionary built with PyQt6
and optimized for Fedora Wayland (GNOME).

%prep
%autosetup -n org.lumina.Translate-%{version}

%build
# Pure Python application — no compilation step needed

%install
install -Dm755 main.py %{buildroot}%{_datadir}/%{name}/main.py
install -Dm644 logo.png %{buildroot}%{_datadir}/%{name}/logo.png
install -Dm644 logo.png %{buildroot}%{_datadir}/icons/hicolor/512x512/apps/io.github.aliakareem.LuminaTranslate.png
install -Dm644 io.github.aliakareem.LuminaTranslate.desktop %{buildroot}%{_datadir}/applications/io.github.aliakareem.LuminaTranslate.desktop
install -Dm644 io.github.aliakareem.LuminaTranslate.metainfo.xml %{buildroot}%{_metainfodir}/io.github.aliakareem.LuminaTranslate.metainfo.xml

mkdir -p %{buildroot}%{_bindir}
cat > %{buildroot}%{_bindir}/luminatranslate << 'EOF'
#!/bin/sh
exec /usr/bin/python3 /usr/share/lumina-translate/main.py "$@"
EOF
chmod 0755 %{buildroot}%{_bindir}/luminatranslate

%check
desktop-file-validate %{buildroot}%{_datadir}/applications/io.github.aliakareem.LuminaTranslate.desktop
appstream-util validate-relax --nonet %{buildroot}%{_metainfodir}/io.github.aliakareem.LuminaTranslate.metainfo.xml

%files
%license LICENSE
%doc README.md
%{_bindir}/luminatranslate
%{_datadir}/%{name}/
%{_datadir}/applications/io.github.aliakareem.LuminaTranslate.desktop
%{_datadir}/icons/hicolor/512x512/apps/io.github.aliakareem.LuminaTranslate.png
%{_metainfodir}/io.github.aliakareem.LuminaTranslate.metainfo.xml

%changelog
* Thu Dec 03 2026 Ali Ammar <tach.ali972@gmail.com> - 2.0.0-1
- Initial Fedora COPR release v2.0.0
- Global Ctrl+C+C on Fedora Wayland (evdev + udev uaccess + GNOME shortcut IPC)
- Image translation (OCR) with Tesseract/RapidOCR and Wayland Portal screenshot
- Multi-endpoint translation failover and new 512x512 icon
