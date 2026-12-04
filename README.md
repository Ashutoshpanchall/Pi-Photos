<div align="center">

# PiPhotos

**A private, fast photo gallery for Android, with optional backup to a storage node you own.**

No cloud account. No subscription. Your photos stay on your phone, and, if you choose, on a Raspberry Pi, PC or Mac in your own home.

[![Android CI](https://github.com/Ashutoshpanchall/Pi-Photos/actions/workflows/android-ci.yml/badge.svg)](https://github.com/Ashutoshpanchall/Pi-Photos/actions/workflows/android-ci.yml)
![Android](https://img.shields.io/badge/Android-11%2B%20(API%2030)-3DDC84?logo=android&logoColor=white)
![Kotlin](https://img.shields.io/badge/Kotlin-app-7F52FF?logo=kotlin&logoColor=white)
![Python](https://img.shields.io/badge/Python-server-3776AB?logo=python&logoColor=white)
![Status](https://img.shields.io/badge/status-pre--release-orange)

</div>

---

## Table of contents

- [Overview](#overview)
- [Status](#status)
- [Features](#features)
- [How it works](#how-it-works)
- [Getting started](#getting-started)
  - [Windows development setup](#windows-development-setup)
  - [Build and install the Android app](#build-and-install-the-android-app)
  - [Run the storage node](#run-the-storage-node)
  - [Pair your phone](#pair-your-phone)
- [Configuration](#configuration)
- [Security and privacy](#security-and-privacy)
- [Multiple users](#multiple-users)
- [Server API](#server-api)
- [Project structure](#project-structure)
- [Development](#development)
- [Troubleshooting](#troubleshooting)
- [Roadmap](#roadmap)
- [Known limitations](#known-limitations)
- [Contributing](#contributing)
- [License](#license)

---

## Overview

PiPhotos has two parts:

1. **The Android app.** A fast, local-first photo and video gallery built on Android's own media library. Nothing is copied or uploaded unless you set up backup.
2. **The storage node (optional).** A small Python server that runs on a Raspberry Pi Zero 2 W, a PC, a Mac or any Linux machine on your home network. The app backs up to it over your Wi-Fi. Files are stored as ordinary files in ordinary folders, so you can browse and copy them without any special tool.

The goal is the everyday experience of a modern gallery app, with the storage under your control.

## Status

PiPhotos is **pre-release software**, built and maintained by one developer.

| Area | State |
|---|---|
| Gallery: timeline, viewer, video, albums, favourites, Bin | Implemented |
| Background-aware Liquid Glass effects in the Android gallery and viewer | Implemented with API-appropriate rendering and contrast-preserving fallbacks |
| Backup to your own node: discovery, pairing, resumable uploads | Implemented and covered by automated tests |
| Multi-user node, quotas, invites, and role-based access | Implemented and covered by automated tests |
| Windows desktop server app: setup, local gallery, import/export, recovery, tray and autostart | Implemented and locally verified |
| Windows installer packaging | Implemented and locally built; release distribution is pending |
| Linux, macOS, and Raspberry Pi server setup | Available; see [`docs/SERVER_SETUP.md`](docs/SERVER_SETUP.md) |
| End-to-end checks on a real phone and Raspberry Pi | **Pending** (see [`docs/DEVICE_TEST.md`](docs/DEVICE_TEST.md)) |
| Measured performance results | **Pending** (see [`docs/PERF.md`](docs/PERF.md)) |
| Encryption at rest and hardware-backed phone token storage | Not implemented |

PiPhotos is pre-release software. Keep another backup of important photos while testing it.

## Features

### Gallery (Android)

- Date-grouped timeline grid built for smooth scrolling on high-refresh-rate screens.
- Full-screen viewer with pinch-to-zoom, swipe between items and a filmstrip scrubber.
- Video playback with Media3.
- Albums, folders view and favourites.
- Bin using Android's system trash, with system consent dialogs for delete and restore.
- Thumbnails come from Android's own thumbnail cache, with a bounded in-memory cache and a prioritised loader.

### Backup to your own storage node

- **Discovery that explains itself.** mDNS discovery, then a fallback probe of your local subnet, then manual address entry or a QR code. When nothing is found, the app shows a checklist and does not spin forever.
- **Live pairing check.** Six visible steps (resolve, connect, protocol handshake, certificate, pairing code, storage check). A node is saved only if all of them pass.
- **Resumable uploads.** Files are streamed (never loaded fully into memory), identified by SHA-256 so duplicates are skipped, and resumed from the last byte after an interruption.
- **Honest status.** A connection indicator, progress ring, speed and time remaining, a queue with per-file state and retry, and an activity log. Errors are typed (unreachable, certificate changed, quota full, disk full, account disabled) and each shows a clear action.
- **Backup conditions.** Wi-Fi only, charging only, include videos, and a choice of which folders to back up.
- **Foreground service** for long backups, with a notification.
- **Browse what is on the node.** Per-device folder counts and sizes, and a file list you can download from.
- **Liquid Glass interface.** Background-aware, lightweight glass treatments for navigation and viewer controls, with contrast-preserving fallbacks by Android version.

### Storage node

- Runs on a Raspberry Pi Zero 2 W (512 MB RAM) or any Linux, Windows or macOS machine.
- Advertises itself on the network and prints a pairing code and QR code at startup.
- Plain-folder storage: `users/<user>/devices/<device>/<folder>/<original file name>`. Duplicate photos are hard-linked, so a file appears in every folder it belongs to without using extra space.
- Per-user quotas with warnings at 80% and 90%, a hard stop at 100%, and a reserved share of the disk that is never used.
- SQLite in WAL mode; hashing and file work run off the event loop.
- One-command setup, automated background service (systemd, launchd, Scheduled Tasks), and firewall configuration.
- Windows desktop control center with a first-run setup wizard, local WebView2 photo gallery, storage inspection, import/export and recovery tools.

## How it works

```mermaid
flowchart LR
    subgraph Phone["Android phone"]
        A["PiPhotos app<br/>gallery + backup engine"]
    end
    subgraph Node["Storage node: Raspberry Pi / PC / Mac / Linux"]
        S["PiPhotos server<br/>FastAPI over TLS"]
        D[("SQLite<br/>users, devices, files")]
        F["Plain files on disk<br/>users / devices / folders"]
    end
    A -- "1. mDNS discovery / QR / manual address" --> S
    A -- "2. pair with code, pin TLS fingerprint" --> S
    A -- "3. check hashes, then stream uploads (resumable)" --> S
    S --> D
    S --> F
```

1. **Discover.** The server advertises `_piphotos._tcp` with its name and certificate fingerprint. The app finds it, or you scan the QR code, or you type the address.
2. **Pair.** You enter a short code shown on the node. The app pins the node's TLS certificate fingerprint (trust on first use) and receives a per-device token.
3. **Back up.** The app hashes new photos, asks the node in one request which it already has, and streams the rest. If the connection drops, the next attempt resumes from the node's saved offset.

The full wire format is in [`docs/PROTOCOL.md`](docs/PROTOCOL.md).

### Technology

| Layer | Technology |
|---|---|
| App | Kotlin, XML layouts with ViewBinding, Material 3, Coroutines and Flow |
| Media | MediaStore, Coil, Media3 |
| Local data | Room, WorkManager |
| Networking | OkHttp (streaming uploads, certificate pinning), NsdManager for mDNS |
| Server | Python 3, FastAPI, Uvicorn, python-zeroconf, `cryptography`, SQLite |
| Targets | Android 11+ (minSdk 30, targetSdk 36); server on Linux, Windows, macOS, Raspberry Pi |

## Getting started

### Windows development setup

Requirements:

- Windows 10 or 11, 64-bit.
- Python 3.12 recommended for the server (Python 3.10–3.14 is supported).
- Microsoft Edge WebView2 Runtime for the desktop window.
- Android Studio and JDK 21 if you also want to build the phone app.

Open this project folder in PowerShell. To run the Windows desktop server app from source:

```powershell
Set-Location .\server
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[desktop]"
python -m piphotos_desktop_entry app
```

The first launch opens the setup wizard. It creates the server configuration, certificate, and database in the Windows application data folder; select a photo storage folder in the wizard. The desktop app includes the local control center and gallery. Keep the computer awake and on the same network as the phone during backup.

To run the headless storage server instead:

```powershell
Set-Location .\server
.\run.ps1
```

See [`docs/SERVER_SETUP.md`](docs/SERVER_SETUP.md) for server setup, pairing, background service, and troubleshooting details.

### Build and install the Android app

Requirements: Android Studio (recent stable release) with JDK 21, and an Android 11+ phone or emulator. Open this project folder in Android Studio, wait for Gradle sync, then select **Run**. From PowerShell, you can also run:

```powershell
.\gradlew.bat installDebug
```

Grant the requested photo and video access when prompted. The gallery works without a storage node.

### Run the storage node

For Linux, macOS, Windows, Raspberry Pi installation, service setup, and self-checks, see [`docs/SERVER_SETUP.md`](docs/SERVER_SETUP.md). Linux and macOS source runs use `server/run.sh`; Windows uses `server/run.ps1`.

When the server starts, it displays its network address, TLS certificate fingerprint, a short-lived pairing code, and a QR code.

### Pair your phone

1. Make sure the phone and the node are on the **same Wi-Fi network**. Guest networks often block device-to-device traffic.
2. In the app, open **Backup**, then **Set up**.
3. Pick your node from the list, scan the QR code, or choose **Enter address** and type the address shown by the server.
4. Enter the 6-digit pairing code.
5. Watch the six checks complete. Choose which folders to back up and start.

Your first user is the **owner**. Other people join with an invite (see [Multiple users](#multiple-users)).

## Configuration

The server reads `server/config.json` or system environment variables (environment variables take precedence).

| Setting | Environment variable | Default |
|---|---|---|
| Server name | `PIPHOTOS_NAME` | `Home Vault` |
| Port | `PIPHOTOS_PORT` | `8443` |
| Storage folder | `PIPHOTOS_STORAGE` | `<data-dir>/storage` |
| Database file | `PIPHOTOS_DB` | `<data-dir>/piphotos.db` |
| Certificate folder | `PIPHOTOS_CERTS` | `<data-dir>/certs` |
| Default user quota | `PIPHOTOS_DEFAULT_QUOTA` | 100 GB |
| Reserved disk share | `PIPHOTOS_DISK_RESERVE_FRACTION` | `0.10` |

Storage layout on the node:

```
<storage>/
  users/<user>/devices/<device>/<folder>/<original file name>
  parts/            partial uploads, removed when complete
  _removed/         archived folders of deleted users
```

## Security and privacy

What PiPhotos does:

- **Nothing leaves your phone unless you set up backup.** There is no account, no analytics and no cloud service.
- **Encrypted in transit.** The node uses a self-signed TLS certificate. The app pins its SHA-256 fingerprint when you pair, so a different machine cannot pretend to be your node later. Normal hostname checks are skipped on purpose, because home networks use changing IP addresses.
- **Pairing is protected.** A short-lived code, a limit on wrong guesses, a global lockout after repeated failures, and single-use invites for other users.
- **Per-device tokens**, stored hashed on the node, which the owner can revoke.
- **Isolated users.** Each user's files are in their own folder; every request is scoped to the signed-in user, and path tricks are rejected.
- **Local network only.** The node is meant for your LAN. Do not expose it directly to the internet.

What it does **not** do:

- **Files are stored unencrypted on the node.** The node can read them (for duplicate detection, listing and downloads), and so can anyone who gets physical access to its disk or SD card. If that matters, use full-disk encryption on the node. Encryption at rest is not implemented.
- The pairing token on the phone is currently kept in the app's private storage without extra encryption.

Please report security problems privately to the maintainer instead of opening a public issue.

## Multiple users

One node can serve several people, each with an isolated space and a quota.

- The first device you pair becomes the **owner**.
- The owner creates a member, sets a quota and shares a single-use **invite** (a short code and QR, valid for 24 hours).
- Members see only their own usage, folders and files, with warnings at 80% and 90% and a clear message when storage is full. Uploads pause and resume by themselves once space is available.
- The owner can change quotas, disable users, revoke devices and remove users (their files are archived by default or deleted if the owner chooses).
- There is always at least one active owner.

Administration details are in [`server/README.md`](server/README.md).

## Server API

A REST API over TLS. The main endpoints:

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/info` | Server name, version and protocol (no login) |
| `POST /api/v1/pair` | Exchange a pairing code or invite for a device token |
| `GET /api/v1/status` | Disk and quota status |
| `POST /api/v1/upload/check` | Ask which hashes the node already has |
| `HEAD` and `PUT /api/v1/upload/{sha256}` | Resumable upload |
| `GET /api/v1/files`, `/api/v1/files/{id}/content` | Browse and download your own files |
| `GET /api/v1/me` | Your profile, role and quota |
| `/api/v1/admin/*` | Owner-only user, device and pairing administration |

See [`docs/PROTOCOL.md`](docs/PROTOCOL.md) for request and response formats and the error codes.

## Project structure

```
Pi-Photos/
├── app/                    Android app (Kotlin)
│   └── src/main/java/com/example/piphotos/
│       ├── media/          timeline, thumbnails, MediaStore scanning
│       ├── sync/           discovery, pairing, upload engine, quota state
│       ├── net/            HTTP client, TLS pinning, API models
│       ├── db/             Room entities and DAOs
│       └── perf/           debug-only performance tracking
├── server/                 Storage node (Python)
│   ├── src/piphotos_server/
│   │   ├── cli.py          piphotos-server CLI command runner
│   │   ├── main.py         FastAPI endpoints
│   │   ├── paths.py        OS-specific data directories
│   │   ├── service.py      systemd, launchd, scheduled-task manager
│   │   ├── doctor.py       diagnostic self-checks
│   │   ├── storage.py      file layout and path safety
│   │   ├── database.py     SQLite layer
│   │   ├── auth.py         pairing, tokens, rate limits
│   │   └── discovery.py    mDNS advertising
│   ├── tests/              server tests (161 tests)
│   └── bench/              upload benchmark scripts
├── install/                One-command installers
│   ├── install.sh          POSIX shell installer (Linux, macOS, Pi)
│   └── install.ps1         PowerShell installer (Windows)
├── docs/
│   ├── SERVER_SETUP.md     one-command setup, system services, troubleshooting
│   ├── PROTOCOL.md         wire protocol
│   ├── DEVICE_TEST.md      manual phone-and-node test checklist
│   └── PERF.md             performance targets and measurements
├── scripts/perf/           measurement scripts (adb)
├── .github/workflows/      CI matrix, binary releases, Android CI
└── AGENTS.md               engineering rules for contributors and AI agents
```

## Development

```bash
# Android checks (PowerShell: use .\gradlew.bat)
./gradlew testDebugUnitTest
./gradlew assembleRelease verifyReleaseNoLeaks
```

```powershell
Set-Location .\server
.\.venv\Scripts\Activate.ps1
python -m pytest tests -q
```

The Android and server test suites cover gallery, backup, storage, Windows setup, desktop gallery, recovery, and packaging behavior. CI runs Android unit tests, release leak checks, and server tests. Interactive Android and Windows UI behavior still needs manual device evaluation.

Conventions:

- Tests first for new logic and bug fixes; every change says how it was verified.
- No disk or network work on the main thread.
- No hard-coded demo data in release builds.
- Work happens on feature branches; `main` stays releasable.

The full rules are in [`AGENTS.md`](AGENTS.md).

Before trusting a build, run the manual checklist in [`docs/DEVICE_TEST.md`](docs/DEVICE_TEST.md) on a real phone against a real node. Performance targets and how to measure them are in [`docs/PERF.md`](docs/PERF.md).

## Troubleshooting

| Problem | What to check |
|---|---|
| The app finds no node | Phone and node on the same Wi-Fi? Router "client/AP isolation" or a guest network? Is the server running? Is a firewall blocking port `8443` or mDNS (UDP `5353`)? Use **Enter address** as a fallback. |
| "Connection refused" | The server is not running, or the port is wrong. |
| "Timed out" | Different network, or a firewall is dropping the connection. |
| "Certificate changed" | The node's certificate was regenerated or you reached a different machine. Check the address; re-pair only if you trust the change. |
| "Invalid code" or "locked" | The code expired (10 minutes) or there were too many wrong tries. Restart the server, or ask the owner to open pairing again. |
| Backup paused: storage full | Your quota is used up. Ask the owner to raise it. If the node's disk is full, the owner must free space. |
| A phone cannot reach a Windows or Mac node after sleep | Laptops stop being reachable while asleep. Keep the machine awake while backing up. |

## Roadmap

- [x] Gallery: timeline, viewer, video, albums, favourites, Bin
- [x] Backup engine: discovery, pairing, resumable uploads, honest status and errors
- [x] Multi-user storage node with quotas and invites
- [x] Windows desktop server app, first-run setup, local gallery, import/export, and recovery
- [x] Windows installer build and self-checks (public release artifacts pending)
- [x] One-command server setup for Windows, macOS, Linux and Raspberry Pi ([`docs/SERVER_SETUP.md`](docs/SERVER_SETUP.md))
- [ ] Verify everything end to end on a real phone and a real Raspberry Pi Zero 2 W
- [ ] Measure performance against the targets in `docs/PERF.md`
- [ ] Complete manual Windows desktop UI and Android device evaluation
- [ ] Optional encryption at rest
- [ ] Hardware-backed storage of the pairing token on the phone
- [ ] Signed release builds

## Known limitations

- Real-phone-to-Raspberry-Pi end-to-end validation is pending.
- Files on the node are not encrypted at rest.
- Deduplication is per user: the same photo from two users is stored twice.
- The node is meant for a trusted home network only.
- Restoring the whole library to a new phone is not built; you can browse and download individual files.
- Windows installer artifacts have been built locally but are not yet distributed as a public release.

## Contributing

This project is in active development, so the structure may change quickly. Issues and suggestions are welcome.

1. Open an issue to discuss larger changes first.
2. Branch from the latest feature branch (never commit directly to `main`).
3. Add or update tests, and run the commands in [Development](#development).
4. Open a pull request that says what changed and how you verified it.

## License

The root project license is not finalized: the server package metadata currently declares MIT, but the repository has no root `LICENSE` file and this README previously stated that no license had been selected. Treat the project as all rights reserved until the maintainer resolves that mismatch and publishes clear license terms. Please open an issue before reusing or redistributing the code.

---

<div align="center">
Built by <a href="https://github.com/Ashutoshpanchall">@Ashutoshpanchall</a>
</div>
