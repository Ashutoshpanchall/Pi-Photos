# PiPhotos

PiPhotos is a local gallery for Android 11 and later, with optional photo and video backup to a computer you control. Browse your phone’s photos, videos, folders, albums, and favourites without a server. Add a PiPhotos storage node on your home network to back up selected folders and browse the files you’ve saved there.

**Status:** Pre-release. The Android gallery, pairing, resumable backups, and multi-user storage are implemented. A public Android APK and Windows installer are not available yet. End-to-end testing on a physical phone and Raspberry Pi is still pending. Keep a separate copy of important photos while trying PiPhotos.

## 1. Run the Android app

Open the project folder in Android Studio with JDK 21 and install the Android SDK platform requested by Gradle. Select an Android 11+ phone or emulator and click **Run**. On a physical phone, enable USB debugging first. Grant photo and video access when the app opens.

You can also install the debug build from the project folder with `./gradlew installDebug` on macOS or Linux, or `.\gradlew.bat installDebug` in Windows PowerShell.

## 2. Start a storage node (optional)

Use a computer with Python 3.10–3.14 and enough free space for your library. Connect it to the same home network as your phone. Run one of these commands from the project folder.

**Windows (PowerShell)**

```powershell
.\server\run.ps1
```

**Linux, Raspberry Pi, or macOS**

```sh
bash server/run.sh
```

The launcher installs dependencies in a Python virtual environment on first run and starts the node in the terminal. Keep the terminal open and the computer awake during backups. For a service that starts automatically, storage configuration, and firewall checks, see the [storage node setup guide](docs/SERVER_SETUP.md).

## 3. Pair your phone and check the first backup

1. In PiPhotos, open **Backup** and start storage node setup.
2. Choose the discovered node or scan the QR code shown by the server. If discovery fails, enter the server address and pairing code from the terminal.
3. Choose a small folder to back up. After the upload completes, open **Backup → Files on Storage Node** and check that your files are there.

For a pairing failure, confirm both devices are on the same network and that the host firewall allows TCP port `8443` on that network. Guest Wi-Fi can block connections between devices. See [pairing and diagnostics](docs/SERVER_SETUP.md#5-pairing-your-android-phone) for help.

## Windows desktop preview

This branch has the Windows setup wizard, desktop gallery, PC import, export, recovery tools, and the Android Liquid Glass UI. Use 64-bit Windows, Python 3.12, and the Microsoft Edge WebView2 Runtime. From the project folder in PowerShell:

```powershell
Set-Location .\server
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[desktop]"
.\.venv\Scripts\python.exe -m piphotos_desktop_entry app
```

Choose a storage folder in the first-run wizard, start the node, and follow the pairing steps above. For installer packaging and remaining device checks, see the [Windows implementation status](docs/windows-implementation-status.md).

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
