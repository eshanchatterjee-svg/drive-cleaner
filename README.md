# Drive Cleaner

A Windows app that shows what is filling your drives, which apps you no longer use, and lets you uninstall or clean up from one window.

![Drive Cleaner listing apps by size, with unused apps highlighted](screenshot.png)

*Screenshot uses sample data.*

## Run it

1. Install [Python](https://www.python.org/downloads/) 3.12 or newer. No other packages are needed.
2. Download this repository (**Code > Download ZIP**) and unzip it.
3. Double-click `Drive Cleaner.pyw` and press **Scan drives**.

## What it does

| Tab | What you get |
|---|---|
| Apps | Real size and last opened date for desktop, Steam and Microsoft Store apps, with an Uninstall button |
| Clean up | Temporary files, browser and Discord caches, crash reports, shader cache, Recycle Bin |
| Leftover folders | Program and game folders that no installed app claims |
| Large files | Every file over 200 MB, and whether it is safe to delete |
| Folder sizes | Each drive, folder by folder, largest first |

## Safety

- Scanning is read-only, and every deletion asks first.
- Files and folders go to the Recycle Bin. Caches in **Clean up** are deleted permanently.
- Windows, Program Files, app data, OneDrive and installed apps' files can't be deleted from the file lists.
- Uninstalling runs the app's own uninstaller.
- Deletions are recorded in `deleted.log`, which stays on your PC.

## Good to know

- "No record of use" means Windows has no launch date for that app. It may still be in use.
- Folders that need admin rights are skipped, so some totals are lower than the real size.

## Tests

```
python -m unittest test_safety
```

The tests only delete dummy files they create. One of them sends a small text file to your Recycle Bin.

Built with [Claude Code](https://claude.com/claude-code).
