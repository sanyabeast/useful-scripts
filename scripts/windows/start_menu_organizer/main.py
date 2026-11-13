import os
import sys
import stat
import struct
import shutil
import argparse
import zipfile
import yaml
import logging
from datetime import datetime
import fnmatch

def match_pattern(pattern, filename, match_extension=False):
    """Match pattern against filename with optional wildcards.
    
    - 'name*' matches files starting with 'name'
    - '*name' matches files ending with 'name' (or extension like *.pdf)
    - '*name*' matches files containing 'name'
    - 'name' matches exactly 'name'
    
    If match_extension is True, matches against full filename including extension.
    Otherwise matches against filename without extension.
    """
    if match_extension:
        target = filename.lower()
    else:
        target = os.path.splitext(filename)[0].lower()
    
    pattern_lower = pattern.lower()
    starts_with_wildcard = pattern_lower.startswith('*')
    ends_with_wildcard = pattern_lower.endswith('*')
    
    if starts_with_wildcard and ends_with_wildcard:
        core = pattern_lower[1:-1]
        return core in target
    elif starts_with_wildcard:
        core = pattern_lower[1:]
        return target.endswith(core)
    elif ends_with_wildcard:
        core = pattern_lower[:-1]
        return target.startswith(core)
    else:
        return target == pattern_lower

def matches_any_pattern(filename, patterns):
    """Check if filename matches any of the given patterns."""
    for pattern in patterns:
        has_extension = '.' in pattern and not pattern.startswith('*.')
        match_ext = '.' in pattern
        if match_pattern(pattern, filename, match_extension=match_ext):
            return True
    return False

def is_ignored_path(path, ignored_folders):
    normalized = os.path.normpath(path).lower()
    for ignored in ignored_folders:
        ignored_norm = os.path.normpath(ignored).lower()
        if normalized == ignored_norm or normalized.startswith(ignored_norm + os.sep):
            return True
    return False

def is_effectively_empty(dir_path):
    """A folder is empty if it contains nothing or only desktop.ini."""
    return all(entry.lower() == "desktop.ini" for entry in os.listdir(dir_path))

def remove_desktop_ini(dir_path):
    """Delete desktop.ini from a folder, clearing read-only/system attributes if needed."""
    for entry in os.listdir(dir_path):
        if entry.lower() == "desktop.ini":
            ini_path = os.path.join(dir_path, entry)
            try:
                os.remove(ini_path)
            except PermissionError:
                os.chmod(ini_path, stat.S_IWRITE)
                os.remove(ini_path)

LNK_HEADER_SIZE = 0x4C
LNK_FLAG_HAS_DARWIN_ID = 0x00001000  # MSI "advertised" shortcut


class ShortcutChecker:
    """Detects dead .lnk shortcuts (target file no longer exists).

    Returns one of: "alive", "broken", "unknown". Only "broken" should ever be acted on.
    Skipped as "unknown": UWP/Store shortcuts (no file target), MSI advertised shortcuts,
    targets on a drive that isn't present, unreadable shortcuts.
    """

    def __init__(self):
        self.logger = logging.getLogger(__name__)
        self.shell = None
        self.disabled_reason = None

        if os.name != "nt":
            self.disabled_reason = "not running on Windows"
            return
        # 32-bit Python on 64-bit Windows sees redirected Program Files / System32
        if sys.maxsize <= 2**32 and "PROCESSOR_ARCHITEW6432" in os.environ:
            self.disabled_reason = "32-bit Python on 64-bit Windows (paths are redirected); use 64-bit Python"
            return
        try:
            import win32com.client  # pywin32
            self.shell = win32com.client.Dispatch("WScript.Shell")
        except Exception as e:
            self.disabled_reason = f"pywin32 is not available ({e}); install with: pip install pywin32"

    @property
    def enabled(self):
        return self.shell is not None

    @staticmethod
    def _is_advertised(lnk_path):
        with open(lnk_path, "rb") as f:
            header = f.read(LNK_HEADER_SIZE)
        if len(header) < LNK_HEADER_SIZE or struct.unpack_from("<I", header, 0)[0] != LNK_HEADER_SIZE:
            return False
        link_flags = struct.unpack_from("<I", header, 0x14)[0]
        return bool(link_flags & LNK_FLAG_HAS_DARWIN_ID)

    def check(self, lnk_path):
        if not self.enabled or not lnk_path.lower().endswith(".lnk"):
            return "unknown"
        try:
            if self._is_advertised(lnk_path):
                return "unknown"
            target = self.shell.CreateShortcut(os.path.abspath(lnk_path)).TargetPath
        except Exception as e:
            self.logger.debug(f"Could not read shortcut {lnk_path}: {e}")
            return "unknown"

        if not target:
            return "unknown"  # UWP/Store app or other shell-namespace target
        target = os.path.expandvars(target)
        drive = os.path.splitdrive(target)[0]
        if drive and not os.path.exists(drive + os.sep):
            return "unknown"  # drive/share not present right now
        return "alive" if os.path.exists(target) else "broken"


