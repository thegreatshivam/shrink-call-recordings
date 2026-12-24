# Samsung Call Recording Shrinker

Shrinks **Samsung phone call recordings** to a small fraction of their size, for when you want to keep old calls but don't need high-quality audio. In tests, 128 kbps files came out at about 8% of their original size.

> **For Samsung call recordings only.** It reads call dates from Samsung's file names, such as `Call recording Mom_240115_143022.m4a`. Recordings from other phones are not supported.

## Features

- Never changes or deletes the originals
- Saves to any folder or drive, and warns you if space looks short
- Uses different quality for older and newer calls
- Selects calls by date, time of day, name, number, length, size or file type
- Continues where it left off if you stop it

## Install (Windows)

```
winget install Python.Python.3.12
winget install Gyan.FFmpeg
```

Then open a new terminal window.

## Use

1. Copy the recordings from your phone to a folder on your PC.
2. Run:
   ```
   python shrink_calls.py
   ```
3. Enter the recordings folder and the destination folder.
4. Type `T` to test 5 files, then `A` to convert everything selected.

## Quality

| Choice | Bitrate | Approx. size per hour |
|---|---|---|
| 1 | 8 kbps | 3–4 MB |
| 2 (default) | 12 kbps | 5–6 MB |
| 3 | 16 kbps | 7–8 MB |
| 4 | 24 kbps | 10–11 MB |

You can also enter your own value from 6 to 64 kbps.

## Before deleting the originals

Play a few of the new files and check `failed.txt` in the destination folder, if there is one. It lists recordings that could not be converted. Lost quality cannot be restored.

The new files are `.ogg` (Opus). VLC can play them on a PC.

## Disclaimer

This is an unofficial project, not affiliated with or endorsed by Samsung.
