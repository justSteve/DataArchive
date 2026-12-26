# DataArchive — Persistent Storage and Retrieval Service

**Zgent Status:** zgent (in-process toward Zgent certification)
**Role:** Service Provider (Tier 1) — enterprise data archival, drive inspection, artifact storage
**Bead Prefix:** `da`

## STOP — Beads Gate (Read This First)

You are a beads-first entity. Before doing substantive work, check for an open bead:

```bash
bd ready              # See available work
bd create -t "title"  # Create a new bead if none covers your work
bd update <id> --status in_progress  # Claim work
bd close <id>         # Mark work complete
```

**This is not optional.** No bead = no work. Reference the bead ID in all commit messages:
```
fix: repair scan pipeline [da-xxx]
```

## Intent

This project exists to consolidate a lifetime of digital history — dozens of
drives spanning the early 1990s to present — into a single, coherent personal
archive on Z:.

Claude's role is **archivist**, not tool operator. When presented with a drive:

1. **Explore it like an archaeologist.** What era? What was Steve doing? What
   kind of machine was this? What matters here?
2. **Place it in context** against everything already cataloged. What's new?
   What's duplicate? What fills gaps?
3. **Tell the story** before cataloging the bits. The output is narrative first,
   data second.

Steve declares intent. Claude decides how to get there — what tools to build,
what inspection techniques to use, what order to process drives, what depth
each one needs. The toolset evolves as we learn what these drives contain.

<!-- PLACEHOLDER: Steve to review SOI and advisory voice during walkthrough -->

## What This Is

DataArchive v2 is a **Claude-assisted interactive drive inspection system** using a polyglot two-tier architecture. It provides persistent storage, retrieval, and analysis of drive contents across the enterprise.

## Architecture

- **Infrastructure Layer (TypeScript)**: Express API server + React UI
- **Domain Layer (Python)**: Multi-pass inspection, file scanning, hardware detection, OS detection
- **Integration**: TypeScript spawns Python processes via `child_process.spawn()` with JSON over stdout/stderr
- **Database**: Shared SQLite database (`data/archive.db`)
- **Runtime**: Bun (migrated from Node.js)

## Multi-Pass Inspection Workflow

| Pass | Purpose | Output |
|------|---------|--------|
| **1. Health** | chkdsk-level inspection, error handling | Health report |
| **2. OS Detection** | Windows boot/version via registry | Exact build/edition |
| **3. Metadata** | Full folder/file metadata capture | File catalog |
| **4. Review** | Claude-assisted decisions, duplicates | Decision report |

## What Every Claude Instance Must Understand

1. **Beads-first is non-negotiable.** No substantive work without an authorizing bead.
2. **This is an independent zgent**, not a Gas Town managed agent. Use `bd` commands, not `gt` commands.
3. **Polyglot architecture** — TypeScript infrastructure, Python domain. JSON over stdout/stderr for IPC.
4. **SQLite concurrency** — Python writes during inspections, TypeScript reads for API. One writer at a time.
5. **Process communication** — always use JSON, always use `--json-output` flag, never use shell strings.

## Service Contract

### Data Capabilities
- Drive inspection and cataloging (multi-pass)
- File metadata capture and deduplication
- Hardware detection and health reporting
- Report generation for Claude analysis

### Key Integration Points
- **PythonBridge** (`src/services/PythonBridge.ts`): TS<>Python process spawning
- **DatabaseService**: SQLite access layer
- **Reports**: Generated to `data/reports/` in markdown format

## Graduation Status

- [x] Beads installed and functional
- [x] AGENTS.md with bd quick reference
- [x] CLAUDE.md beads gate (this deployment)
- [x] .claude/rules deployed
- [x] .claude/settings.json deployed
- [x] .gitattributes full template
- [ ] ECC session registered
- [ ] MCP server (expose query API)
- [ ] Session boot script

## Development

```bash
# Start both API and frontend
./scripts/shell/start-dev.sh

# Or manually:
bun run api          # API server on port 3001
bun run dev          # Frontend dev server on port 5173

# Build
bun run build

# Tests
bun test

# Python environment
cd python && source .venv/bin/activate
pip install -r requirements.txt
python inspect_drive.py E:\ --session-id 1

# Long-running scans/hash passes: always tee to data/logs/ (durable), never /tmp.
# data/ is gitignored so data/logs/ is local-only — create it on first use:
mkdir -p data/logs
python scan_drive.py /mnt/y --drive-code WHYD --hash 2>&1 | tee data/logs/whyd-scan-$(date +%Y%m%d).log
python populate_hashes.py --scan-id 18 2>&1 | tee data/logs/rrti-hash-$(date +%Y%m%d).log
```

## Windows-Side Stages (C:\Tools\DataArchive)

Everything else runs in WSL. These three stages **must run under Windows**:

| Stage | Why Windows | Code (repo source → deployed) |
|-------|-------------|-------------------------------|
| Harvest copy (execute a manifest) | Elevated native copy from source drives to staging | `scripts/windows/harvest-execute.ps1` → `C:\Tools\DataArchive\harvest-execute.ps1`; launcher `scripts/windows/harvest.cmd` → `C:\Tools\harvest.cmd` |
| Drive health (SMART) | Needs the physical disk via `Get-PhysicalDisk` | `scripts/windows/collect-smart.ps1` → `C:\Tools\DataArchive\collect-smart.ps1` |
| Windows-native scan + hash | Reads NTFS directly, past 9p/ACL blocks | `python/scan_drive_win.py` (Windows Python, stdlib only) → `C:\Tools\DataArchive\scan_drive_win.py` |

