# Telegram Download Manager

**Version 1.0.0** (2026-12-23) · by Ardi Mazaheri · [MIT License](LICENSE)

A download manager that you control from Telegram. Send or forward links to your own bot,
and the files download on your PC with 4–8 connections per file.

![How Telegram Download Manager works: send links, they are queued on your PC, each file downloads over 8 connections, progress shows in the chat, and you are notified when the queue is empty](docs/how-it-works.svg)

## Features

- Several connections per file: a connection that finishes early takes over half of the largest part still left
- Persistent queue: links are numbered, saved on disk and continue after a restart
- Status for every link (queued, downloading, paused, done, cancelled, failed with reason)
- `/queue` table in the chat, `/report` full HTML report, notification when the queue is empty
- Restart or delete paused, failed or cancelled links; cancel keeps the partial file
- Optional autostart with Windows

## Setup

```
py -m pip install -r requirements.txt
py telegram_download_manager.py
```

The first run asks for a bot token from [@BotFather](https://t.me/BotFather) and a download folder,
then shows a one-time link that links the bot to your Telegram account.

## Commands

| Telegram | What it does |
|---|---|
| `/queue` | Table of all links and their status |
| `/report` | Full report as an HTML file |
| `/manage` | Select links to restart or delete |
| `/cancel 12` | Cancel by number (keeps the incomplete file) |
| `/restart 12` | Restart by number |
| `/delete 12` | Delete by number, with the incomplete file |
| `/clear` | Remove completed links from the list |
| `/threads` | Connections per file |
| `/folder` | Download folder |

| Command line | What it does |
|---|---|
| `py telegram_download_manager.py --autostart on` / `off` | Open with Windows, or stop doing so |
| `py telegram_download_manager.py --stop` | Stop the running program |
| `py telegram_download_manager.py URL -n 8 -o folder` | Download one link without Telegram |

## Files that stay local

`telegram_download_manager_config.json` holds the bot token and is excluded by `.gitignore`. Never commit it.
The queue (`telegram_download_manager_queue.db`) and unfinished downloads (`*.part`) are excluded too.

## Changelog

### 1.0.0 (2026-12-23)

First public version.

## Author and license

Made by **Ardi Mazaheri** ([@Ardi-Mazaheri](https://github.com/Ardi-Mazaheri)).
Released under the [MIT License](LICENSE): free to use, change and share, as long as the copyright notice stays.