def setup_logging():
    """Setup logging configuration."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_filename = f"start_menu_organizer_{timestamp}.log"
    
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler(log_filename),
            logging.StreamHandler()
        ]
    )
    
    logger = logging.getLogger(__name__)
    logger.info(f"Logging initialized. Log file: {log_filename}")
    return logger

def load_config(file_path):
    """Loads the YAML configuration file."""
    logger = logging.getLogger(__name__)
    logger.info(f"Loading configuration from: {file_path}")
    
    try:
        if not os.path.exists(file_path):
            logger.error(f"Configuration file not found: {file_path}")
            raise FileNotFoundError(f"Configuration file not found: {file_path}")
            
        with open(file_path, 'r') as file:
            config = yaml.safe_load(file)
            logger.info("Configuration loaded successfully")
            logger.debug(f"Configuration contents: {config}")
            return config
            
    except yaml.YAMLError as e:
        logger.error(f"Error parsing YAML configuration: {e}")
        raise
    except Exception as e:
        logger.error(f"Unexpected error loading configuration: {e}")
        raise

def validate_config(config):
    """Validate config structure and normalize empty/None sections. Returns normalized config."""
    if not isinstance(config, dict):
        raise ValueError("Configuration file is empty or is not a YAML mapping")

    required_keys = ['input_menus', 'temp_folder', 'output_menu', 'folders', 'misc_folder']
    missing_keys = [key for key in required_keys if not config.get(key)]
    if missing_keys:
        raise ValueError(f"Missing or empty required configuration keys: {missing_keys}")

    for key in ('temp_folder', 'output_menu', 'misc_folder'):
        if not isinstance(config[key], str):
            raise ValueError(f"'{key}' must be a string, got {type(config[key]).__name__}")

    config['backup_folder'] = config.get('backup_folder') or 'backups'
    if not isinstance(config['backup_folder'], str):
        raise ValueError(f"'backup_folder' must be a string, got {type(config['backup_folder']).__name__}")

    misc_keep_all = config.get('misc_keep_all', False)
    if not isinstance(misc_keep_all, bool):
        raise ValueError(f"'misc_keep_all' must be true or false, got {misc_keep_all!r}")
    config['misc_keep_all'] = misc_keep_all

    broken_mode = config.get('broken_shortcuts', 'delete')
    if broken_mode is False:  # YAML `off`/`no` parse as False
        broken_mode = 'off'
    if broken_mode not in ('delete', 'report', 'off'):
        raise ValueError(f"'broken_shortcuts' must be one of: delete, report, off (got {broken_mode!r})")
    config['broken_shortcuts'] = broken_mode

    for key in ('input_menus', 'exclude_patterns', 'ignored_folders'):
        value = config.get(key) or []
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            raise ValueError(f"'{key}' must be a list, got {type(value).__name__}")
        config[key] = [str(item) for item in value if item is not None]

    if not isinstance(config['folders'], dict):
        raise ValueError(f"'folders' must be a mapping of folder name -> list of shortcuts, "
                         f"got {type(config['folders']).__name__}")
    normalized_folders = {}
    for folder_name, shortcuts in config['folders'].items():
        shortcuts = shortcuts or []
        if isinstance(shortcuts, str):
            shortcuts = [shortcuts]
        if not isinstance(shortcuts, list):
            raise ValueError(f"Folder '{folder_name}' must contain a list of shortcuts, "
                             f"got {type(shortcuts).__name__}")
        normalized_folders[str(folder_name)] = [str(s) for s in shortcuts if s is not None]
    config['folders'] = normalized_folders

    return config

def backup_menus(input_menus, backup_folder):
    """Zip all input menus (including Startup) before any changes. Returns the zip path."""
    logger = logging.getLogger(__name__)
    os.makedirs(backup_folder, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    zip_path = os.path.join(backup_folder, f"start_menu_backup_{timestamp}.zip")
    logger.info(f"Creating backup: {zip_path}")

    files_backed_up = 0
    manifest = []
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for index, menu in enumerate(input_menus, start=1):
            prefix = f"menu{index}"
            manifest.append(f"{prefix}\t{menu}")
            if not os.path.exists(menu):
                logger.warning(f"Backup: menu path does not exist, skipping: {menu}")
                continue
            for root, _, files in os.walk(menu):
                for file in files:
                    full_path = os.path.join(root, file)
                    arcname = os.path.join(prefix, os.path.relpath(full_path, menu))
                    try:
                        zf.write(full_path, arcname)
                        files_backed_up += 1
                    except OSError as e:
                        logger.warning(f"Backup: could not read {full_path}: {e}")
        zf.writestr("manifest.txt", "\n".join(manifest) + "\n")

    logger.info(f"Backup completed: {files_backed_up} files -> {zip_path}")
    return zip_path

def move_shortcuts_to_temp(input_menus, temp_folder, exclude_patterns=None, ignored_folders=None, broken_mode="off"):
    """Move all shortcuts from input menus to the temporary folder, ignoring the Startup folder."""
    logger = logging.getLogger(__name__)
    logger.info(f"Starting to move shortcuts to temp folder: {temp_folder}")
    
    if exclude_patterns is None:
        exclude_patterns = []
    if ignored_folders is None:
        ignored_folders = []
    
    shortcuts_moved = 0
    shortcuts_excluded = 0
    shortcuts_broken = 0
    errors_encountered = 0

    checker = None
    if broken_mode != "off":
        checker = ShortcutChecker()
        if checker.enabled:
            logger.info(f"Broken shortcut check enabled (mode: {broken_mode})")
        else:
            logger.warning(f"Broken shortcut check disabled: {checker.disabled_reason}")
            checker = None
    
    try:
        if not os.path.exists(temp_folder):
            logger.info(f"Creating temp folder: {temp_folder}")
            os.makedirs(temp_folder)
        else:
            logger.info(f"Temp folder already exists: {temp_folder}")

        for menu in input_menus:
            logger.info(f"Processing input menu: {menu}")
            
            if not os.path.exists(menu):
                logger.warning(f"Input menu path does not exist: {menu}")
                continue
                
            for root, dirs, files in os.walk(menu):
                if is_ignored_path(root, ignored_folders):
                    logger.info(f"Skipping ignored folder: {root}")
                    dirs.clear()
                    continue

                logger.debug(f"Processing directory: {root} with {len(files)} files")
                
                for file in files:
                    source = os.path.join(root, file)
                    
                    if not (file.endswith(".lnk") or file.endswith(".url")):
                        if file.lower() == "desktop.ini":
                            logger.debug(f"Preserving desktop.ini: {source}")
                            continue
                        try:
                            os.remove(source)
                            logger.info(f"Deleted (non-lnk/url file): {file}")
                        except Exception as e:
                            logger.error(f"Failed to delete non-lnk/url file {file}: {e}")
                        continue
                    
                    if exclude_patterns and matches_any_pattern(file, exclude_patterns):
                        try:
                            os.remove(source)
                            logger.info(f"Deleted (excluded by pattern): {file}")
                            shortcuts_excluded += 1
                        except Exception as e:
                            logger.error(f"Failed to delete excluded file {file}: {e}")
                        continue
                    
                    if checker and checker.check(source) == "broken":
                        shortcuts_broken += 1
                        if broken_mode == "delete":
                            try:
                                os.remove(source)
                                logger.info(f"Deleted (broken shortcut): {source}")
                            except Exception as e:
                                logger.error(f"Failed to delete broken shortcut {source}: {e}")
                                errors_encountered += 1
                            continue
                        logger.warning(f"Broken shortcut (report only): {source}")

                    destination = os.path.join(temp_folder, file)
                    
                    try:
                        if os.path.exists(destination):
                            logger.info(f"Overwriting duplicate: {destination}")
                            os.remove(destination)
                            
                        shutil.move(source, destination)
                        logger.info(f"Moved: {source} -> {destination}")
                        shortcuts_moved += 1
                        
                    except Exception as e:
                        logger.error(f"Failed to move {source} to {destination}: {e}")
                        errors_encountered += 1
                            
        logger.info(f"Move operation completed. Shortcuts moved: {shortcuts_moved}, Excluded: {shortcuts_excluded}, Broken: {shortcuts_broken}, Errors: {errors_encountered}")
        
    except Exception as e:
        logger.error(f"Critical error in move_shortcuts_to_temp: {e}")
        raise

def remove_empty_folders(input_menus, ignored_folders=None):
    """Remove empty folders recursively from the input menus, except Startup."""
    logger = logging.getLogger(__name__)
    logger.info("Starting to remove empty folders (recursive)")
    
    if ignored_folders is None:
        ignored_folders = []
    
    folders_removed = 0
    
    try:
        for menu in input_menus:
            logger.info(f"Cleaning empty folders in menu: {menu}")
            
            if not os.path.exists(menu):
                logger.warning(f"Menu path does not exist: {menu}")
                continue
            
            changed = True
            while changed:
                changed = False
                for root, dirs, files in os.walk(menu, topdown=False):
                    if is_ignored_path(root, ignored_folders):
                        continue
                    
                    for dir_name in dirs:
                        dir_path = os.path.join(root, dir_name)
                        if is_ignored_path(dir_path, ignored_folders):
                            continue
                        try:
                            if os.path.isdir(dir_path) and is_effectively_empty(dir_path):
                                remove_desktop_ini(dir_path)
                                os.rmdir(dir_path)
                                logger.info(f"Removed empty folder: {dir_path}")
                                folders_removed += 1
                                changed = True
                        except OSError as e:
                            logger.debug(f"Could not remove folder {dir_path}: {e}")
                        
        logger.info(f"Empty folder cleanup completed. Removed: {folders_removed}")
        
    except Exception as e:
        logger.error(f"Critical error in remove_empty_folders: {e}")
        raise

def cleanup_temp_folder(temp_folder):
    """Remove the temp folder after organizing."""
    logger = logging.getLogger(__name__)
    logger.info(f"Cleaning up temp folder: {temp_folder}")
    
    try:
        if os.path.exists(temp_folder):
            leftovers = [
                os.path.join(root, f)
                for root, _, files in os.walk(temp_folder)
                for f in files
            ]
            if leftovers:
                logger.warning(
                    f"Temp folder is not empty ({len(leftovers)} file(s) left), "
                    f"keeping it to avoid data loss: {temp_folder}"
                )
                for path in leftovers:
                    logger.warning(f"  Left in temp: {path}")
                return
            shutil.rmtree(temp_folder)
            logger.info(f"Successfully removed temp folder: {temp_folder}")
        else:
            logger.warning(f"Temp folder does not exist: {temp_folder}")
    except OSError as e:
        logger.error(f"Error removing temp folder {temp_folder}: {e}")
        raise
    except Exception as e:
        logger.error(f"Unexpected error removing temp folder {temp_folder}: {e}")
        raise

def create_nested_folder(base_path, folder_path):
    """Create nested folder structure, handling both forward and back slashes."""
    logger = logging.getLogger(__name__)
    
    # Normalize path separators for Windows
    normalized_path = folder_path.replace('/', os.sep)
    full_path = os.path.join(base_path, normalized_path)
    
    try:
        os.makedirs(full_path, exist_ok=True)
        logger.info(f"Created/verified nested folder: {full_path}")
        return full_path
    except Exception as e:
        logger.error(f"Failed to create nested folder {full_path}: {e}")
        raise

def create_folders_and_organize(temp_folder, output_menu, folders, misc_folder, misc_keep_all=False):
    """Create folders in the output menu and move shortcuts from temp folder.

    Shortcuts successfully copied into at least one folder are NOT moved to misc,
    unless misc_keep_all is True. Anything that failed to copy still goes to misc.
    """
    logger = logging.getLogger(__name__)
    logger.info(f"Starting organization in output menu: {output_menu}")
    
    shortcuts_organized = 0
    shortcuts_to_misc = 0
    errors_encountered = 0
    organized_files = set()  # lowercased names successfully copied into at least one folder
    
    try:
        # Ensure output menu exists
        if not os.path.exists(output_menu):
            logger.info(f"Creating output menu directory: {output_menu}")
            os.makedirs(output_menu, exist_ok=True)
            
        # Create folders listed in the config (supporting nested paths)
        logger.info(f"Creating {len(folders)} organized folders (including nested structures)")
        for folder_name, shortcuts in folders.items():
            try:
                # Create nested folder structure
                folder_path = create_nested_folder(output_menu, folder_name)
                
                logger.debug(f"Processing {len(shortcuts)} shortcuts for folder '{folder_name}'")
                for shortcut_pattern in shortcuts:
                    has_wildcard = shortcut_pattern.startswith('*') or shortcut_pattern.endswith('*')
                    
                    if has_wildcard:
                        matched_files = [
                            f for f in os.listdir(temp_folder)
                            if (f.endswith('.lnk') or f.endswith('.url')) and match_pattern(shortcut_pattern, f, match_extension=False)
                        ]
                        if matched_files:
                            for shortcut_file in matched_files:
                                shortcut_path = os.path.join(temp_folder, shortcut_file)
                                try:
                                    shutil.copy(shortcut_path, folder_path)
                                    logger.info(f"Copied (pattern '{shortcut_pattern}'): {shortcut_file} -> {folder_path}")
                                    shortcuts_organized += 1
                                    organized_files.add(shortcut_file.lower())
                                except Exception as e:
                                    logger.error(f"Failed to copy {shortcut_file} to {folder_path}: {e}")
                                    errors_encountered += 1
                        else:
                            logger.warning(f"No shortcuts matched pattern: {shortcut_pattern}")
                    else:
                        for ext in ['.lnk', '.url']:
                            shortcut_file = shortcut_pattern + ext
                            shortcut_path = os.path.join(temp_folder, shortcut_file)
                            
                            if os.path.exists(shortcut_path):
                                try:
                                    shutil.copy(shortcut_path, folder_path)
                                    logger.info(f"Copied: {shortcut_file} -> {folder_path}")
                                    shortcuts_organized += 1
                                    organized_files.add(shortcut_file.lower())
                                except Exception as e:
                                    logger.error(f"Failed to copy {shortcut_file} to {folder_path}: {e}")
                                    errors_encountered += 1
                            else:
                                logger.warning(f"Shortcut not found in temp folder: {shortcut_file}")
                        
            except Exception as e:
                logger.error(f"Error creating/processing folder {folder_name}: {e}")
                errors_encountered += 1

        # Create the misc folder for unlisted shortcuts (supporting nested paths)
        try:
            misc_folder_path = create_nested_folder(output_menu, misc_folder)
            
            # Move remaining shortcuts to the misc folder
            if os.path.exists(temp_folder):
                all_shortcuts = [f for f in os.listdir(temp_folder) if f.lower().endswith((".lnk", ".url"))]
                if misc_keep_all:
                    remaining_files = all_shortcuts
                else:
                    remaining_files = [f for f in all_shortcuts if f.lower() not in organized_files]
                    # Already copied into a category: drop the temp copy so temp ends up empty
                    for f in all_shortcuts:
                        if f.lower() in organized_files:
                            try:
                                os.remove(os.path.join(temp_folder, f))
                            except OSError as e:
                                logger.error(f"Failed to remove organized shortcut from temp {f}: {e}")
                                errors_encountered += 1
                logger.info(f"Moving {len(remaining_files)} remaining shortcuts to misc folder: {misc_folder_path}")
                
                for file in remaining_files:
                    try:
                        source_path = os.path.join(temp_folder, file)
                        shutil.move(source_path, misc_folder_path)
                        logger.info(f"Moved to misc: {file} -> {misc_folder_path}")
                        shortcuts_to_misc += 1
                    except Exception as e:
                        logger.error(f"Failed to move {file} to misc folder: {e}")
                        errors_encountered += 1
            else:
                logger.warning(f"Temp folder does not exist: {temp_folder}")
                
        except Exception as e:
            logger.error(f"Error creating/processing misc folder: {e}")
            errors_encountered += 1
            
        logger.info(f"Organization completed. Organized: {shortcuts_organized}, To misc: {shortcuts_to_misc}, Errors: {errors_encountered}")
        
    except Exception as e:
        logger.error(f"Critical error in create_folders_and_organize: {e}")
        raise

def main():
    # Setup logging first
    logger = setup_logging()
    
    try:
        parser = argparse.ArgumentParser(description="Organize Windows Start Menu shortcuts based on YAML config.")
        parser.add_argument("config_path", help="Path to the YAML configuration file")
        parser.add_argument("--verbose", "-v", action="store_true", help="Enable verbose logging")
        parser.add_argument("--no-backup", action="store_true", help="Skip the zip backup of input menus")
        args = parser.parse_args()
        
        if args.verbose:
            logging.getLogger().setLevel(logging.DEBUG)
            logger.info("Verbose logging enabled")
        
        logger.info("=== Start Menu Organizer Started ===")
        logger.info(f"Configuration file: {args.config_path}")
        
        # Load config
        config = load_config(args.config_path)
        
        # Validate config
        config = validate_config(config)
            
        logger.info(f"Configuration validated. Input menus: {len(config['input_menus'])}, Folders to create: {len(config['folders'])}")
        
        exclude_patterns = config['exclude_patterns']
        if exclude_patterns:
            logger.info(f"Exclude patterns configured: {exclude_patterns}")
        
        ignored_folders = config['ignored_folders']
        if ignored_folders:
            logger.info(f"Ignored folders configured: {ignored_folders}")
        # Startup folders are always ignored (exact path, not substring match)
        ignored_folders = ignored_folders + [os.path.join(menu, "Startup") for menu in config['input_menus']]
        
        # Step 0: Backup input menus before touching anything
        if args.no_backup:
            logger.warning("Backup skipped (--no-backup)")
        else:
            logger.info("=== Step 0: Backing up input menus ===")
            backup_folder = config['backup_folder']
            if not os.path.isabs(backup_folder):
                config_dir = os.path.dirname(os.path.abspath(args.config_path))
                backup_folder = os.path.join(config_dir, backup_folder)
            backup_path = backup_menus(config['input_menus'], backup_folder)
            print(f"Backup saved to: {backup_path}")

        # Step 1: Move all shortcuts to temp folder
        logger.info("=== Step 1: Moving shortcuts to temp folder ===")
        move_shortcuts_to_temp(config['input_menus'], config['temp_folder'], exclude_patterns, ignored_folders,
                               config['broken_shortcuts'])
        
        # Step 2: Create folders in the output menu and organize shortcuts
        logger.info("=== Step 2: Organizing shortcuts into folders ===")
        create_folders_and_organize(
            config['temp_folder'],
            config['output_menu'],
            config['folders'],
            config['misc_folder'],
            config['misc_keep_all']
        )

        # Step 3: Remove empty folders in input_menus
        logger.info("=== Step 3: Removing empty folders ===")
        remove_empty_folders(config['input_menus'], ignored_folders)
        
        # Step 4: Remove temp folder after organizing
        logger.info("=== Step 4: Cleaning up temp folder ===")
        cleanup_temp_folder(config['temp_folder'])
        
        logger.info("=== Start Menu organization completed successfully! ===")
        print("Start Menu organization complete! Check the log file for detailed information.")
        
    except KeyboardInterrupt:
        logger.warning("Operation cancelled by user")
        print("Operation cancelled by user.")
    except Exception as e:
        logger.error(f"Critical error during execution: {e}")
        print(f"Error: {e}")
        print("Check the log file for detailed error information.")
        raise

if __name__ == "__main__":
    main()