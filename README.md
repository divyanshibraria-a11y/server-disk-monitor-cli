# Server Disk Capacity Monitor

Unzip the files and open a terminal in the extracted folder. Use Python 3. No packages to install.

```powershell
python alerts.py disk_usage.csv rules.json
python alerts.py disk_usage.csv rules.json --intelligent --trace
python -m unittest -v
```

If PowerShell opens the Store alias, use the installed Python executable. On the development PC the command was:

```powershell
& "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe" alerts.py disk_usage.csv rules.json
```

### How to read the output

The default command prints one tab-separated alert per line, sorted by date and then text rule ID. In the sample, `db-prod-01` fires its 85% utilization rule on September 3. With `--intelligent`, September 5 also shows a **HIGH** warning at 90%, with 100 GB free and a four-day estimate based on the latest daily growth. Intelligent mode warns at 85%, 90%, 95%, and 98%, or below 85% when the latest daily growth projects a full disk within five days.

Warnings and `--trace` decisions go to stderr. The tool evaluates the supplied snapshots on each run. For a daily job, pass `--as-of YYYY-MM-DD` to detect a feed that has stopped updating. Without it, the coverage check ends on the latest date in the CSV.

### Edge cases

Missing days break growth streaks and require a fresh consecutive forecast window. A forecast re-arms on a valid day with nonpositive growth or an estimate above the limit. Utilization keeps its state across gaps. The first inode sample can alert at or above the threshold. After a gap, the next valid sample establishes a new baseline. Invalid rows and every copy of a duplicate host/date are excluded with diagnostics. Exit code 2 signals input errors, even if valid rows produced alerts.

### AI use and verification

Prompts asked for the four assessment rules, earlier capacity warnings, escalation at 90%, and an alert decision trace. The AI drafted the CLI and tests. Its first pass only checked gaps for known hosts. A test exposed silent failure when the CSV contained just a header and the rule list was empty. The AI added a feed-level warning and reran the test. The suite also checks threshold equality, hysteresis, sorting, gaps, and duplicate rows.
