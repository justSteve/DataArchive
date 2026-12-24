"""
File system scanner
"""

import os
from pathlib import Path
from datetime import datetime
from typing import Iterator, Dict, Any
from tqdm import tqdm

from .logger import get_logger

logger = get_logger(__name__)


class FileScanner:
    """Scan file systems and catalog files"""

    # The scanner catalogs everything it can reach; what is worth copying is the
    # planner's decision (harvest_plan.py). Before 2026-12-24 this class dropped any
    # folder named cache/temp/tmp/logs/node_modules/.git/venv and every file under a
    # 'vendor' or 'packages' folder before the catalog saw them (da-rnq F5).

    # With is_windows_boot, the OS folder at the drive root is not walked.
    WINDOWS_BOOT_DIRS = ['Windows']

    # OS-owned folders at the drive root, never walked.
    OS_ROOT_DIRS = [
        'System Volume Information', '$Windows.~BT', '$Windows.~WS',
        'Config.Msi', 'Recovery', '$WinREAgent'
    ]

    # System files to skip
    SYSTEM_FILES = [
        'pagefile.sys', 'hiberfil.sys', 'swapfile.sys',
        'bootmgr', 'BOOTNXT', 'BOOTSECT.BAK', '$UPG$PBR.MARKER'
    ]

    def __init__(self, drive_path: str, is_windows_boot: bool = False,
                 enable_priority_filtering: bool = True):
        self.drive_path = Path(drive_path)
        self.is_windows_boot = is_windows_boot
        self.enable_priority_filtering = enable_priority_filtering
        self.skipped_count = 0
        self.error_count = 0
        self.priority_stats = {'high': 0, 'medium': 0, 'low': 0, 'skip': 0}
        # What the scan did not read: {'kind', 'path', 'detail'} (table scan_gaps)
        self.gaps = []
        logger.info(f"FileScanner initialized for: {drive_path} (Windows boot: {is_windows_boot}, priority filtering: {enable_priority_filtering})")
    
    def count_files(self) -> int:
        """Count total files (for progress bar)"""
        logger.info("Counting files...")
        count = 0
        
        try:
            for root, dirs, files in os.walk(self.drive_path):
                rel_root = str(Path(root).relative_to(self.drive_path))
                dirs[:] = [d for d in dirs
                           if not self._should_skip_directory(d, rel_root)
                           and not os.path.islink(os.path.join(root, d))]
                count += len(files)
        except Exception as e:
            logger.error(f"Error counting files: {e}")
            return 0
        
        logger.info(f"Found approximately {count:,} files")
        return count
    
    def scan(self, show_progress: bool = True, enable_hashing: bool = False,
             min_hash_size: int = 1024) -> Iterator[Dict[str, Any]]:
        """
        Scan drive and yield file information with optional inline hashing

        Args:
            show_progress: Display progress bar
            enable_hashing: Compute quick hash for each file during scan
            min_hash_size: Minimum file size for hashing (bytes)

        Yields:
            Dict with file metadata: path, size, dates, extension, hash (optional)
        """
        logger.info(f"Starting file scan of {self.drive_path} (hashing: {enable_hashing})")

        # Import utilities if needed
        if enable_hashing:
            from utils.hash_utils import compute_quick_hash
        if self.enable_priority_filtering:
            from utils.file_priority import classify_file_priority

        # Count files for progress bar
        pbar = None
        if show_progress:
            total_files = self.count_files()
            pbar = tqdm(total=total_files, unit='files', desc='Scanning')

        file_count = 0

        try:
            for root, dirs, files in os.walk(self.drive_path, onerror=self._unreadable):
                # Get relative path for subdirectory filtering
                root_path = Path(root)
                try:
                    rel_root = root_path.relative_to(self.drive_path)
                except ValueError:
                    rel_root = root_path

                # Only OS folders at the root are left out; each is named in self.gaps
                keep = []
                for d in dirs:
                    if self._should_skip_directory(d, str(rel_root)):
                        self.skipped_count += 1
                        self.gaps.append({'kind': 'not-walked', 'path': os.path.join(root, d),
                                          'detail': 'os-folder'})
                    elif os.path.islink(os.path.join(root, d)):
                        self.gaps.append({'kind': 'link', 'path': os.path.join(root, d),
                                          'detail': 'symlink, not followed'})
                    else:
                        keep.append(d)
                dirs[:] = keep

                for filename in files:
                    # Skip system files
                    if self._should_skip_file(filename):
                        if pbar:
                            pbar.update(1)
                        continue

                    filepath = os.path.join(root, filename)

                    try:
                        file_info = self._get_file_info(filepath)
                        if file_info:
                            # Classify file priority. A label only: a 'skip' file is
                            # still cataloged, and the planner rules on it.
                            if self.enable_priority_filtering:
                                priority = classify_file_priority(file_info['path'], file_info['size_bytes'])
                                file_info['priority'] = priority
                                self.priority_stats[priority] += 1

                            # Inline hash computation
                            if enable_hashing and file_info['size_bytes'] >= min_hash_size:
                                quick_hash, error = compute_quick_hash(filepath)
                                if quick_hash:
                                    file_info['quick_hash'] = quick_hash
                                elif error:
                                    self.gaps.append({'kind': 'hash-failed', 'path': filepath,
                                                      'detail': str(error)})

                            yield file_info
                            file_count += 1
                        else:
                            # File was inaccessible or had issues
                            self.error_count += 1

                        if pbar:
                            pbar.update(1)

                    except (PermissionError, OSError) as e:
                        self.error_count += 1
                        self.gaps.append({'kind': 'stat-failed', 'path': filepath,
                                          'detail': e.strerror or str(e)})
                        if pbar:
                            pbar.update(1)
                        continue

        except KeyboardInterrupt:
            logger.warning("Scan interrupted by user")
            raise
        finally:
            if pbar:
                pbar.close()

        # Build summary message
        summary = f"Scan complete: {file_count:,} files processed, " \
                  f"{self.error_count} errors, {len(self.gaps)} not read (scan_gaps)"

        if self.enable_priority_filtering:
            summary += f" | Priority: high={self.priority_stats['high']:,}, " \
                      f"medium={self.priority_stats['medium']:,}, " \
                      f"low={self.priority_stats['low']:,}"

        logger.info(summary)
    
    def _get_file_info(self, filepath: str) -> Dict[str, Any]:
        """Get metadata for a single file"""
        try:
            stat = os.stat(filepath)
            path_obj = Path(filepath)
            
            # Calculate relative path
            try:
                rel_path = path_obj.relative_to(self.drive_path)
            except ValueError:
                rel_path = path_obj
            
            return {
                'path': str(rel_path),
                'size_bytes': stat.st_size,
                'modified_date': datetime.fromtimestamp(stat.st_mtime),
                'created_date': datetime.fromtimestamp(stat.st_ctime),
                'accessed_date': datetime.fromtimestamp(stat.st_atime),
                'extension': path_obj.suffix.lower(),
                'is_hidden': path_obj.name.startswith('.'),
                'is_system': False  # Would need platform-specific check
            }
        except (PermissionError, OSError) as e:
            # Common in WSL for Windows system files (pagefile.sys, .edb, etc.)
            self.gaps.append({'kind': 'stat-failed', 'path': filepath,
                              'detail': e.strerror or str(e)})
            return None
        except Exception as e:
            # Unexpected errors should still be logged
            logger.warning(f"Unexpected error for {filepath}: {e}")
            return None
    
    def _unreadable(self, err: OSError) -> None:
        self.gaps.append({'kind': 'unreadable-dir', 'path': str(getattr(err, 'filename', '?')),
                          'detail': err.strerror or str(err)})

    def _should_skip_directory(self, dirname: str, parent_path: str = '') -> bool:
        """
        True for a folder that is not walked: OS-owned, at the drive root (or the
        Windows folder inside Windows.old).

        Args:
            dirname: Directory name
            parent_path: Parent path (relative to drive root) for context
        """
        lower = dirname.lower()
        if parent_path in ('', '.'):
            if lower in (d.lower() for d in self.OS_ROOT_DIRS):
                return True
            return self.is_windows_boot and lower in (d.lower() for d in self.WINDOWS_BOOT_DIRS)
        return parent_path.lower() == 'windows.old' and lower == 'windows'

    def _should_skip_file(self, filename: str) -> bool:
        """Check if file should be skipped"""
        for sys_file in self.SYSTEM_FILES:
            if sys_file.lower() == filename.lower():
                logger.debug(f"Skipping system file: {filename}")
                return True
        return False
    
    def get_statistics(self, scan_id: int, database) -> Dict[str, Any]:
        """Calculate scan statistics from database"""
        with database.get_connection() as conn:
            row = conn.execute("""
                SELECT COUNT(*) as total_files,
                       SUM(size_bytes) as total_size,
                       MIN(modified_date) as oldest_file,
                       MAX(modified_date) as newest_file,
                       MAX(size_bytes) as largest_file
                FROM files WHERE scan_id = ?
            """, (scan_id,)).fetchone()

            ext_row = conn.execute("""
                SELECT extension, COUNT(*) as ext_count
                FROM files WHERE scan_id = ?
                GROUP BY extension ORDER BY ext_count DESC LIMIT 1
            """, (scan_id,)).fetchone()

            if row:
                return {
                    'total_files': row['total_files'],
                    'total_size': row['total_size'],
                    'oldest_file_date': row['oldest_file'],
                    'newest_file_date': row['newest_file'],
                    'largest_file_size': row['largest_file'],
                    'most_common_extension': ext_row['extension'] if ext_row else None
                }
        
        return {}
