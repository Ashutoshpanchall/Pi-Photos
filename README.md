<div align="center">
  <img src="app/src/main/res/mipmap-xxxhdpi/ic_launcher_round.webp" width="76" height="76" alt="">
  <h1>PiPhotos</h1>
  <p><strong>An Android photo gallery that backs up to a computer you own.</strong></p>
  <p><a href="#quick-start">Get started</a> · <a href="docs/SERVER_SETUP.md">Server setup</a> · <a href="#windows-desktop-preview">Windows preview</a></p>
</div>

## See PiPhotos in action

<p align="center">
  <img src="docs/images/gallery-light.webp" alt="PiPhotos gallery in light mode" width="225">
  <img src="docs/images/gallery-dark.webp" alt="PiPhotos gallery in dark mode" width="225">
  <img src="docs/images/backup.webp" alt="PiPhotos Backup tab and storage node setup" width="225">
</p>

*Screenshots from an Android emulator using [sample photos from Unsplash](https://unsplash.com/license).*

## What you can do

- **Browse on your phone.** View photos and videos in a timeline, open folders and albums, and mark favourites. The gallery works offline on Android 11 and later.
- **Back up selected folders.** Pair with a storage node on your home network. PiPhotos checks whether the remaining backup fits before uploading. You can pause and resume transfers, and files already on the vault are skipped.
- **Retrieve your files.** Browse backed-up folders across your paired devices, swipe through photos, play videos, and download originals. The storage node keeps copies in ordinary folders.

## Quick start

### 1. Run the Android app

PiPhotos is a pre-release project. Build the app from source while a public APK is pending.

Open the project folder in Android Studio with JDK 21 and install the Android SDK platform requested by Gradle. Select an Android 11+ phone or emulator and click **Run**. On a physical phone, enable USB debugging first. Grant photo and video access when the app opens.

You can also install the debug build from the project folder with `./gradlew installDebug` on macOS or Linux, or `.\gradlew.bat installDebug` in Windows PowerShell.

### 2. Start a storage node (optional)

Use a computer with Python 3.10–3.14 and enough free space for your library. Connect it to the same home network as your phone. Run one of these commands from the project folder.

**Windows (PowerShell)**

```powershell
.\server\run.ps1
```

**Raspberry Pi**

On the Pi, install the prerequisites if needed:

```sh
sudo apt update && sudo apt install -y curl git python3 python3-venv
```

Then run the installer from the Pi's terminal:

```sh
curl -fsSL https://raw.githubusercontent.com/Ashutoshpanchall/Pi-Photos/main/install/install.sh -o piphotos-install.sh && sh piphotos-install.sh
```

Choose the system card or a mounted USB drive and set a storage limit. After the service starts, scan the terminal QR code from **Backup** in the app. See the [Raspberry Pi setup guide](docs/SERVER_SETUP.md#raspberry-pi) for storage and existing installations.

If you already run PiPhotos from source on the Pi, stop the foreground server and run `bash server/run.sh --enable-at-boot` from the project directory. Pass the same `--data-dir` if you used one before. The service opens your existing vault at boot, including its backups and pairings.

**Linux or macOS (run from source)**

```sh
bash server/run.sh
```

The launcher installs dependencies in a Python virtual environment on first run and starts the node in the terminal. Keep the terminal open and the computer awake during backups. For a service that starts automatically, storage configuration, and firewall checks, see the [storage node setup guide](docs/SERVER_SETUP.md).

### 3. Pair your phone and check the first backup

1. In PiPhotos, open **Backup** and start storage node setup.
2. Choose the discovered node or scan the QR code shown by the server. If discovery fails, enter the server address and pairing code from the terminal.
3. Choose a small folder to back up. After the upload completes, open **Backup → Files on Storage Node** and check that your files are there.

For a pairing failure, confirm both devices are on the same network and that the host firewall allows TCP port `8443` on that network. Guest Wi-Fi can block connections between devices. See [pairing and diagnostics](docs/SERVER_SETUP.md#5-pairing-your-android-phone) for help.

## Windows desktop preview

The [Windows desktop preview branch](https://github.com/Ashutoshpanchall/Pi-Photos/tree/feature/windows-desktop-platform#windows-desktop-preview) has a setup wizard, desktop gallery, PC import, export, and recovery tools. Installer packaging has been exercised locally. Interactive desktop checks and release publication are pending.

## Project status

| Area | Where it stands |
| --- | --- |
| Android app | Offline gallery with Liquid Glass, resumable backups, capacity checks, and a vault media viewer |
| Raspberry Pi storage node | Boot service, existing vault reuse, and owner and member storage |
| Windows desktop app | Available from source on the [preview branch](https://github.com/Ashutoshpanchall/Pi-Photos/tree/feature/windows-desktop-platform) |
| Public downloads | Android APK and Windows installer releases pending |
| Physical device testing | Phone-to-Raspberry-Pi end-to-end testing pending |

## Privacy and storage

Backups stay on your storage node. PiPhotos uses TLS for transfers and remembers the server’s certificate fingerprint after pairing. Files are stored in ordinary folders and are unencrypted on disk. Use the node on a trusted local network and keep an independent backup of your library.

## Documentation and support

- [Storage node setup and troubleshooting](docs/SERVER_SETUP.md)
- [Server commands and configuration](server/README.md)
- [Protocol reference](docs/PROTOCOL.md)
- [Device testing](docs/DEVICE_TEST.md) and [performance checks](docs/PERF.md)
- [Report a problem or request a feature](https://github.com/Ashutoshpanchall/Pi-Photos/issues). For setup problems, include your OS, Android version, and the error message. Keep pairing codes, tokens, and personal photos out of reports.

## License

The repository has no root license file. Ask the maintainer before reusing or redistributing the project.
