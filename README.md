# Scheduled Print for CC2

Starts a print on your **Elegoo Centauri Carbon 2 (CC2)** at the time you choose, using a file that is already on the printer. It runs on your Mac, and you control it from a page in your browser.

<img src="screenshot.png" width="420" alt="The schedule card of the app, with sample data">

## Download

**[Download the latest version](../../releases/latest/download/Scheduled-Print-for-CC2.zip)**, unzip it, and open `INSTRUCTIONS.html` for the full step-by-step guide.

## What it does

- Starts a print at a set time, once, then turns the schedule off.
- Works **without a smart plug** (you turn the printer on yourself, even hours earlier) or **with a HomeKit smart plug** (the Mac turns the printer on, and off again once it has cooled).
- Tries again if the start fails, for example at leveling, up to 3 attempts.
- Lets you choose the plate side and the Canvas slots, upload files, and pause or stop a print.
- Saves timelapse videos to your Mac.
- Can be opened from your phone through Tailscale.

## Before you use it

- The app starts a hot machine while you may be asleep or away. Use it at your own risk, with a smoke alarm nearby, and follow the printer maker's advice about unattended printing.
- **The plate must be empty** before every scheduled print. The app cannot see whether it is.
- This is a hobby project, not made or supported by Elegoo. It comes with no warranty. A printer firmware update may stop it working.

## What you need

- A Mac that stays **on its charger with the lid open** until the print starts.
- A Centauri Carbon 2 on the same network, in **LAN Only mode**. In this mode Elegoo's cloud and phone app do not reach the printer. Other printers do not work.
- Optional: a HomeKit smart plug that is rated for the printer's power.

## Install

1. Turn on LAN Only mode on the printer. Write down its IP address, serial number and access code.
2. Close ElegooSlicer. The printer accepts only a few connections at once.
3. Unzip the download and open **Terminal**.
4. Type `bash` and a space, drag `install.sh` into the Terminal window, and press Return.
5. Answer the questions. If macOS asks to find devices on your local network, press **Allow**.

The page opens at `http://127.0.0.1:8767/`. Try it the first time while you are next to the printer, with a small file and a time a few minutes ahead.

To remove the app, do the same as in step 4 with `uninstall.sh`.

## Your data

Everything stays on your Mac, and the app talks only to your printer. Do not share the installed folder (`Scheduled Print for CC2` in your home folder): it contains your access code, serial number and print history.