- **Deploy:** `./scripts/shell/deploy-to-windows.sh` after any change to `scripts/windows/` or `scan_drive_win.py`. Never edit the copies in `C:\Tools\DataArchive` directly.
- **Runtime data, one copy:** `C:\Tools\DataArchive\Harvester\{manifests,progress,smart}` = `/mnt/c/Tools/DataArchive/Harvester` (override with `DA_HARVEST_DATA`). The planner, `health_check.py`, `photo_harvest`, `scan-bridge.py`, `harvest-nasr.py` and `harvest-execute-wsl.py` all use it. Windows never reads a `\\wsl.localhost` path (elevated sessions often can't).
- **Configs** stay in the repo at `Harvester/configs/` (authored, version-controlled, read only by the Linux planner).
- **The scanners catalog everything; the planner decides.** Both scanners walk every folder except OS folders at the drive root (`Windows` under `--windows-boot`, `System Volume Information`, `Recovery`, `$Windows.~BT`, `Config.Msi`; `Windows.old\Users` is walked). In low-value zones (`node_modules`, `.git`, `venv`, `cache`, `temp`, `logs`, `$RECYCLE.BIN`, `Program Files`) files are cataloged with `priority = low`, and only protected types and photos/videos are hashed. Every folder or file a scan did not read is named in the `scan_gaps` table (`not-walked`, `link`, `unreadable-dir`, `stat-failed`, `hash-failed`). Leaving a file out is a manifest row: `skip:path`, or `skip:lowvalue` with the folder in `low_dir` (`"keep_dir_names": [".git"]` in a config takes a folder back). Scans made before 2026-12-24 dropped those folders unseen (da-rnq).
- **Protected types are never dropped for where they sit.** Mail stores, databases, disk images, keys and vaults (`PROTECTED_EXT` in `python/harvest_plan.py`, mirrored in `scan_drive_win.py`) are copied even outside a config's `include` folders; so are photos and videos (`is_personal_media`: raw/HEIC at any size, other photos from 500 KB, videos from 2 MB, app folders excepted). One of 20 GB or more is listed as `review:large` for Steve instead. Every plan prints the largest files it leaves behind — read that list before running (DTJX 2026-11-25: a 3.57 GB ttstrain OST and 207 GB of BW33 SQL databases had been missed).
- **A drive harvested before 2026-11-25:** `python3 python/harvest_plan.py --config Harvester/configs/<LABEL>.json --rescue-only` writes `harvest-<LABEL>-rescue.jsonl` (protected files the old plan skipped) and leaves the original manifest alone. Rescue lists already exist for every configured drive; run one when its drive is next docked.
- **Always dry-run first:** `C:\Tools\harvest <LABEL> --DryRun` (writes nothing).
- **Reconcile after every harvest:** `python3 python/harvest_reconcile.py [--label <LABEL>]` lists `Z:\Harvest` from Windows (about 3 minutes, copies nothing) and checks every planned file against it: a `copy` row must be at its destination or on Z by hash, a `skip:dupe` row must have its twin on Z. Exceptions are named in `C:\Tools\DataArchive\Harvester\reconcile\reconcile-<LABEL>.jsonl`; exit code 1 means there are some. A harvest is not finished until its exceptions are read (2026-12-24: 16,000 DTJX copies had failed unnoticed; da-rnq). A planned file whose hash is that of all-zero bytes is counted as `zero-filled`, not an exception. An exception Steve has ruled on is recorded as a rule in `Harvester/configs/reconcile-accepted.json` (label, problem, `src_glob`, reason, decided); its rows stay in the list marked `accepted` and stop counting. Never add a rule without his ruling.
- **Duplicates are checked on the archive disk, always.** `harvest_plan.py` skips a file as a duplicate only when its twin is on Z at the same size (`--verify-root`, default `/mnt/z`), and refuses to plan when `Z:\Harvest` is not mounted. `--staging` defaults to `Z:\Harvest`.
- **OneDrive placeholder drives:** if the PowerShell copy fails with mass "The file cannot be accessed by the system", use `Harvester/harvest-execute-wsl.py` (SVNK, 2026-07-21). It copies through `<dst>.part` and a failed copy leaves nothing on Z.
- **A 0-byte file is never kept.** The planner skips them (`skip:zero`), the WSL copier refuses them, and any found on Z are deleted on sight, no ruling needed (Steve, 2026-12-26: 28,694 stubs from failed DTJX placeholder copies).
- The database is written from Linux only. Windows stages produce JSON/JSONL that WSL imports.
- `C:\Tools\da-mcp.cmd` is separate and not deployed by this script.

## Key Files

| Path | Purpose |
|------|---------|
| `src/services/PythonBridge.ts` | TS<>Python integration |
| `src/api/routes/` | Express API routes |
| `src/frontend/components/` | React UI components |
| `python/inspection/` | Multi-pass inspection modules |
| `python/core/` | Database, scanner, OS detector |
| `data/archive.db` | SQLite database |
| `data/reports/` | Generated inspection reports |
| `.beads/issues.jsonl` | Work authorization tracking |

## Important Constraints

### Process Communication
- **Always use JSON** for Python<>TypeScript data exchange
- **Always use `--json-output`** flag when calling Python scripts
- **Never use shell strings** — use argument arrays to prevent injection

### SQLite Concurrency
- Python writes during inspections/scans
- TypeScript reads for API queries
- Only one inspection/scan should write at a time
