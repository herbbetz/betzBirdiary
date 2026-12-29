<!--keywords[Systemd,Services,Startup,NTP,Pythonpath,Install]-->

- Skripte sollen nicht vor der NTP-Sync laufen, da sie sonst mit dem Zeitstempel vor dem letzten Shutdown arbeiten. Deshalb prüfe `systemctl status systemd-timesyncd` nach dem folgenden System Setup:

```
# shell, once:
#   sudo systemctl enable systemd-time-wait-sync.service
#   sudo systemctl edit systemd-time-wait-sync.service   (add the next two lines)
[Service]
TimeoutStartSec=90

# in bird-startup.service and bird15m.service, replace After= and Wants=:
[Unit]
After=network-online.target time-sync.target
Wants=network-online.target time-sync.target
```
- Die `Pythonpath=/home/pi/station3`Variable muss in mehreren Startup Shell Scripts gesetzt werden. Sie wurde nicht in `bird-startup.service`, sondern in `startup1stage.sh` und `startLateNet.sh` exportiert. See [pythonpath.md](docs/pythonpath.md).
- Das `Install Script aus dem Archiv station3.tar.gz` muss all diese Bedingungen ebenfalls herstellen (Todo 12/2026).