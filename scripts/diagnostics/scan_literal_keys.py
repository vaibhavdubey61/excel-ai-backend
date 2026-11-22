import subprocess
import re
from collections import defaultdict

patterns = [
    re.compile(r"AIza[0-9A-Za-z_-]{35}"),
    re.compile(r"AQ\.[A-Za-z0-9_-]{20,}")
]

res = subprocess.run(["git", "--no-pager", "log", "--format=%H"], capture_output=True, text=True, cwd=r"c:\Users\lenovo\Documents\Excel")
hashes = [h.strip() for h in res.stdout.strip().splitlines() if h.strip()]

commit_counts = defaultdict(lambda: {"AIza": 0, "AQ": 0, "total": 0})

for chash in hashes:
    diff_res = subprocess.run(
        ["git", "--no-pager", "show", "--no-color", chash, "--", "*.py", "*.json", "*.env*", "*.txt", "*.md", "*.yml", "*.yaml", "*.sh", "*.bat", "*.html", "*.js"],
        capture_output=True, text=True, encoding="utf-8", errors="ignore", cwd=r"c:\Users\lenovo\Documents\Excel"
    )
    text = diff_res.stdout
    aiza_cnt = len(patterns[0].findall(text))
    aq_cnt = len(patterns[1].findall(text))
    tot = aiza_cnt + aq_cnt
    if tot > 0:
        commit_counts[chash]["AIza"] = aiza_cnt
        commit_counts[chash]["AQ"] = aq_cnt
        commit_counts[chash]["total"] = tot

print(f"Total commits scanned: {len(hashes)}")
print(f"Commits with literal key matches: {len(commit_counts)}")
for chash, counts in sorted(commit_counts.items()):
    subj_res = subprocess.run(["git", "--no-pager", "log", "-1", "--format=%s", chash], capture_output=True, text=True, cwd=r"c:\Users\lenovo\Documents\Excel")
    subj = subj_res.stdout.strip()
    print(f"Commit: {chash[:7]} | AIza: {counts['AIza']} | AQ: {counts['AQ']} | Total: {counts['total']} | {subj}")
