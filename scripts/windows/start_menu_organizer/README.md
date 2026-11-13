# Start Menu Organizer

A Python script for organizing Windows Start Menu shortcuts based on a YAML configuration file.

## Features

- **Organize shortcuts into folders** — move shortcuts to categorized folders based on config
- **Wildcard pattern matching** — use `*` for flexible shortcut matching:
  - `name*` — matches shortcuts starting with "name"
  - `*name` — matches shortcuts ending with "name"
  - `*name*` — matches shortcuts containing "name"
- **Exclude patterns** — automatically delete unwanted shortcuts (uninstallers, documentation, etc.)
- **Cleanup** — removes all non-.lnk files and empty folders recursively
- **Nested folders** — supports creating nested folder structures (e.g., `Gaming/Stores`)
- **Misc folder** — unmatched shortcuts go to a configurable "misc" folder (shortcuts that failed to copy into their folder go there too)
- **Broken shortcut removal** — deletes shortcuts whose target file no longer exists
- **Automatic backup** — all input menus are zipped before any changes
- **Detailed logging** — creates timestamped log files for each run

## Requirements

```bash
pip install -r requirements.txt
```

64-bit Python is required for the broken shortcut check (32-bit Python sees redirected `Program Files`/`System32` paths, so the check is disabled there).

## Usage

```bash
python main.py <config_path> [--verbose] [--no-backup]
```

**Arguments:**
- `config_path` — path to the YAML configuration file
- `--verbose`, `-v` — enable detailed debug logging
- `--no-backup` — skip the zip backup of input menus

**Example:**
```bash
python main.py example.config.yaml
```

## Configuration

Create a YAML config file with the following structure:

```yaml
input_menus:
  - C:\Users\<username>\AppData\Roaming\Microsoft\Windows\Start Menu\Programs
  - C:\ProgramData\Microsoft\Windows\Start Menu\Programs

output_menu: C:\Users\<username>\AppData\Roaming\Microsoft\Windows\Start Menu\Programs

misc_folder: "More/Apps"

temp_folder: "./start_menu_temp"

exclude_patterns:
  - "*uninstall*"
  - "*documentation*"
  - "*readme*"
  - "*help*"
  - "*.html"
  - "*.chm"
  - "*.pdf"
  - "*.url"

folders:
  Development:
    - Visual Studio Code
    - Git Bash
    - Godot*
  Gaming:
    - Steam
    - Epic Games Launcher
  Tools:
    - OBS Studio*
    - GIMP*
```

### Config Options

| Key | Required | Description |
|-----|----------|-------------|
| `input_menus` | Yes | List of Start Menu paths to scan |
| `output_menu` | Yes | Where to create organized folders |
| `misc_folder` | Yes | Folder for unmatched shortcuts |
| `temp_folder` | Yes | Temporary working directory |
| `exclude_patterns` | No | Patterns for shortcuts to delete |
| `ignored_folders` | No | Folders (full paths) to leave untouched |
| `backup_folder` | No | Where to save backups (default `backups`, relative to the config file) |
| `broken_shortcuts` | No | `delete` (default), `report` (log only) or `off` |
| `misc_keep_all` | No | `true` to also put already organized shortcuts into misc (default `false`) |
| `folders` | Yes | Folder structure with shortcut mappings |

## How It Works

0. **Back up** input menus to a timestamped zip
1. **Move** all `.lnk`/`.url` shortcuts from input menus to temp folder
2. **Delete** non-.lnk files and excluded shortcuts
3. **Organize** shortcuts into configured folders
4. **Move** remaining shortcuts to misc folder
5. **Cleanup** empty folders recursively
6. **Remove** temp folder (kept with a warning if any files are left in it)

## Notes

- The `Startup` folder of each input menu is always ignored
- Broken shortcut check skips Microsoft Store (UWP) shortcuts, MSI "advertised" shortcuts, `.url` files and targets on drives that aren't currently present
- Folders containing only `desktop.ini` are treated as empty and removed
- To restore, extract the backup zip: `menuN/` folders map to paths listed in `manifest.txt`
- Duplicate shortcuts are overwritten
- Case-insensitive pattern matching
- Log files are created in the current working directory
