<!--keywords[Archive_Install,Debian]-->
Seit einigen Versionen wird betzBirdiary nicht nur als *Dateiimage* `betzbird_yymmdd.img.xz` (mit OS), sondern auch als **Dateiarchiv** `stat3_yymmdd.tar.gz`  (ohne OS) veröffentlicht. Das Dateiarchiv hat zum Download ca. 80 MB, während ein fertiges Dateiimage etwa  2 GB umfasst. Das Archiv ist auch viel leichter erstellbar.

- Das Archiv ermöglicht eine nachträgliche Installation von betzBirdiary auf ein minimales Raspberry OS (Trixie), das bereits im eigenen WLAN hängt. Ältere lokalisierte Versionen werden leichter durch neuere aktualisiert. Das Dateiarchiv könnte ebenso in ein komplexeres Trixie OS auf Grundlage von Home_Assistant oder BirdNET eingepflanzt werden.
- Umbau von betzBirdiary in ein .deb Debianpaket wäre zu aufwändig (komplexes System mit vielen Policies).
- Um das Dateiarchiv in Aktion zu setzen, braucht es lediglich (i.a. nur beim ersten Mal) zusätzlich die Installation seiner Dependencies wie Pythonmodule oder Systemkonfigurationen (`systemd` Startup mit Boot). Im Verzeichnis `docs/sysConfig` gibt es dafür die beiden Skripte `install_deps.sh` und `setup_system.sh`. 

### Inline Shell Installation aus Github
- heutzutage wird Linux Software über bash oft auch aus Repositories installiert, etwa als User `pi` mit Kommandos wie `sudo bash -c "$(curl -fsSL https://raw.githubusercontent.com/herbbetz/betzBirdiary/main/station3/docs/sysConfig/setup_system.sh)"`. (Vergleiche CQDL 11-2026, S.48)
- Diese Möglichkeit wurde bis Ende 2026 für betzBirdiary nicht getestet. Das Archiv (= `Unit Files`) käme dafür in ein Github Release und würde durch folgende Codeerweiterung ganz am Anfang von `setup_system.sh` bezogen:
```bash
# Bootstrap: on an empty system fetch the release archive first (an existing station3 is kept)
export DEBIAN_FRONTEND=noninteractive
if [ ! -f "$TEMPLATE_DIR/install_deps.sh" ]; then
    ARCHIVE="/home/pi/stat3.tar.gz"
    curl -fL --retry 3 -o "$ARCHIVE" https://github.com/herbbetz/betzBirdiary/releases/latest/download/stat3.tar.gz || exit 1
    tar -xzf "$ARCHIVE" -C /home/pi && chown -R pi:pi "$PROJECT_DIR" || exit 1
fi
mkdir -p "$PROJECT_DIR/logs" "$PROJECT_DIR/ramdisk" # excluded from the archive
[ -e "$PROJECT_DIR/startup.sh" ] || ln -s startup1stage.sh "$PROJECT_DIR/startup.sh" # used by bird-startup.service
bash "$TEMPLATE_DIR/install_deps.sh" || exit 1
```